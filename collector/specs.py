"""Model-level spec fallbacks and drivetrain helpers.

Used only when a listing source does not supply a field.  Values come from
the model's factory configuration, not from another car listing.  A source
value always wins.  Unknown models stay empty rather than being guessed.
"""
from __future__ import annotations

import re
from typing import Any, Dict, Optional

try:
    from .common import clean_text, normalize_body, normalize_fuel
except ImportError:  # pragma: no cover
    from common import clean_text, normalize_body, normalize_fuel  # type: ignore


def _low(value: Any) -> str:
    return re.sub(r"\s+", " ", str(value or "").strip().lower())


def _has(text: str, *words: str) -> bool:
    return any(w in text for w in words)


# (make regex, model regex, drivetrain, optional trim regex)
_DRIVETRAIN_RULES = [
    # Toyota
    (r"toyota", r"sequoia|land cruiser|4runner|tacoma|tundra", "4WD", None),
    (r"toyota", r"corolla(?!\s+cross)|camry|prius|crown(?!\s+signia)|\bc-?hr\b|sienna", "FWD", None),
    (r"toyota", r"rav4|venza|highlander|crown\s+signia|corolla\s+cross|bz4x", "AWD", None),
    (r"toyota", r"gr86|supra|mirai", "RWD", None),
    (r"toyota", r"gr\s+corolla", "AWD", None),
    # Lexus
    (r"lexus", r"\b(gx|lx)\b", "4WD", None),
    (r"lexus", r"\b(nx|rx|tx|ux|rz)\b", "AWD", None),
    (r"lexus", r"\b(is|es|ls|rc|lc)\b", "RWD", r"\bawd\b|all[- ]wheel"),
    (r"lexus", r"\b(is|es|ls|rc|lc)\b", "FWD", None),
    # Honda / Acura
    (r"honda", r"\b(pilot|passport|ridgeline)\b", "AWD", None),
    (r"honda", r"\bcr-?v\b", "AWD", None),
    (r"honda", r"\bhr-?v\b", "FWD", None),
    (r"honda", r"civic|accord|odyssey|prelude", "FWD", None),
    (r"acura", r"mdx|rdx|zdx", "AWD", None),
    (r"acura", r"integra|tlx|adx", "FWD", None),
    # Hyundai / Kia
    (r"hyundai", r"santa", "AWD", r"calligraphy|sel\b|limited"),
    (r"hyundai", r"santa", "FWD", None),
    (r"hyundai", r"tucson|palisade|kona|ioniq", "AWD", None),
    (r"hyundai", r"elantra|sonata|venue|accent", "FWD", None),
    (r"kia", r"telluride|sportage|seltos|sorento|carnival", "AWD", None),
    (r"kia", r"k5|forte|soul|rio", "FWD", None),
    # Nissan / Infiniti
    (r"nissan", r"frontier|titan|pathfinder|armada", "4WD", None),
    (r"nissan", r"murano|rogue|ariya|kicks", "AWD", None),
    (r"nissan", r"altima|sentra|versa|leaf", "FWD", None),
    (r"infiniti", r"qx80|qx60|qx50|qx55|qx65", "4WD", None),
    (r"infiniti", r"q50|q60", "RWD", None),
    # Mazda / Subaru
    (r"mazda", r"cx-5|cx-50|cx-90|cx-70|cx-30", "AWD", None),
    (r"mazda", r"mazda3|mazda 3", "FWD", None),
    (r"mazda", r"mx-5|miata", "RWD", None),
    (r"subaru", r"brz", "RWD", None),
    (r"subaru", r"crosstrek|forester|outback|ascent|impreza|wrx|solterra|trailseeker", "AWD", None),
    # GM
    (r"chevrolet", r"tahoe|suburban|silverado|colorado|traverse|trailblazer|blazer", "4WD", None),
    (r"chevrolet", r"equinox|trax|malibu|bolt|camaro", "FWD", r"\bawd\b|all[- ]wheel|rs\b|activ\b|premier\b"),
    (r"chevrolet", r"equinox|trax|malibu", "FWD", None),
    (r"chevrolet", r"corvette|camaro", "RWD", None),
    (r"gmc", r"acadia|terrain", "AWD", r"\bawd\b|denali|at4"),
    (r"gmc", r"acadia|terrain", "FWD", None),
    (r"gmc", r"sierra|yukon|canyon|hummer", "4WD", None),
    (r"buick", r"enclave|encore|envision|envista", "FWD", r"\bawd\b|avenir|sport touring"),
    (r"buick", r"enclave|encore|envision|envista", "FWD", None),
    (r"cadillac", r"escalade", "4WD", r"4wd|awd|platinum|sport|premium luxury"),
    (r"cadillac", r"escalade", "RWD", None),
    (r"cadillac", r"lyriq|optiq|xt5|xt4|xt6", "AWD", None),
    (r"cadillac", r"ct4|ct5", "RWD", None),
    # Ford / Lincoln
    (r"ford", r"f-?[45678]50|f-?650|f-?750|e-?[34]50", "RWD", None),
    (r"ford", r"f-?150|f-?250|f-?350|ranger|super\s*duty|\bsuper\b", "4WD", None),
    (r"ford", r"explorer", "AWD", r"\bst\b|tremor|platinum"),
    (r"ford", r"explorer", "RWD", None),
    (r"ford", r"bronco|expedition|expedition max", "4WD", None),
    (r"ford", r"escape|edge|maverick|bronco sport", "AWD", None),
    (r"ford", r"mustang", "RWD", None),
    (r"ford", r"transit|e-?series|maverick", "FWD", None),
    (r"lincoln", r"navigator|aviator|nautilus|corsair", "AWD", None),
    (r"lincoln", r"continental|mkz", "FWD", None),
    # Volkswagen / Mitsubishi
    (r"volkswagen", r"atlas|tiguan|taos|id\.?[4-7]", "AWD", None),
    (r"volkswagen", r"jetta|golf|passat|arteon|beetle", "FWD", None),
    (r"mitsubishi", r"outlander|eclipse\s+cross", "AWD", r"\bgt\b|sel\b|se\b|awd"),
    (r"mitsubishi", r"outlander|eclipse\s+cross", "FWD", None),
    (r"mitsubishi", r"mirage|eclipse", "FWD", None),
    # Luxury / others
    (r"bmw", r"x[1-7]m?|xm|ix[1-3]?|x[4-7]", "AWD", None),
    (r"bmw", r"\d\s*series|m[3458]|i[457]", "RWD", None),
    (r"mercedes-benz|mercedes", r"gla|glb|glc|gle|gls|g-class|g\s?class|g\s?550|g\s?63|eqb|eqc|eqe\s+suv|eqs\s+suv", "AWD", None),
    (r"mercedes-benz|mercedes", r"a-class|c-class|e-class|s-class|cla|cls|sl|cle|\bc\s*300\b|\bc\s*class\b", "RWD", None),
    (r"audi", r"q[3-8]|sq[3-8]|e-tron", "AWD", None),
    (r"audi", r"a[3-8]|s[3-8]|rs[3-7]", "AWD", None),
    (r"porsche", r"macan|cayenne", "AWD", None),
    (r"porsche", r"911|cayman|boxster|taycan|panamera", "RWD", None),
    (r"volvo", r"xc[4-9]|ex[3-9]|c[4-7]|s[6-9]|v[6-9]", "AWD", None),
    (r"land rover|range rover", r".+", "4WD", None),
    (r"jaguar", r".+", "AWD", None),
    (r"genesis", r"gv[6-9]|gv70|gv80|gv60", "AWD", None),
    (r"genesis", r"g[7-9]0", "RWD", None),
    (r"mini", r"countryman", "AWD", r"all4|awd|jcw"),
    (r"mini", r"countryman|clubman|oxford|cooper|convertible|\b[2-5]\b", "FWD", None),
    (r"jeep", r"wrangler|gladiator|grand cherokee|cherokee|compass|renegade|wagoneer|commander", "4WD", None),
    (r"dodge", r"durango|hornet", "AWD", None),
    (r"chrysler", r"pacifica|voyager", "FWD", None),
    (r"ram", r"1500|2500|3500|pro", "4WD", None),
    (r"dodge", r"charger|challenger", "RWD", None),
]


