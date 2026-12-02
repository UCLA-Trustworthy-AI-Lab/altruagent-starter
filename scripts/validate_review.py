"""Run identical offline regression/stress tests against a commit and the working tree.

Usage from the repo root:
    .venv/Scripts/python.exe scripts/validate_review.py
    python scripts/validate_review.py --baseline 6bf9dc7

Original failures are expected. A nonzero exit means the updated suite failed,
test collection/import verification failed, or the case sets did not match.
Uses the current interpreter/dependencies for both versions and never checks
out or changes tracked source. Saved artifacts are under review_validation/.
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET
import zipfile

REPO = Path(__file__).resolve().parents[1]
TESTS = ("test_review_fixes.py", "test_review_stress.py")
DEFAULT_BASELINE = "6bf9dc7"


def _run(root: Path, output: Path, label: str) -> dict:
    env = dict(os.environ)
    env.pop("PYTHONPATH", None)
    # Verify the isolated run really imports all three packages from its own tree.
    probe = (
        "import json,agent.pokemon.battle,agent.werewolf.stats,altruagent; "
        "print(json.dumps([m.__file__ for m in "
        "[agent.pokemon.battle,agent.werewolf.stats,altruagent]]))"
    )
    paths = json.loads(subprocess.check_output([sys.executable, "-c", probe], cwd=root, env=env, text=True))
    if not all(Path(p).resolve().is_relative_to(root.resolve()) for p in paths):
        raise RuntimeError(f"{label} imported source outside its own directory: {paths}")

    xml = output / f"{label}.junit.xml"
    command = [sys.executable, "-m", "pytest", "-q", "--tb=short", "--durations=10",
               "-p", "no:cacheprovider", f"--junitxml={xml}",
               *[f"tests/{name}" for name in TESTS]]
    result = subprocess.run(command, cwd=root, env=env, capture_output=True, text=True, encoding="utf-8",
                            errors="replace")
    (output / f"{label}.txt").write_text(result.stdout + result.stderr, encoding="utf-8")
    if result.returncode not in (0, 1) or not xml.exists():
        raise RuntimeError(f"{label} did not complete its tests; inspect {output / (label + '.txt')}")
    report = ET.parse(xml)
    cases = []
    for case in report.iter("testcase"):
        failure, error, skipped = case.find("failure"), case.find("error"), case.find("skipped")
        status = "error" if error is not None else "failed" if failure is not None else "skipped" if skipped is not None else "passed"
        detail = error if error is not None else failure
        cases.append({"id": f"{case.attrib['classname']}::{case.attrib['name']}", "status": status,
                      "seconds": float(case.attrib.get("time", 0)),
                      "detail": detail.attrib.get("message", "") if detail is not None else None})
    counts = {status: sum(c["status"] == status for c in cases) for status in ("passed", "failed", "error", "skipped")}
    counts["total"] = len(cases)
    print(f"{label}: {counts}", flush=True)
    return {"exit_code": result.returncode, "counts": counts, "source_files": paths, "cases": cases}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--baseline", default=DEFAULT_BASELINE, help="Original commit to compare (default: %(default)s)")
    args = parser.parse_args()
    commit = subprocess.check_output(["git", "rev-parse", "--verify", "--end-of-options", f"{args.baseline}^{{commit}}"],
                                     cwd=REPO, text=True).strip()
    parent = REPO / "review_validation"
    parent.mkdir(exist_ok=True)
    output = Path(tempfile.mkdtemp(prefix="comparison-", dir=parent))
    original = output / "original"
    original.mkdir()
    archive_bytes = subprocess.check_output(["git", "archive", "--format=zip", commit], cwd=REPO)
    with zipfile.ZipFile(io.BytesIO(archive_bytes)) as archive:
        for entry in archive.infolist():
            if not (original / entry.filename).resolve().is_relative_to(original.resolve()):
                raise RuntimeError("Archive path escaped the comparison directory")
        archive.extractall(original)
    for name in TESTS:
        shutil.copyfile(REPO / "tests" / name, original / "tests" / name)
    print(f"Artifacts: {output}", flush=True)
    old = _run(original, output, "original")
    new = _run(REPO, output, "updated")
    old_cases = {c["id"]: c["status"] for c in old["cases"]}
    new_cases = {c["id"]: c["status"] for c in new["cases"]}
    same_cases = old_cases.keys() == new_cases.keys()
    summary = {"created_utc": datetime.now(timezone.utc).isoformat(), "baseline_commit": commit,
               "python": sys.version, "same_test_cases": same_cases,
               "original": old, "updated": new,
               "fixed_cases": sorted(k for k in new_cases if old_cases.get(k) == "failed" and new_cases[k] == "passed"),
               "regressed_cases": sorted(k for k in new_cases if old_cases.get(k) == "passed" and new_cases[k] != "passed")}
    (output / "comparison.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
    with (output / "dependencies.txt").open("w", encoding="utf-8") as handle:
        subprocess.run([sys.executable, "-m", "pip", "freeze"], cwd=REPO, stdout=handle, check=True)
    print(f"Identical test sets: {same_cases}; improved cases: {len(summary['fixed_cases'])}; "
          f"regressed cases: {len(summary['regressed_cases'])}")
    return 0 if same_cases and new["exit_code"] == 0 and not old["counts"]["error"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
