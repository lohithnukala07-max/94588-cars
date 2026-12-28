"""OdoHunt public dealer-inventory feed collector.

OdoHunt (https://odohunt.com/developers) republishes manufacturer dealer
inventory feeds as public JSON.  No key or login is required.  The API's own
``distance`` field is measured from 3-digit ZIP centroids, so this module
ignores it and recomputes exact straight-line distance from each dealer's ZIP
using ``common.ZipGeocoder``.
"""
from __future__ import annotations

import json
import logging
import re
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

from .common import (
    HOME_ZIP,
    RADIUS_MILES,
    ZipGeocoder,
    canonical_make,
    clean_text,
    format_phone,
    is_new_showroom_vehicle,
    normalize_fuel,
    normalize_listing,
    normalize_vin,
    parse_float,
    parse_int,
    utc_now_iso,
    within_radius,
)

SOURCE_ID = "odohunt"
SOURCE_NAME = "OdoHunt"

API_BASE = "https://odohunt.com/v1"
# OdoHunt allows 60 anonymous requests/minute.  One /makes call plus three
# listing calls per US make is 46 requests, so ~1.05s between requests stays
# comfortably below the limit.
REQUEST_INTERVAL = 1.12
USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
_ACCEPT_JSON = "application/json, text/plain, */*"

# Three complementary slices per make: cheapest, most expensive, newest added.
# Limit is capped by the API at 200.
ORDERS: Tuple[Tuple[str, str, str], ...] = (
    ("cheapest", "price", "asc"),
    ("highest", "price", "desc"),
    ("newest", "added", "desc"),
)


# Some Tesla factory stores in OdoHunt carry placeholder ZIPs (for example
# Colma = 94100, Fremont = 94300) that are not real postal ZIPs.  When a ZIP
# cannot be geocoded we fall back to the city centroid so exact distance can
# still be checked; the placeholder ZIP is not shown.
_CITY_COORDS: Dict[str, Tuple[float, float]] = {
    "colma": (37.6822, -122.4597),
    "fremont": (37.5485, -121.9886),
    "gilroy": (37.0058, -121.5683),
    "mcclellan park": (38.6671, -121.4019),
    "sacramento": (38.5816, -121.4944),
    "san jose": (37.3382, -121.8863),
    "oakland": (37.8044, -122.2712),
    "pleasanton": (37.6624, -121.8747),
    "dublin": (37.7022, -121.9358),
    "livermore": (37.6819, -121.7680),
    "concord": (37.9780, -122.0311),
    "walnut creek": (37.9101, -122.0652),
    "berkeley": (37.8715, -122.2730),
    "san francisco": (37.7749, -122.4194),
    "daly city": (37.6879, -122.4702),
    "san mateo": (37.5630, -122.3255),
    "redwood city": (37.4852, -122.2364),
    "palo alto": (37.4419, -122.1430),
    "mountain view": (37.3861, -122.0839),
    "sunnyvale": (37.3688, -122.0363),
    "santa clara": (37.3541, -121.9552),
    "milpitas": (37.4323, -121.8996),
    "hayward": (37.6688, -122.0808),
    "union city": (37.5934, -122.0438),
    "newark": (37.5297, -122.0402),
    "san leandro": (37.7249, -122.1561),
    "castro valley": (37.6941, -122.0864),
    "tracy": (37.7397, -121.4252),
    "stockton": (37.9577, -121.2908),
    "modesto": (37.6391, -120.9969),
    "manteca": (37.7974, -121.2161),
    "lodi": (38.1341, -121.2722),
    "elk grove": (38.4088, -121.3716),
    "roseville": (38.7521, -121.2880),
    "rocklin": (38.7907, -121.2358),
    "folsom": (38.6780, -121.1761),
    "rancho cordova": (38.5891, -121.3027),
    "vallejo": (38.1041, -122.2566),
    "fairfield": (38.2494, -122.0400),
    "vacaville": (38.3566, -121.9877),
    "napa": (38.2975, -122.2869),
    "santa rosa": (38.4404, -122.7141),
    "petaluma": (38.2324, -122.6367),
    "novato": (38.1074, -122.5697),
    "san rafael": (37.9735, -122.5311),
    "antioch": (38.0049, -121.8058),
    "pittsburg": (38.0280, -121.8847),
    "brentwood": (37.9319, -121.6958),
    "martinez": (38.0194, -122.1341),
}