def infer_drivetrain(make: Any, model: Any, trim: Any = None, fuel: Any = None) -> Optional[str]:
    """Return AWD/FWD/4WD/RWD/2WD from trim or the model's factory layout."""
    make_l = _low(make)
    model_l = _low(model)
    trim_l = _low(trim)
    blob = f"{trim_l} {model_l}"
    # Explicit words in trim/model always win.
    if re.search(r"\bawd\b|all[- ]wheel|\bxdrive\b|\bquattro\b|4matic|\ball4\b|sh-awd", blob):
        return "AWD"
    if re.search(r"\b4wd\b|\b4x4\b|four[- ]wheel", blob):
        return "4WD"
    if re.search(r"\brwd\b|rear[- ]wheel", blob):
        return "RWD"
    if re.search(r"\bfwd\b|front[- ]wheel", blob):
        return "FWD"
    if re.search(r"\b2wd\b", blob):
        return "2WD"
    for make_re, model_re, value, trim_re in _DRIVETRAIN_RULES:
        if not re.search(make_re, make_l):
            continue
        if not re.search(model_re, model_l):
            continue
        if trim_re and not re.search(trim_re, trim_l):
            continue
        return value
    return None


# Curated body/fuel defaults for DealerOn inventory when the feed only gives
# marketing series/trim.  Explicit model words are checked first.
_BODY_RULES = [
    (r"\b(minivan|sienna|odyssey|carnival|pacifica)\b", "Minivan"),
    (r"\b(tacoma|tundra|frontier|ranger|maverick|f-?150|f-?250|f-?350|silverado|sierra|colorado|canyon|ridgeline|gladiator|titan|super\s*duty|proMaster)\b", "Truck"),
    (r"\b(rav4|highlander|crosstrek|forester|outback|ascent|explorer|escape|bronco|expedition|equinox|traverse|tahoe|suburban|pilot|passport|cr-?v|hr-?v|sportage|seltos|sorento|telluride|tucson|santa\s*fe|santa\s*cruz|palisade|kona|rogue|murano|pathfinder|armada|qx60|qx80|cx-5|cx-50|cx-90|cx-30|murano|outlander|eclipse\s*cross|atlas|tiguan|taos|x[1-7]|gl[abc e]|gle|gls|q[3-8]|macan|cayenne|xc[4-9]|corolla\s*cross|crown\s+signia|4runner|sequoia|land\s*cruiser|venza|c-?hr|passport|wrangler|cherokee|durango|enclave|encore|envision|envista|acadia|terrain|escalade|lyriq|optiq|xt[4-6]|nautilus|aviator|navigator|corsair|gv[67]0|gv80|rx|nx|tx|ux|gx|lx|mdx|rdx)\b", "SUV"),
    (r"\b(prius|impreza|golf|mazda3 hatch|corolla hatch|gr\s+corolla|venue)\b", "Hatchback"),
    (r"\b(convertible|boxster|cabriolet|spyder|roadster)\b", "Convertible"),
    (r"\b(coupe|gr86|brz|supra|mustang|camaro|corvette|911|cayman|challenger|charger)\b", "Coupe"),
    (r"\b(camry|corolla|civic|accord|elantra|sonata|altima|sentra|malibu|jetta|passat|mazda3|mazda 3|impreza|wrx|legacy|es|is|ls|ct4|ct5|a[3-8]|c-class|e-class|s-class|3\s+series|5\s+series|g70|g80|continental|mkz|prius)\b", "Sedan"),
    (r"\b(transit|proMaster|metris|sprinter)\b", "Van"),
]


