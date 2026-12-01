"""A hardened OpenAI client for the team agent.

Same contract as ``examples.llm.providers.OpenAIProvider`` (strict JSON-schema
structured output over ``httpx``, no SDK), plus what a tournament needs:

- **A hard per-call timeout.** ``httpx``'s timeout bounds each network phase,
  not the whole call, so the request also runs under a wall-clock guard: the
  caller gets ``LLMTimeout`` after ``timeout`` seconds no matter what the
  socket is doing.
- **Classified errors.** Every failure is a ``ProviderError`` subclass whose
  ``retryable`` flag says whether one more attempt can help (timeouts, rate
  limits, 5xx, unparseable output) or not (``insufficient_quota``, a bad key,
  a malformed request).
- **Usage and latency** for every successful call (``LLMResult``), so the
  agent can log tokens without re-parsing anything.

Retrying is the agent's job (``agent.team_agent``), not this client's: only
the agent knows how much of the decision's time budget is left.

The API key only ever goes into the Authorization header. Error messages
carry the HTTP status and OpenAI's short error *code* (e.g.
``insufficient_quota``), never the response body, which can echo part of the
key.
"""

from __future__ import annotations

import concurrent.futures
import json
import time
from dataclasses import dataclass, field

import httpx

from examples.llm.providers import DEFAULT_OPENAI_BASE_URL, DEFAULT_OPENAI_MODEL, ProviderError

DEFAULT_CALL_TIMEOUT = 25.0


# -- errors --------------------------------------------------------------------------------


class LLMError(ProviderError):
    """Base for classified OpenAI failures. ``retryable``: can one more try help?"""

    retryable = False
    kind = "error"


class LLMTimeout(LLMError):
    retryable = True
    kind = "timeout"


class LLMRateLimited(LLMError):
    retryable = True
    kind = "rate_limited"

    def __init__(self, message: str, retry_after: float | None = None) -> None:
        super().__init__(message)
        self.retry_after = retry_after


class LLMServerError(LLMError):
    """5xx or a network failure: usually transient."""

    retryable = True
    kind = "server_error"


class LLMBadOutput(LLMError):
    """The reply had no message, wasn't JSON, wasn't an object, or was a refusal."""

    retryable = True
    kind = "bad_output"


class LLMQuotaExceeded(LLMError):
    """OpenAI ``insufficient_quota``: the account is out of credit. Retrying
    won't help until someone adds billing, so the agent falls back at once."""

    retryable = False
    kind = "insufficient_quota"


class LLMAuthError(LLMError):
    """401/403: the key is missing, wrong or revoked."""

    retryable = False
    kind = "auth"


class LLMRequestError(LLMError):
    """Any other 4xx (bad model name, schema the model can't do, ...)."""

    retryable = False
    kind = "bad_request"


# -- result --------------------------------------------------------------------------------


@dataclass
class LLMResult:
    data: dict
    model: str
    latency_s: float
    usage: dict = field(default_factory=dict)  # prompt_tokens, completion_tokens, total_tokens


# -- client --------------------------------------------------------------------------------