def _city_coords(city: Optional[str], state: Optional[str]) -> Optional[Tuple[float, float]]:
    """Resolve a city centroid for records with a placeholder/unresolvable ZIP."""
    city_text = clean_text(city)
    if not city_text:
        return None
    state_code = (clean_text(state) or "CA").upper()[:2]
    key = city_text.lower()
    if state_code == "CA" and key in _CITY_COORDS:
        return _CITY_COORDS[key]
    # Rare unknown city: try the public Zippopotam city lookup once.
    try:
        url = f"https://api.zippopotam.us/us/{urllib.parse.quote(state_code)}/{urllib.parse.quote(city_text)}"
        req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "application/json"})
        with urllib.request.urlopen(req, timeout=10, context=ssl.create_default_context()) as resp:
            doc = json.loads(resp.read().decode("utf-8", errors="replace"))
        places = doc.get("places") or []
        if places:
            return (float(places[0]["latitude"]), float(places[0]["longitude"]))
    except Exception:
        return None
    return None


class OdoRateLimit(RuntimeError):
    """Raised when OdoHunt stays rate-limited after honoring Retry-After."""


class _Pacer:
    """Single-process request pacer shared by all collect_odohunt calls."""

    def __init__(self, interval: float) -> None:
        self.interval = interval
        self._last = 0.0

    def wait(self) -> None:
        delay = self.interval - (time.monotonic() - self._last)
        if delay > 0:
            time.sleep(delay)
        self._last = time.monotonic()


_PACER = _Pacer(REQUEST_INTERVAL)
_log = logging.getLogger(__name__)


def _set_status(status: Optional[Dict[str, Any]], **values: Any) -> None:
    if isinstance(status, dict):
        status.update(values)


def _emit(progress: Optional[Callable[[str], None]], status: Optional[Dict[str, Any]], message: str) -> None:
    _set_status(status, message=message)
    _log.info(message)
    if callable(progress):
        try:
            progress(message)
        except Exception:
            pass


def _retry_after_seconds(headers: Any, default: float = 5.0) -> float:
    try:
        value = headers.get("Retry-After") if headers is not None else None
    except Exception:
        value = None
    parsed = parse_float(value)
    if parsed is None:
        try:
            parsed = float(value)
        except Exception:
            parsed = None
    if parsed is None or parsed <= 0:
        parsed = default
    return min(max(float(parsed), 1.0), 45.0)


def _get_json(
    url: str,
    params: Optional[Dict[str, Any]],
    counter: Dict[str, int],
    timeout: int = 45,
) -> Any:
    """GET a JSON document with pacing and Retry-After handling."""
    full_url = url + ("?" + urllib.parse.urlencode(params) if params else "")
    rate_attempts = 0
    error_attempts = 0
    ctx = ssl.create_default_context()
    while True:
        _PACER.wait()
        counter["requests"] = counter.get("requests", 0) + 1
        req = urllib.request.Request(
            full_url,
            headers={"User-Agent": USER_AGENT, "Accept": _ACCEPT_JSON},
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout, context=ctx) as resp:
                raw = resp.read()
            return json.loads(raw.decode("utf-8", errors="replace"))
        except urllib.error.HTTPError as exc:
            try:
                body = exc.read().decode("utf-8", errors="replace")[:300]
            except Exception:
                body = ""
            if exc.code == 429:
                if rate_attempts >= 2:
                    raise OdoRateLimit(f"OdoHunt rate limit (HTTP 429) after retries: {body}") from exc
                wait = _retry_after_seconds(exc.headers, default=8.0)
                rate_attempts += 1
                _log.warning("OdoHunt HTTP 429; waiting %.1fs (Retry-After)", wait)
                time.sleep(wait)
                continue
            if exc.code in (500, 502, 503, 504) and error_attempts < 2:
                error_attempts += 1
                time.sleep(2.0 * error_attempts)
                continue
            raise RuntimeError(f"OdoHunt HTTP {exc.code}: {body}") from exc
        except (urllib.error.URLError, TimeoutError, OSError, ssl.SSLError) as exc:
            if error_attempts < 2:
                error_attempts += 1
                time.sleep(1.5 * error_attempts)
                continue
            raise RuntimeError(f"OdoHunt network error: {exc}") from exc
        except json.JSONDecodeError as exc:
            raise RuntimeError(f"OdoHunt returned invalid JSON: {exc}") from exc