def infer_body_type(make: Any, model: Any, trim: Any = None) -> Optional[str]:
    blob = _low(f"{model} {trim}")
    if not blob.strip():
        return None
    for pattern, value in _BODY_RULES:
        if re.search(pattern, blob):
            return value
    make_l = _low(make)
    if make_l == "subaru" and "outback" in blob:
        return "Wagon"
    return None


_EV_MODEL_RE = re.compile(
    r"\b(bolt|equinox\s+ev|blazer\s+ev|silverado\s+ev|mach[\s-]?e|lightning|prologue|bz4x|solterra|"
    r"trailseeker|uncharted|ioniq|niro\s+ev|kona\s+electric|leaf|ariya|id[\s.]?[4-7]|model\s+[3sxy]|"
    r"cybertruck|hummer\s+ev|lyriq|optiq|escalade\s+iq|taycan|e[\s-]?tron|eq[bs]|polestar|tesla|rivian|lucid|\bbz\b|\bbz4x\b)\b",
    re.I,
)
_HYBRID_ONLY_MODELS = re.compile(
    r"camry|prius|crown(?!\s+signia)|sienna|venza|land\s+cruiser|corolla\s+hybrid|"
    r"rav4\s+hybrid|highlander\s+hybrid|grand\s+highlander\s+hybrid|corolla\s+cross\s+hybrid|"
    r"crown\s+signia|sequoia|4runner\s+i-force\s+max|tundra\s+i-force\s+max|tacoma\s+i-force\s+max|accord\s+hybrid|"
    r"civic\s+hybrid|cr-?v\s+hybrid|escape\s+hybrid|maverick\s+hybrid|f-?150\s+hybrid|"
    r"tucson\s+hybrid|sportage\s+hybrid|sorento\s+hybrid|santa\s+fe\s+hybrid|elantra\s+hybrid|"
    r"sonata\s+hybrid|altima\s+hybrid|rogue\s+hybrid|palisade\s+hybrid|odyssey\s+hybrid",
    re.I,
)