class RobustOpenAIProvider:
    """OpenAI Chat Completions with strict structured output and classified errors."""

    def __init__(
        self,
        api_key: str,
        model: str = DEFAULT_OPENAI_MODEL,
        *,
        base_url: str = DEFAULT_OPENAI_BASE_URL,
        timeout: float = DEFAULT_CALL_TIMEOUT,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self.model = model
        self.default_timeout = timeout
        self._http = httpx.Client(
            base_url=base_url.rstrip("/"),
            headers={"Authorization": f"Bearer {api_key}"},
            timeout=timeout,
            transport=transport,
        )
        # Runs each request so the wall-clock guard can give up on it. A
        # request abandoned by the guard still ends on httpx's own timeout,
        # so a few workers are plenty.
        self._pool = concurrent.futures.ThreadPoolExecutor(max_workers=4, thread_name_prefix="openai")

    def __repr__(self) -> str:
        return f"RobustOpenAIProvider(model={self.model!r})"

    # The LLMProvider protocol, so LLMAgent and the real-time players can use it as-is.
    def complete_structured(
        self, messages: list[dict], schema_name: str, schema: dict, *, timeout: float | None = None
    ) -> dict:
        return self.complete(messages, schema_name, schema, timeout=timeout).data

    def complete(
        self,
        messages: list[dict],
        schema_name: str,
        schema: dict,
        *,
        timeout: float | None = None,
        model: str | None = None,
    ) -> LLMResult:
        """One request, bounded by ``timeout`` seconds of wall-clock time."""
        limit = self.default_timeout if timeout is None else max(0.1, float(timeout))
        model = model or self.model
        body = {
            "model": model,
            "messages": messages,
            "response_format": {
                "type": "json_schema",
                "json_schema": {"name": schema_name, "strict": True, "schema": schema},
            },
        }
        started = time.monotonic()
        future = self._pool.submit(self._post, body, limit)
        try:
            response = future.result(timeout=limit)
        except concurrent.futures.TimeoutError:
            future.cancel()
            raise LLMTimeout(f"OpenAI call exceeded the {limit:.1f}s hard timeout") from None
        latency = time.monotonic() - started
        data, usage = _parse(response)
        return LLMResult(data=data, model=model, latency_s=latency, usage=usage)

    def _post(self, body: dict, limit: float) -> httpx.Response:
        try:
            return self._http.post(
                "/chat/completions", json=body, timeout=httpx.Timeout(limit, connect=min(limit, 5.0))
            )
        except httpx.TimeoutException:
            raise LLMTimeout(f"OpenAI request timed out after {limit:.1f}s") from None
        except httpx.HTTPError as exc:
            raise LLMServerError(f"OpenAI request failed ({type(exc).__name__})") from None

    def close(self) -> None:
        self._http.close()
        self._pool.shutdown(wait=False, cancel_futures=True)


def _error_code(response: httpx.Response) -> str | None:
    """OpenAI's short error code/type (e.g. ``insufficient_quota``); never the message."""
    try:
        error = response.json().get("error") or {}
    except (ValueError, AttributeError):
        return None
    if not isinstance(error, dict):
        return None
    for key in ("code", "type"):
        value = error.get(key)
        if isinstance(value, str) and value.replace("_", "").isalnum() and len(value) <= 64:
            return value
    return None


def _retry_after(response: httpx.Response) -> float | None:
    for header, scale in (("retry-after-ms", 0.001), ("retry-after", 1.0)):
        value = response.headers.get(header)
        if value:
            try:
                return max(0.0, float(value) * scale)
            except ValueError:
                pass
    return None


def _parse(response: httpx.Response) -> tuple[dict, dict]:
    status = response.status_code
    if status != 200:
        code = _error_code(response)
        detail = f"HTTP {status}" + (f", {code}" if code else "")
        if code == "insufficient_quota":
            raise LLMQuotaExceeded(
                f"OpenAI says insufficient_quota ({detail}): the account is out of credit or over its "
                "spending limit. Add billing at platform.openai.com; until then every decision falls back."
            )
        if status == 429:
            raise LLMRateLimited(f"OpenAI rate limit ({detail})", retry_after=_retry_after(response))
        if status in (401, 403):
            raise LLMAuthError(f"OpenAI rejected the API key ({detail}); check OPENAI_API_KEY")
        if status >= 500:
            raise LLMServerError(f"OpenAI server error ({detail})")
        raise LLMRequestError(f"OpenAI rejected the request ({detail})")
    try:
        payload = response.json()
        message = payload["choices"][0]["message"]
    except (ValueError, KeyError, IndexError, TypeError):
        raise LLMBadOutput("OpenAI response had no message") from None
    if message.get("refusal"):
        raise LLMBadOutput("the model refused to answer")
    try:
        data = json.loads(message.get("content") or "")
    except ValueError:
        raise LLMBadOutput("the model's reply was not valid JSON") from None
    if not isinstance(data, dict):
        raise LLMBadOutput("the model's reply was not a JSON object")
    usage = payload.get("usage") if isinstance(payload.get("usage"), dict) else {}
    usage = {k: usage.get(k) for k in ("prompt_tokens", "completion_tokens", "total_tokens") if k in usage}
    return data, usage