_MODEL_WORD_FIXES = {
    "f-150": "F-150",
    "f-250": "F-250",
    "f-350": "F-350",
    "f-450": "F-450",
    "cr-v": "CR-V",
    "hr-v": "HR-V",
    "cx-5": "CX-5",
    "cx-9": "CX-9",
    "cx-30": "CX-30",
    "cx-50": "CX-50",
    "mx-5": "MX-5",
    "rav4": "RAV4",
    "4runner": "4Runner",
    "id.4": "ID.4",
    "id.5": "ID.5",
    "mach-e": "Mach-E",
    "gv70": "GV70",
    "gv80": "GV80",
    "g70": "G70",
    "g80": "G80",
    "g90": "G90",
}


def _prettify_model(slug: Any) -> Optional[str]:
    text = clean_text(slug)
    if not text:
        return None
    low = text.lower()
    if low in _MODEL_WORD_FIXES:
        return _MODEL_WORD_FIXES[low]
    parts = re.split(r"[-\s]+", text)
    out: List[str] = []
    for part in parts:
        p_low = part.lower()
        if p_low in ("suv", "ev", "phev", "awd", "fwd", "rwd", "4xe", "4x4"):
            out.append(part.upper())
        elif re.fullmatch(r"i[x0-9]+", part, re.I) and p_low.startswith("i"):
            out.append("i" + part[1:].upper())
        elif re.fullmatch(r"e[0-9]+", part, re.I):
            out.append("e" + part[1:])
        elif re.fullmatch(r"\d+[a-z]?", part, re.I):
            out.append(part.upper())
        else:
            out.append(part[:1].upper() + part[1:].lower())
    return " ".join(out)


