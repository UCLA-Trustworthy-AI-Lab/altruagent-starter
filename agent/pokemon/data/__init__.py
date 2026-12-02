"""Static Pokémon data: type chart, natures, species and moves.

Species and moves come from Pokémon Showdown's own data
(play.pokemonshowdown.com/data/pokedex.json and moves.json, vendored as compact
JSON next to this file: ``species.json``, ``moves.json``; regenerate with
scripts/vendor_showdown.py). They are loaded once at import.

The small hand-written tables below are only a fallback for a name Showdown's
data doesn't have; a name found in neither is reported once on stdout. The
server's own data (battle, Team Preview) still wins over both.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

TYPES = ["normal", "fire", "water", "electric", "grass", "ice", "fighting", "poison", "ground",
         "flying", "psychic", "bug", "rock", "ghost", "dragon", "dark", "steel", "fairy"]

# attacking type -> {defending type: multiplier}; absent = 1.0
_CHART_TEXT = """
normal: rock .5 ghost 0 steel .5
fire: fire .5 water .5 grass 2 ice 2 bug 2 rock .5 dragon .5 steel 2
water: fire 2 water .5 grass .5 ground 2 rock 2 dragon .5
electric: water 2 electric .5 grass .5 ground 0 flying 2 dragon .5
grass: fire .5 water 2 grass .5 poison .5 ground 2 flying .5 bug .5 rock 2 dragon .5 steel .5
ice: fire .5 water .5 grass 2 ice .5 ground 2 flying 2 dragon 2 steel .5
fighting: normal 2 ice 2 poison .5 flying .5 psychic .5 bug .5 rock 2 ghost 0 dark 2 steel 2 fairy .5
poison: grass 2 poison .5 ground .5 rock .5 ghost .5 steel 0 fairy 2
ground: fire 2 electric 2 grass .5 poison 2 flying 0 bug .5 rock 2 steel 2
flying: electric .5 grass 2 fighting 2 bug 2 rock .5 steel .5
psychic: fighting 2 poison 2 psychic .5 dark 0 steel .5
bug: fire .5 grass 2 fighting .5 poison .5 flying .5 psychic 2 ghost .5 dark 2 steel .5 fairy .5
rock: fire 2 ice 2 fighting .5 ground .5 flying 2 bug 2 steel .5
ghost: normal 0 psychic 2 ghost 2 dark .5
dragon: dragon 2 steel .5 fairy 0
dark: fighting .5 psychic 2 ghost 2 dark .5 fairy .5
steel: fire .5 water .5 electric .5 ice 2 rock 2 steel .5 fairy 2
fairy: fire .5 fighting 2 poison .5 dragon 2 dark 2 steel .5
"""

CHART: dict[str, dict[str, float]] = {}
for _line in _CHART_TEXT.strip().splitlines():
    _atk, _rest = _line.split(":")
    _tokens = _rest.split()
    CHART[_atk.strip()] = {_tokens[i]: float(_tokens[i + 1]) for i in range(0, len(_tokens), 2)}

# Abilities that make the holder immune to a type.
IMMUNITY_ABILITIES = {
    "levitate": "ground", "flashfire": "fire", "wellbakedbody": "fire",
    "waterabsorb": "water", "stormdrain": "water", "dryskin": "water",
    "voltabsorb": "electric", "lightningrod": "electric", "motordrive": "electric",
    "sapsipper": "grass", "eartheater": "ground",
}

NATURES = {  # nature -> (raised stat, lowered stat)
    "adamant": ("atk", "spa"), "lonely": ("atk", "def"), "brave": ("atk", "spe"), "naughty": ("atk", "spd"),
    "modest": ("spa", "atk"), "mild": ("spa", "def"), "quiet": ("spa", "spe"), "rash": ("spa", "spd"),
    "bold": ("def", "atk"), "impish": ("def", "spa"), "relaxed": ("def", "spe"), "lax": ("def", "spd"),
    "calm": ("spd", "atk"), "careful": ("spd", "spa"), "sassy": ("spd", "spe"), "gentle": ("spd", "def"),
    "jolly": ("spe", "spa"), "timid": ("spe", "atk"), "hasty": ("spe", "def"), "naive": ("spe", "spd"),
}

STATS = ("hp", "atk", "def", "spa", "spd", "spe")


def to_id(name: object) -> str:
    """Showdown-style id: lowercase letters and digits only ("Urshifu-Rapid-Strike" -> "urshifurapidstrike")."""
    return re.sub(r"[^a-z0-9]", "", str(name or "").lower())


# id | types | hp atk def spa spd spe
_SPECIES_TEXT = """
incineroar|fire/dark|95 115 90 80 90 60
rillaboom|grass|100 125 90 60 70 85
amoonguss|grass/poison|114 85 70 85 80 30
fluttermane|ghost/fairy|55 55 55 135 135 135
gholdengo|steel/ghost|87 60 95 133 91 84
tornadus|flying|79 115 70 125 80 111
tornadustherian|flying|79 100 80 110 90 121
thundurus|electric/flying|79 115 70 125 80 111
thundurustherian|electric/flying|79 105 70 145 80 101
landorus|ground/flying|89 125 90 115 80 101
landorustherian|ground/flying|89 145 90 105 80 91
enamorus|fairy/flying|74 115 70 135 80 106
urshifu|fighting/dark|100 130 100 63 60 97
urshifurapidstrike|fighting/water|100 130 100 63 60 97
gyarados|water/flying|95 125 79 60 100 81
cresselia|psychic|120 70 110 75 120 85
chienpao|dark/ice|80 120 80 90 65 135
chiyu|dark/fire|55 80 80 135 120 100
tinglu|dark/ground|155 110 125 55 80 45
wochien|dark/grass|85 85 100 95 135 70
dondozo|water|150 100 115 65 65 35
tatsugiri|dragon/water|68 50 60 120 95 82
hatterene|psychic/fairy|57 90 95 136 103 29
indeedee|psychic/normal|60 65 55 105 95 95
indeedeef|psychic/normal|70 55 65 95 105 85
farigiraf|normal/psychic|120 90 70 110 70 60
ironhands|fighting/electric|154 140 108 50 68 50
ironbundle|ice/water|56 80 114 124 60 136
ironvaliant|fairy/fighting|74 130 90 120 60 116
ironboulder|rock/psychic|90 120 80 68 108 124
ironcrown|steel/psychic|90 72 100 122 108 98
ironjugulis|dark/flying|94 80 86 122 80 108
ironmoth|fire/poison|80 70 60 140 110 110
ironleaves|grass/psychic|90 130 88 70 108 104
ragingbolt|electric/dragon|125 73 91 137 89 75
gougingfire|fire/dragon|105 115 121 65 93 91
walkingwake|water/dragon|99 83 91 125 83 109
roaringmoon|dragon/dark|105 139 71 55 101 119
greattusk|ground/fighting|115 131 131 53 53 87
brutebonnet|grass/dark|111 127 99 79 99 55
sandyshocks|electric/ground|85 81 97 121 85 101
kingambit|dark/steel|100 135 120 60 85 50
dragapult|dragon/ghost|88 120 75 100 75 142
dragonite|dragon/flying|91 134 95 100 100 80
garchomp|dragon/ground|108 130 95 80 85 102
salamence|dragon/flying|95 135 80 110 80 100
baxcalibur|dragon/ice|115 145 92 75 86 87
annihilape|fighting/ghost|110 115 80 50 90 90
arcanine|fire|90 110 80 100 80 95
arcaninehisui|fire/rock|95 115 80 95 80 90
whimsicott|grass/fairy|60 67 85 77 75 116
grimmsnarl|dark/fairy|95 120 65 95 75 60
murkrow|dark/flying|60 85 42 85 42 91
pelipper|water/flying|60 50 100 95 70 65
politoed|water|90 75 75 90 100 70
torkoal|fire|70 85 140 85 70 20
ninetales|fire|73 76 75 81 100 100
ninetalesalola|ice/fairy|73 67 75 81 100 109
lilliganthisui|grass/fighting|70 105 75 50 75 105
ursaluna|ground/normal|130 140 105 45 80 50
ursalunabloodmoon|ground/normal|113 70 120 135 65 52
ogerpon|grass|80 120 84 60 96 110
ogerponwellspring|grass/water|80 120 84 60 96 110
ogerponhearthflame|grass/fire|80 120 84 60 96 110
ogerponcornerstone|grass/rock|80 120 84 60 96 110
sneasler|fighting/poison|80 130 60 40 80 120
glimmora|rock/poison|83 55 90 130 81 86
porygon2|normal|85 80 90 105 95 60
clefairy|fairy|70 45 48 60 65 35
maushold|normal|74 75 70 65 75 111
palafin|water|100 70 72 53 62 100
palafinhero|water|100 160 97 106 87 100
volcarona|bug/fire|85 60 65 135 105 100
armarouge|fire/psychic|85 60 100 125 80 75
ceruledge|fire/ghost|75 125 80 60 100 85
talonflame|fire/flying|78 81 71 74 69 126
gastrodon|water/ground|111 83 68 92 82 39
sinistcha|grass/ghost|71 60 106 121 80 70
kommoo|dragon/fighting|75 110 125 100 105 85
metagross|steel/psychic|80 135 130 95 90 70
tyranitar|rock/dark|100 134 110 95 100 61
excadrill|ground/steel|110 135 60 50 65 88
rotomwash|electric/water|50 65 107 105 107 86
rotomheat|electric/fire|50 65 107 105 107 86
heatran|fire/steel|91 90 106 130 106 77
zamazenta|fighting|92 120 115 80 115 138
zamazentacrowned|fighting/steel|92 130 145 80 145 128
zacian|fairy|92 130 115 80 115 138
zaciancrowned|fairy/steel|92 150 115 80 115 148
calyrexshadow|psychic/ghost|100 85 80 165 100 150
calyrexice|psychic/ice|100 165 150 85 130 50
kyogre|water|100 100 90 150 140 90
groudon|ground|100 150 140 100 90 90
miraidon|electric/dragon|100 85 100 135 115 135
koraidon|fighting/dragon|100 135 115 85 100 135
lunala|psychic/ghost|137 113 89 137 107 97
solgaleo|psychic/steel|137 137 107 113 89 97
necrozmaduskmane|psychic/steel|97 157 127 113 109 77
necrozmadawnwings|psychic/ghost|97 113 109 157 127 77
mewtwo|psychic|106 110 90 154 90 130
rayquaza|dragon/flying|105 150 90 150 90 95
terapagos|normal|90 65 85 65 85 60
okidogi|poison/fighting|88 128 115 58 86 80
munkidori|poison/psychic|88 75 66 130 90 106
fezandipiti|poison/fairy|88 91 82 70 125 99
archaludon|steel/dragon|90 105 130 125 65 85
hydrapple|grass/dragon|106 80 110 120 80 44
typhlosionhisui|fire/ghost|73 84 78 119 85 95
kingdra|water/dragon|75 95 95 95 95 85
smeargle|normal|55 20 35 20 45 75
weezinggalar|poison/fairy|65 90 120 85 70 60
dusclops|ghost|40 70 130 60 130 25
oranguru|normal/psychic|90 60 80 90 110 60
scizor|bug/steel|70 130 100 55 80 65
corviknight|flying/steel|98 87 105 53 85 67
hippowdon|ground|108 112 118 68 72 47
milotic|water|95 60 79 100 125 81
sylveon|fairy|95 65 65 110 130 60
gardevoir|psychic/fairy|68 65 65 125 115 80
kilowattrel|electric/flying|70 70 60 105 60 125
bellibolt|electric|109 64 91 103 83 45
regieleki|electric|80 100 50 100 50 200
regidrago|dragon|200 100 50 100 50 80
zapdos|electric/flying|90 90 85 125 90 100
moltres|fire/flying|90 100 90 125 85 90
articuno|ice/flying|90 85 100 95 125 85
goodrahisui|steel/dragon|80 100 100 110 150 60
primarina|water/fairy|80 74 74 126 116 60
meowscarada|grass/dark|76 110 70 81 70 123
skeledirge|fire/ghost|104 75 100 110 75 66
quaquaval|water/fighting|85 120 80 85 75 85
espathra|psychic|95 60 60 101 60 105
"""

# id | type | category (p/s/x=status) | power | priority | target (n=single, f=spread foes, a=spread all, s=self/side/field, l=ally)
_MOVES_TEXT = """
fakeout|normal|p|40|3|n
flareblitz|fire|p|120|0|n
knockoff|dark|p|65|0|n
uturn|bug|p|70|0|n
grassyglide|grass|p|70|0|n
woodhammer|grass|p|120|0|n
highhorsepower|ground|p|95|0|n
drumbeating|grass|p|80|0|n
pollenpuff|bug|s|90|0|n
sludgebomb|poison|s|90|0|n
clearsmog|poison|s|50|0|n
moonblast|fairy|s|95|0|n
shadowball|ghost|s|80|0|n
dazzlinggleam|fairy|s|80|0|f
makeitrain|steel|s|120|0|f
bleakwindstorm|flying|s|100|0|f
hurricane|flying|s|110|0|n
heatwave|fire|s|95|0|f
earthpower|ground|s|90|0|n
stoneedge|rock|p|100|0|n
rockslide|rock|p|75|0|f
earthquake|ground|p|100|0|a
stompingtantrum|ground|p|75|0|n
surgingstrikes|water|p|75|0|n
closecombat|fighting|p|120|0|n
aquajet|water|p|40|1|n
wickedblow|dark|p|80|0|n
suckerpunch|dark|p|70|1|n
waterfall|water|p|80|0|n
icywind|ice|s|55|0|f
electroweb|electric|s|55|0|f
psychic|psychic|s|90|0|n
psyshock|psychic|s|80|0|n
iciclecrash|ice|p|85|0|n
icespinner|ice|p|80|0|n
sacredsword|fighting|p|90|0|n
crunch|dark|p|80|0|n
throatchop|dark|p|80|0|n
overheat|fire|s|130|0|n
darkpulse|dark|s|80|0|n
snarl|dark|s|55|0|f
gigadrain|grass|s|75|0|n
energyball|grass|s|90|0|n
leafstorm|grass|s|130|0|n
wavecrash|water|p|120|0|n
liquidation|water|p|85|0|n
muddywater|water|s|90|0|f
surf|water|s|90|0|a
hydropump|water|s|110|0|n
scald|water|s|80|0|n
originpulse|water|s|110|0|f
precipiceblades|ground|p|120|0|f
waterspout|water|s|150|0|f
eruption|fire|s|150|0|f
thunderbolt|electric|s|90|0|n
thunder|electric|s|110|0|n
discharge|electric|s|80|0|a
voltswitch|electric|s|70|0|n
electrodrift|electric|s|100|0|n
dracometeor|dragon|s|130|0|n
dragonpulse|dragon|s|85|0|n
dragonclaw|dragon|p|80|0|n
outrage|dragon|p|120|0|n
dragondarts|dragon|p|100|0|n
glaiverush|dragon|p|120|0|n
extremespeed|normal|p|80|2|n
doubleedge|normal|p|120|0|n
bodyslam|normal|p|85|0|n
hypervoice|normal|s|90|0|f
boomburst|normal|s|140|0|a
explosion|normal|p|250|0|a
selfdestruct|normal|p|200|0|a
lavaplume|fire|s|80|0|a
sludgewave|poison|s|95|0|a
bulldoze|ground|p|60|0|a
paraboliccharge|electric|s|65|0|a
petalblizzard|grass|p|90|0|a
astralbarrage|ghost|s|120|0|f
glaciallance|ice|p|120|0|f
expandingforce|psychic|s|80|0|n
spiritbreak|fairy|p|75|0|n
playrough|fairy|p|90|0|n
drainpunch|fighting|p|75|0|n
machpunch|fighting|p|40|1|n
aurasphere|fighting|s|80|0|n
focusblast|fighting|s|120|0|n
bravebird|flying|p|120|0|n
acrobatics|flying|p|55|0|n
airslash|flying|s|75|0|n
ironhead|steel|p|80|0|n
flashcannon|steel|s|80|0|n
steelbeam|steel|s|140|0|n
heavyslam|steel|p|80|0|n
behemothblade|steel|p|100|0|n
behemothbash|steel|p|100|0|n
gigatonhammer|steel|p|160|0|n
kowtowcleave|dark|p|85|0|n
lowkick|fighting|p|60|0|n
headlongrush|ground|p|120|0|n
collisioncourse|fighting|p|100|0|n
thunderclap|electric|s|70|1|n
bloodmoon|normal|s|140|0|n
iceshard|ice|p|40|1|n
bulletpunch|steel|p|40|1|n
shadowsneak|ghost|p|40|1|n
vacuumwave|fighting|s|40|1|n
firstimpression|bug|p|90|2|n
upperhand|fighting|p|65|3|n
ivycudgel|grass|p|100|0|n
hornleech|grass|p|75|0|n
powerwhip|grass|p|120|0|n
seedbomb|grass|p|80|0|n
leafblade|grass|p|90|0|n
flowertrick|grass|p|70|0|n
psyblade|psychic|p|80|0|n
zenheadbutt|psychic|p|80|0|n
direclaw|poison|p|80|0|n
gunkshot|poison|p|120|0|n
poisonjab|poison|p|80|0|n
shadowclaw|ghost|p|70|0|n
poltergeist|ghost|p|110|0|n
phantomforce|ghost|p|90|0|n
bitterblade|fire|p|90|0|n
armorcannon|fire|s|120|0|n
torchsong|fire|s|80|0|n
fireblast|fire|s|110|0|n
flamethrower|fire|s|90|0|n
fierydance|fire|s|80|0|n
mysticalfire|fire|s|75|0|n
icebeam|ice|s|90|0|n
blizzard|ice|s|110|0|f
freezedry|ice|s|70|0|n
tripleaxel|ice|p|120|0|n
icepunch|ice|p|75|0|n
thunderpunch|electric|p|75|0|n
wildcharge|electric|p|90|0|n
supercellslam|electric|p|100|0|n
risingvoltage|electric|s|70|0|n
tachyoncutter|steel|s|100|0|n
matchagotcha|grass|s|80|0|f
jetpunch|water|p|60|1|n
flipturn|water|p|60|0|n
hydrosteam|water|s|80|0|n
ragefist|ghost|p|100|0|n
populationbomb|normal|p|80|0|n
weatherball|normal|s|50|0|n
bodypress|fighting|p|80|0|n
foulplay|dark|p|95|0|n
ruination|dark|s|60|0|n
mortalspin|poison|p|30|0|f
rapidspin|normal|p|50|0|n
dynamicpunch|fighting|p|100|0|n
temperflare|fire|p|75|0|n
torchsong|fire|s|80|0|n
alluringvoice|fairy|s|80|0|n
psychicnoise|psychic|s|75|0|n
dragonenergy|dragon|s|150|0|f
fierywrath|dark|s|90|0|f
sandsearstorm|ground|s|100|0|f
wildboltstorm|electric|s|100|0|f
springtidestorm|fairy|s|100|0|f
esperwing|psychic|s|80|0|n
lunarblessing|psychic|x|0|0|s
protect|normal|x|0|4|s
detect|fighting|x|0|4|s
spikyshield|grass|x|0|4|s
kingsshield|steel|x|0|4|s
banefulbunker|poison|x|0|4|s
silktrap|bug|x|0|4|s
burningbulwark|fire|x|0|4|s
followme|normal|x|0|2|s
ragepowder|bug|x|0|2|s
tailwind|flying|x|0|0|s
trickroom|psychic|x|0|-7|s
thunderwave|electric|x|0|0|n
helpinghand|normal|x|0|5|l
partingshot|dark|x|0|0|n
spore|grass|x|0|0|n
sleeppowder|grass|x|0|0|n
willowisp|fire|x|0|0|n
taunt|dark|x|0|0|n
encore|normal|x|0|0|n
nastyplot|dark|x|0|0|s
swordsdance|normal|x|0|0|s
calmmind|psychic|x|0|0|s
dragondance|dragon|x|0|0|s
wideguard|rock|x|0|3|s
quickguard|fighting|x|0|3|s
reflect|psychic|x|0|0|s
lightscreen|psychic|x|0|0|s
auroraveil|ice|x|0|0|s
yawn|normal|x|0|0|n
haze|ice|x|0|0|s
roar|normal|x|0|-6|n
whirlwind|normal|x|0|-6|n
trick|psychic|x|0|0|n
snowscape|ice|x|0|0|s
sunnyday|fire|x|0|0|s
raindance|water|x|0|0|s
coaching|fighting|x|0|0|s
lifedew|water|x|0|0|s
pollenpuff|bug|s|90|0|n
chillyreception|ice|x|0|0|s
shedtail|normal|x|0|0|s
"""


class Species:
    __slots__ = ("id", "types", "base", "abilities")

    def __init__(self, sid: str, types: list[str], base: dict[str, int], abilities: list[str] | None = None) -> None:
        self.id, self.types, self.base, self.abilities = sid, types, base, abilities or []


class Move:
    __slots__ = ("id", "type", "category", "power", "priority", "target", "flags", "hits")

    def __init__(self, mid: str, mtype: str, category: str, power: int, priority: int, target: str,
                 flags: tuple[str, ...] = (), hits: int = 1) -> None:
        self.id, self.type, self.category, self.power = mid, mtype, category, power
        self.priority, self.target, self.flags, self.hits = priority, target, flags, hits

    @property
    def damaging(self) -> bool:
        return self.category in ("physical", "special") and self.power > 0


_CATEGORIES = {"p": "physical", "s": "special", "x": "status"}

# -- hand-written fallback tables ----------------------------------------------------------------
HAND_SPECIES: dict[str, Species] = {}
for _line in _SPECIES_TEXT.strip().splitlines():
    _sid, _types, _stats = _line.split("|")
    HAND_SPECIES[_sid] = Species(_sid, _types.split("/"), dict(zip(STATS, map(int, _stats.split()))))

HAND_MOVES: dict[str, Move] = {}
for _line in _MOVES_TEXT.strip().splitlines():
    _mid, _type, _cat, _pow, _pri, _tgt = _line.split("|")
    HAND_MOVES[_mid] = Move(_mid, _type, _CATEGORIES[_cat], int(_pow), int(_pri), _tgt)

# -- Showdown data ---------------------------------------------------------------------------------
_DIR = Path(__file__).resolve().parent
# Multi-hit moves: expected hits ([2, 5] -> 3; Population Bomb's 10 rolls -> ~7). Triple Axel /
# Triple Kick escalate (20/40/60 -> 120 total), handled through the hand table's 120 power.
_ESCALATING = {"tripleaxel", "triplekick"}


def _expected_hits(hits: object) -> float:
    if isinstance(hits, list) and len(hits) == 2:
        return 3.0 if hits == [2, 5] else (hits[0] + hits[1]) / 2
    if isinstance(hits, int):
        return 7.0 if hits == 10 else float(hits)
    return 1.0


def _load(name: str) -> dict:
    try:
        data = json.loads((_DIR / name).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        print(f"[pokemon] could not load {name}; using the hand-written table only")
        return {}
    data.pop("_meta", None)
    return data


SHOWDOWN_SPECIES: dict[str, Species] = {
    sid: Species(sid, d["t"], dict(zip(STATS, d["b"])), d.get("a")) for sid, d in _load("species.json").items()
}
SHOWDOWN_MOVES: dict[str, Move] = {}
for _mid, _d in _load("moves.json").items():
    _power = _d["p"]
    if _mid in _ESCALATING and _mid in HAND_MOVES:
        _power = HAND_MOVES[_mid].power
    elif _d.get("h"):
        _power = round(_power * _expected_hits(_d["h"]))
    elif _power == 0 and _d["c"] != "x" and _mid in HAND_MOVES:  # variable power (Low Kick, Heavy Slam...)
        _power = HAND_MOVES[_mid].power
    elif _power == 0 and _d["c"] != "x":
        _power = 60
    _flags = tuple(_d.get("f") or ())
    SHOWDOWN_MOVES[_mid] = Move(_mid, _d["t"], _CATEGORIES[_d["c"]], _power, _d["r"], _d["g"], _flags,
                                int(_expected_hits(_d.get("h"))))

SPECIES: dict[str, Species] = {**HAND_SPECIES, **SHOWDOWN_SPECIES}
MOVES: dict[str, Move] = {**HAND_MOVES, **SHOWDOWN_MOVES}

_reported: set[str] = set()


def _report_unknown(kind: str, name: str) -> None:
    if name and name not in _reported:
        _reported.add(name)
        print(f"[pokemon] unknown {kind} {name!r}: not in Showdown data or the fallback table")


def species(name: object) -> Species | None:
    sid = to_id(name)
    if not sid:
        return None
    if sid in SPECIES:
        return SPECIES[sid]
    for suffix in ("incarnate", "f", "m"):  # loose forme matching
        if sid.endswith(suffix) and sid[: -len(suffix)] in SPECIES:
            return SPECIES[sid[: -len(suffix)]]
    _report_unknown("species", sid)
    return None


def move(name: object) -> Move | None:
    mid = to_id(name)
    found = MOVES.get(mid)
    if found is None and mid:
        _report_unknown("move", mid)
    return found