def infer_fuel_type(make: Any, model: Any, trim: Any = None, year: Any = None) -> Optional[str]:
    blob = _low(f"{model} {trim}")
    if not blob:
        return None
    if re.search(r"plug[- ]?in|\bphev\b|\bprime\b", blob):
        return "Plug-in Hybrid"
    if _EV_MODEL_RE.search(blob):
        return "Electric"
    if "hybrid" in blob:
        return "Hybrid"
    # 2026+ RAV4 (non-plug-in) is hybrid-only in the US market.
    try:
        y = int(year) if year is not None else 0
    except Exception:
        y = 0
    if re.search(r"\brav4\b", blob) and y >= 2026:
        return "Hybrid"
    if _HYBRID_ONLY_MODELS.search(blob):
        return "Hybrid"
    if "diesel" in blob:
        return "Diesel"
    return None


def infer_transmission(make: Any, model: Any, trim: Any = None) -> Optional[str]:
    blob = _low(f"{model} {trim}")
    if re.search(r"\bmanual\b|\b6mt\b|\bmt\b", blob):
        return "Manual"
    if re.search(r"\bcvt\b|ecvt|continuously variable", blob):
        return "CVT"
    if re.search(r"\bdct\b|dual[- ]clutch", blob):
        return "Automatic"
    return None


def fill_drivetrain_for_car(car: Dict[str, Any]) -> None:
    """Fill only an empty drivetrain on a normalized listing dict."""
    if not isinstance(car, dict):
        return
    if clean_text(car.get("drivetrain")):
        return
    value = infer_drivetrain(
        car.get("make"), car.get("model"), car.get("trim"),
        car.get("fuel_type") or car.get("fuel"),
    )
    if value:
        car["drivetrain"] = value


def fill_missing_specs_for_car(car: Dict[str, Any]) -> None:
    """Fill empty drivetrain/body/fuel from model specs without changing values."""
    if not isinstance(car, dict):
        return
    if not clean_text(car.get("drivetrain")):
        value = infer_drivetrain(car.get("make"), car.get("model"), car.get("trim"), car.get("fuel_type"))
        if value:
            car["drivetrain"] = value
    if not clean_text(car.get("body_type")):
        value = infer_body_type(car.get("make"), car.get("model"), car.get("trim"))
        if value:
            car["body_type"] = normalize_body(value) or value
    if not clean_text(car.get("fuel_type")):
        value = infer_fuel_type(car.get("make"), car.get("model"), car.get("trim"), car.get("year"))
        if value:
            car["fuel_type"] = normalize_fuel(value) or value