_MODEL_BODY_RULES: Dict[str, List[Tuple[str, str]]] = {
    "Ford": [
        (r"\b(mustang\s+mach[- ]?e|mach[- ]?e)\b", "SUV"),
        (r"\b(super\s*duty|f-?150|f-?250|f-?350|f-?450|f-?550|f-?600|maverick|ranger)\b", "Truck"),
        (r"\b(bronco(?:\s+sport)?|explorer|expedition|escape|edge|flex|ecosport)\b", "SUV"),
        (r"\bmustang\b", "Coupe"),
        (r"\b(transit|e-?series|econoline)\b", "Van"),
        (r"\b(fusion|taurus)\b", "Sedan"),
    ],
    "Honda": [
        (r"\b(pilot|passport|hr-?v|cr-?v|prologue)\b", "SUV"),
        (r"\bodyssey\b", "Minivan"),
        (r"\bridgeline\b", "Truck"),
        (r"\baccord\b", "Sedan"),
    ],
    "Jeep": [
        (r"\bgladiator\b", "Truck"),
        (r"\b(grand wagoneer|wagoneer|compass|wrangler|cherokee|grand cherokee|renegade|patriot|liberty|commander|recon)\b", "SUV"),
    ],
    "Ram": [
        (r"\bpromaster\b(?!.*chassis)", "Van"),
        (r"\b(1500|2500|3500|4500|5500|7000|chassis cab|pickup)\b", "Truck"),
    ],
    "Toyota": [
        (r"\b(tacoma|tundra)\b", "Truck"),
        (r"\b(sequoia|corolla cross|4runner|land cruiser|grand highlander|highlander|rav4|venza|c-?hr|bz4x|crown signia)\b", "SUV"),
        (r"\bsienna\b", "Minivan"),
        (r"\b(gr86|supra)\b", "Coupe"),
        (r"\bprius\b", "Hatchback"),
        (r"\b(camry|corolla|crown|mirai)\b", "Sedan"),
    ],
    "Subaru": [
        (r"\b(crosstrek|forester|ascent|solterra|trailseeker|uncharted)\b", "SUV"),
        (r"\boutback\b", "Wagon"),
        (r"\bbrz\b", "Coupe"),
        (r"\b(wrx|legacy)\b", "Sedan"),
    ],
    "BMW": [
        (r"\b(x[1-7]m?|xm|ix[1-3]?)\b", "SUV"),
        (r"\bz4\b", "Convertible"),
        (r"\bi3\b", "Hatchback"),
        (r"\b(3 series|5 series|7 series|i4|i5|i7)\b", "Sedan"),
        (r"\b(2 series|8 series)\b", "Coupe"),
    ],
    "Mercedes-Benz": [
        (r"\b(gla|glb|glc|gle|gls|g-class|g class|g 550|g 63|g 580|eqb|eqc)\b", "SUV"),
        (r"\b(eqe|eqs)\s+suv\b", "SUV"),
        (r"\be-class wagon\b", "Wagon"),
        (r"\b(eqe|eqs)\b", "Sedan"),
        (r"\b(a-class|c-class|e-class|s-class|cla|cls)\b", "Sedan"),
        (r"\b(sl|slc|cle cabriolet)\b", "Convertible"),
        (r"\b(sprinter|metris)\b", "Van"),
    ],
    "Audi": [
        (r"\b(sq\d|rs\s*q\d|q\d)\b", "SUV"),
        (r"\b(?:rs\s+)?e-tron\s+gt\b", "Sedan"),
        (r"\be-tron\b", "SUV"),
        (r"\b(a3|a4|a6|a7|a8|s4|s6|s7|s8|rs3|rs6|rs7)\b", "Sedan"),
        (r"\b(tt|r8)\b", "Coupe"),
    ],
    "Lexus": [
        (r"\b(nx|tx|rx|ux|gx|lx|rz)\b", "SUV"),
        (r"\b(is|es|ls)\b", "Sedan"),
        (r"\b(rc|lc)\b", "Coupe"),
        (r"\blm\b", "Minivan"),
    ],
    "Lincoln": [
        (r"\b(nautilus|navigator|aviator|corsair|mkc|mkx)\b", "SUV"),
        (r"\b(continental|mkz)\b", "Sedan"),
    ],
    "Porsche": [
        (r"\b(macan|cayenne)\b", "SUV"),
        (r"\b(taycan|panamera)\b", "Sedan"),
        (r"\b(911|cayman)\b", "Coupe"),
        (r"\bboxster\b", "Convertible"),
    ],
    "Dodge": [
        (r"\bgrand caravan\b", "Minivan"),
        (r"\b(durango|hornet|journey|nitro|aspen)\b", "SUV"),
        (r"\b(charger|dart|avenger)\b", "Sedan"),
        (r"\b(challenger|viper)\b", "Coupe"),
        (r"\bmagnum\b", "Wagon"),
        (r"\bram\b", "Truck"),
    ],
    "Chrysler": [
        (r"\b(pacifica|voyager|town\s*&\s*country|town and country)\b", "Minivan"),
        (r"\bpt cruiser\b", "Wagon"),
        (r"\baspen\b", "SUV"),
        (r"\b(300c?|200|sebring)\b", "Sedan"),
    ],
    "Tesla": [
        (r"\bmodel\s+[yx]\b", "SUV"),
        (r"\bmodel\s+[3s]\b", "Sedan"),
    ],
}


def _infer_body(make: Any, *values: Any) -> Optional[str]:
    """Infer body style from explicit feed text or a known model-family map.

    Explicit words in the feed (Sedan, SUV, Hatchback, ...) always win.  When
    the feed is silent, a curated make/model family map classifies common
    models whose body style is fixed (for example F-150 = Truck, RAV4 = SUV).
    Ambiguous families (a Civic that might be a sedan or hatchback) stay empty
    unless the feed itself says which one it is.
    """
    text = " ".join(str(v) for v in values if v)
    low = text.lower()
    if not low.strip():
        return None
    patterns = (
        (r"\bminivan\b|\bmini[- ]van\b", "Minivan"),
        (r"\bsuvs?\b|sport utility|crossover", "SUV"),
        (r"\btrucks?\b|\bpickups?\b", "Truck"),
        (r"\bwagon\b", "Wagon"),
        (r"\bhatchback\b", "Hatchback"),
        (r"\bconvertible\b|\bcabriolet\b|\broadster\b|\bspyder\b|\bboxster\b", "Convertible"),
        (r"\bcoupe\b|\bcayman\b", "Coupe"),
        (r"\bsedan\b|\bsaloon\b", "Sedan"),
        (r"\bvan\b", "Van"),
    )
    for pattern, label in patterns:
        if re.search(pattern, low):
            return label
    rules = _MODEL_BODY_RULES.get(str(make or "").strip())
    if rules:
        for pattern, label in rules:
            if re.search(pattern, low):
                return label
    return None


