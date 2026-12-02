"""Regenerate agent/pokemon/data/{species,moves}.json from Pokémon Showdown's data.

    mkdir -p /tmp/showdown && cd /tmp/showdown
    curl -O https://play.pokemonshowdown.com/data/pokedex.json
    curl -O https://play.pokemonshowdown.com/data/moves.json
    cd - && python scripts/vendor_showdown.py /tmp/showdown agent/pokemon/data

Keeps only what the agent uses: species types, base stats, abilities; move
type, category, base power, target, priority, flags and hit count.
"""
import json, re, sys
src, out = sys.argv[1], sys.argv[2]
def to_id(s): return re.sub(r"[^a-z0-9]", "", str(s or "").lower())
dex = json.load(open(f"{src}/pokedex.json")); moves = json.load(open(f"{src}/moves.json"))
TARGET = {"allAdjacentFoes": "f", "allAdjacent": "a", "adjacentAlly": "l", "self": "s", "allySide": "s",
          "foeSide": "s", "all": "s", "allies": "s", "allyTeam": "s", "adjacentAllyOrSelf": "s"}
CAT = {"Physical": "p", "Special": "s", "Status": "x"}
species = {}
for sid, d in dex.items():
    if d.get("num", 0) <= 0 or not isinstance(d.get("baseStats"), dict):
        continue  # CAP / custom entries
    b = d["baseStats"]
    species[to_id(sid)] = {"t": [t.lower() for t in d["types"]],
                           "b": [b["hp"], b["atk"], b["def"], b["spa"], b["spd"], b["spe"]],
                           "a": sorted({to_id(a) for a in (d.get("abilities") or {}).values()})}
mv = {}
for mid, m in moves.items():
    if m.get("num", 0) <= 0 or m.get("isZ") or m.get("isMax"):
        continue
    hits = m.get("multihit")
    entry = {"t": m["type"].lower(), "c": CAT[m["category"]], "p": int(m.get("basePower") or 0),
             "r": int(m.get("priority") or 0), "g": TARGET.get(m.get("target"), "n"),
             "f": sorted(k for k, v in (m.get("flags") or {}).items() if v)}
    if hits:
        entry["h"] = hits
    if m.get("stallingMove"):
        entry["f"].append("stalling")
    mv[to_id(mid)] = entry
import datetime
meta = {"source": "https://play.pokemonshowdown.com/data/{pokedex,moves}.json",
        "downloaded": datetime.date.today().isoformat()}
json.dump({"_meta": meta, **species}, open(f"{out}/species.json", "w"), separators=(",", ":"), sort_keys=True)
json.dump({"_meta": meta, **mv}, open(f"{out}/moves.json", "w"), separators=(",", ":"), sort_keys=True)
print(len(species), "species", len(mv), "moves")