def _map_fuel(raw: Dict[str, Any]) -> Optional[str]:
    """Map OdoHunt's induction/hybrid fields without guessing."""
    induction = normalize_fuel(raw.get("induction"))
    hybrid = bool(raw.get("hybrid"))
    text = " ".join(str(raw.get(k) or "") for k in ("model", "series", "trim")).lower()
    if induction == "Plug-in Hybrid":
        return "Plug-in Hybrid"
    if induction in ("Electric", "Diesel", "Flex Fuel", "Hydrogen", "Natural Gas"):
        return induction
    if induction == "Hybrid" or hybrid:
        if re.search(r"plug[- ]?in|\bphev\b|\bprime\b", text):
            return "Plug-in Hybrid"
        return "Hybrid"
    if induction == "Gasoline":
        return "Gasoline"
    # OdoHunt uses induction values such as "Turbo", "Twin Turbo" and
    # "Supercharged" for gasoline engines.  They are not fuel types on their
    # own, so map those common spark-ignition labels to Gasoline; anything
    # unrecognized stays empty instead of being guessed.
    if induction and re.search(r"turbo|supercharg|naturally aspirated|gasoline", induction.lower()):
        return "Gasoline"
    return None


def _engine_text(item: Dict[str, Any]) -> Optional[str]:
    """Build a plain engine description only from fields the feed supplies."""
    parts: List[str] = []
    cylinders = parse_int(item.get("cylinders"))
    if cylinders:
        parts.append(f"{cylinders}-cylinder")
    induction = clean_text(item.get("induction"))
    if induction:
        parts.append(induction)
    horsepower = parse_int(item.get("horsepower"))
    if horsepower:
        parts.append(f"{horsepower} hp")
    return " ".join(parts) if parts else None


def _option_names(item: Dict[str, Any]) -> List[str]:
    names: List[str] = []
    raw_options = item.get("options")
    if isinstance(raw_options, list):
        for option in raw_options:
            name = clean_text(option.get("name") if isinstance(option, dict) else option)
            if name and name not in names:
                names.append(name)
    return names


def _to_raw_listing(
    item: Dict[str, Any],
    scanned: Optional[str],
    make_name: Optional[str],
    now_iso: str,
    zip_fallbacks: Optional[Dict[Tuple[str, str], Tuple[float, float]]] = None,
) -> Optional[Dict[str, Any]]:
    vin = normalize_vin(item.get("vin"))
    url = clean_text(item.get("listing_url"))
    source_id = vin or url
    if not source_id or not url:
        return None

    dealer = item.get("dealer") if isinstance(item.get("dealer"), dict) else {}
    dealer_city = clean_text(dealer.get("city"))
    dealer_state = clean_text(dealer.get("state")) or "CA"
    dealer_zip = clean_text(dealer.get("zip"))
    latitude: Optional[float] = None
    longitude: Optional[float] = None
    if dealer_zip:
        cached = ZipGeocoder.get(dealer_zip, allow_network=False)
        if cached:
            latitude, longitude = cached[0], cached[1]
        else:
            # ZIP could not be resolved (e.g. Tesla placeholder ZIPs).  Use the
            # city centroid instead and omit the invalid ZIP from the record.
            fb = (zip_fallbacks or {}).get((dealer_zip, (dealer_city or "").lower()))
            if not fb:
                fb = _city_coords(dealer_city, dealer_state)
            if fb:
                latitude, longitude = fb[0], fb[1]
            dealer_zip = None

    model = clean_text(item.get("series")) or _prettify_model(item.get("model"))
    make = make_name or item.get("make_name") or canonical_make(item.get("make"))
    trim = clean_text(item.get("trim"))
    photos = item.get("photos") if isinstance(item.get("photos"), list) else []
    photo = clean_text(photos[0]) if photos else clean_text(item.get("photo") or item.get("image"))

    body = _infer_body(make, item.get("series"), item.get("model"), item.get("trim"))
    fuel = _map_fuel(item)

    return {
        "source": SOURCE_ID,
        "source_name": SOURCE_NAME,
        "source_id": source_id,
        "url": url,
        "vin": vin,
        "year": item.get("year"),
        "make": make,
        "model": model,
        "trim": trim,
        "price": item.get("price"),
        "previous_price": item.get("previous_price"),
        "price_note": None,
        "mileage": item.get("miles"),
        "condition": item.get("condition"),
        "body_type": body,
        "fuel_type": fuel,
        "transmission": item.get("transmission"),
        "drivetrain": item.get("drivetrain"),
        "exterior_color": item.get("exterior"),
        "interior_color": item.get("interior"),
        "dealer_name": dealer.get("name"),
        "seller_type": "dealer" if dealer.get("name") else None,
        "address": None,
        "city": dealer_city,
        "state": dealer_state,
        "zip": dealer_zip,
        "latitude": latitude,
        "longitude": longitude,
        "dealer_phone": format_phone(dealer.get("phone")),
        "photo_url": photo,
        "photos": photos,
        "engine": _engine_text(item),
        "horsepower": item.get("horsepower"),
        "features": _option_names(item),
        "date_listed": item.get("first_seen"),
        "last_seen": scanned or now_iso,
        "title_status": None,
        "market_value": None,
        "deal_label": None,
        "description": None,
    }


def _prefetch_zips(zips: Iterable[str]) -> None:
    unique = sorted({str(z).strip() for z in zips if z})
    if not unique:
        return
    with ThreadPoolExecutor(max_workers=8) as pool:
        futures = [pool.submit(ZipGeocoder.get, z) for z in unique]
        for fut in as_completed(futures):
            try:
                fut.result()
            except Exception:
                pass


def collect_odohunt(
    progress: Optional[Callable[[str], None]] = None,
    status: Optional[Dict[str, Any]] = None,
    limit: int = 200,
    makes: Optional[List[str]] = None,
) -> List[Dict[str, Any]]:
    """Collect real OdoHunt listings within 100 straight-line miles of 94588.

    ``makes`` is an optional test/debug filter (for example ``["tesla"]``).
    Production refreshes leave it as None and cover every US make OdoHunt
    publishes.
    """
    status = status if status is not None else {}
    counter: Dict[str, int] = {"requests": 0}
    now_iso = utc_now_iso()
    _set_status(status, partial=False, requests=0)

    try:
        limit_int = int(limit)
    except Exception:
        limit_int = 200
    limit_int = max(1, min(200, limit_int))

    _emit(progress, status, "OdoHunt: checking available makes...")
    makes_doc = _get_json(f"{API_BASE}/makes", None, counter)
    raw_makes = makes_doc.get("makes") if isinstance(makes_doc, dict) else None
    if not isinstance(raw_makes, list):
        raise RuntimeError("OdoHunt /v1/makes returned no makes list")

    us_makes = [
        m
        for m in raw_makes
        if isinstance(m, dict)
        and str(m.get("country") or "US").upper() == "US"
        and str(m.get("make") or "").lower() != "bmwca"
        and clean_text(m.get("make"))
    ]
    if makes:
        wanted = {str(x).strip().lower() for x in makes}
        us_makes = [
            m
            for m in us_makes
            if str(m.get("make")).lower() in wanted or str(m.get("name") or "").lower() in wanted
        ]
    if not us_makes:
        raise RuntimeError("OdoHunt returned no matching US makes")

    raw_records: List[Tuple[Dict[str, Any], Optional[str], Optional[str]]] = []
    failures: List[str] = []
    partial = False
    rate_limited = False

    for idx, make_obj in enumerate(us_makes):
        make_key = str(make_obj.get("make"))
        make_name = clean_text(make_obj.get("name")) or make_key.title()
        for mode, sort, order in ORDERS:
            params = {
                "make": make_key,
                "zip": HOME_ZIP,
                "radius": int(RADIUS_MILES),
                "limit": limit_int,
                "condition": "new",
                "sort": sort,
                "order": order,
            }
            try:
                doc = _get_json(f"{API_BASE}/listings", params, counter)
            except OdoRateLimit as exc:
                failures.append(f"{make_key} {mode}: rate limited")
                partial = True
                rate_limited = True
                _log.warning("OdoHunt stopped early: %s", exc)
                break
            except Exception as exc:  # one failed slice should not drop the make
                failures.append(f"{make_key} {mode}: {exc}")
                partial = True
                continue
            scanned = clean_text(doc.get("scanned")) if isinstance(doc, dict) else None
            listings = doc.get("listings") if isinstance(doc, dict) else None
            if not isinstance(listings, list):
                failures.append(f"{make_key} {mode}: missing listings array")
                partial = True
                continue
            for item in listings:
                if isinstance(item, dict):
                    raw_records.append((item, scanned, make_name))
        _emit(
            progress,
            status,
            f"OdoHunt: {idx + 1}/{len(us_makes)} makes checked ({len(raw_records)} raw listings)",
        )
        if rate_limited:
            break

    if not raw_records:
        detail = "; ".join(failures[:3])
        _set_status(status, partial=True, requests=counter["requests"])
        raise RuntimeError("OdoHunt returned no listings" + (f" ({detail})" if detail else ""))

    # Resolve all dealer ZIPs concurrently once, then normalize/filter.
    zips = []
    city_pairs: Dict[str, List[Tuple[str, str]]] = {}
    for item, _scanned, _make_name in raw_records:
        dealer = item.get("dealer")
        if isinstance(dealer, dict) and dealer.get("zip"):
            zip_text = clean_text(dealer.get("zip")) or ""
            zips.append(zip_text)
            city_pairs.setdefault(zip_text, []).append(
                (clean_text(dealer.get("city")) or "", clean_text(dealer.get("state")) or "CA")
            )
    _prefetch_zips(zips)

    # A second, sequential try for ZIPs that did not resolve, plus city
    # centroids for placeholder ZIPs such as Tesla's 94100/94300/95000.
    zip_fallbacks: Dict[Tuple[str, str], Tuple[float, float]] = {}
    unresolved = sorted({z for z in zips if z and ZipGeocoder.get(z, allow_network=False) is None})
    for z in unresolved[:20]:
        if ZipGeocoder.get(z) is not None:
            continue
        for city, state in city_pairs.get(z, []):
            coords = _city_coords(city, state)
            if coords:
                zip_fallbacks[(z, city.lower())] = coords

    kept: List[Dict[str, Any]] = []
    seen: set = set()
    for item, scanned, make_name in raw_records:
        raw = _to_raw_listing(item, scanned, make_name, now_iso, zip_fallbacks)
        if not raw:
            continue
        key = raw.get("vin") or raw.get("source_id") or raw.get("url")
        if key in seen:
            continue
        seen.add(key)
        listing = normalize_listing(raw, now=now_iso)
        if listing and within_radius(listing) and is_new_showroom_vehicle(listing):
            kept.append(listing)

    if not kept:
        status["partial"] = True
        _set_status(status, requests=counter["requests"])
        raise RuntimeError(
            f"OdoHunt returned {len(raw_records)} raw listings but none resolved inside 100 miles"
        )

    kept.sort(key=lambda x: (x.get("price") or 0, x.get("distance_miles") or 999))
    status["partial"] = bool(partial and (failures or rate_limited))
    _set_status(status, requests=counter["requests"])
    tail = ""
    if rate_limited:
        tail = " (stopped early at rate limit)"
    elif partial and failures:
        tail = f" (partial: {len(failures)} slice(s) failed)"
    _emit(
        progress,
        status,
        f"OdoHunt: {len(kept)} new showroom cars within 100 mi from {len(us_makes)} makes{tail}",
    )
    return kept
