"""Shared helpers for the Car Shopper 94588 data collector.

Only the Python standard library is used.  Everything here is import-safe for
the server, the scheduled refresh, and one-off collector scripts.
"""
from __future__ import annotations

import html
import json
import math
import re
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

HOME_ZIP = "94588"
HOME_CITY = "Pleasanton"
HOME_STATE = "CA"
HOME_LAT = 37.6873
HOME_LON = -121.8957
RADIUS_MILES = 100.0

MIN_PRICE = 500
MAX_PRICE = 500_000

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = PROJECT_ROOT / "data"
ZIP_CACHE_PATH = DATA_DIR / "zip_coords.json"

USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

# Common makes seen in U.S. listings.  Keys are lower-case aliases.
MAKE_ALIASES = {
    "acura": "Acura",
    "alfa romeo": "Alfa Romeo",
    "alfa-romeo": "Alfa Romeo",
    "aston martin": "Aston Martin",
    "audi": "Audi",
    "bentley": "Bentley",
    "bmw": "BMW",
    "buick": "Buick",
    "cadillac": "Cadillac",
    "chevrolet": "Chevrolet",
    "chevy": "Chevrolet",
    "chrysler": "Chrysler",
    "dodge": "Dodge",
    "ferrari": "Ferrari",
    "fiat": "Fiat",
    "ford": "Ford",
    "genesis": "Genesis",
    "gmc": "GMC",
    "honda": "Honda",
    "hummer": "Hummer",
    "hyundai": "Hyundai",
    "infiniti": "Infiniti",
    "jaguar": "Jaguar",
    "jeep": "Jeep",
    "kia": "Kia",
    "lamborghini": "Lamborghini",
    "land rover": "Land Rover",
    "land-rover": "Land Rover",
    "lexus": "Lexus",
    "lincoln": "Lincoln",
    "lotus": "Lotus",
    "lucid": "Lucid",
    "maserati": "Maserati",
    "mazda": "Mazda",
    "mclaren": "McLaren",
    "mercedes": "Mercedes-Benz",
    "mercedes benz": "Mercedes-Benz",
    "mercedes-benz": "Mercedes-Benz",
    "mini": "MINI",
    "mitsubishi": "Mitsubishi",
    "nissan": "Nissan",
    "polestar": "Polestar",
    "pontiac": "Pontiac",
    "porsche": "Porsche",
    "ram": "Ram",
    "rivian": "Rivian",
    "rolls royce": "Rolls-Royce",
    "rolls-royce": "Rolls-Royce",
    "saab": "Saab",
    "saturn": "Saturn",
    "scion": "Scion",
    "smart": "Smart",
    "subaru": "Subaru",
    "suzuki": "Suzuki",
    "tesla": "Tesla",
    "toyota": "Toyota",
    "volkswagen": "Volkswagen",
    "vw": "Volkswagen",
    "volvo": "Volvo",
}


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def parse_iso(value: Optional[str]) -> Optional[datetime]:
    if not value:
        return None
    text = str(value).strip()
    if not text:
        return None
    try:
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        dt = datetime.fromisoformat(text)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except Exception:
        return None


def clean_text(value: Any) -> Optional[str]:
    if value is None:
        return None
    text = html.unescape(str(value))
    text = text.replace("\xa0", " ")
    text = re.sub(r"\s+", " ", text).strip()
    return text or None


def strip_bracket_tags(value: Any) -> Optional[str]:
    text = clean_text(value)
    if not text:
        return None
    text = re.sub(r"\s*\[[^\]]*\]\s*$", "", text).strip()
    return text or None


_NUM_RE = re.compile(r"-?\d[\d,]*(?:\.\d+)?")


def parse_int(value: Any) -> Optional[int]:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int,)):
        return int(value)
    if isinstance(value, float):
        return int(round(value))
    text = str(value).strip()
    if not text:
        return None
    m = _NUM_RE.search(text.replace(" ", ""))
    if not m:
        return None
    try:
        return int(round(float(m.group(0).replace(",", ""))))
    except Exception:
        return None


def parse_float(value: Any) -> Optional[float]:
    if value is None or isinstance(value, bool):
        return None
    try:
        return float(value)
    except Exception:
        m = _NUM_RE.search(str(value))
        if not m:
            return None
        try:
            return float(m.group(0).replace(",", ""))
        except Exception:
            return None


def normalize_vin(value: Any) -> Optional[str]:
    if not value:
        return None
    text = re.sub(r"[^A-Za-z0-9]", "", str(value)).upper()
    if len(text) != 17:
        return None
    if re.search(r"[IOQ]", text):
        return None
    # A VIN must contain at least one digit and one letter in practice.
    if not re.search(r"\d", text) or not re.search(r"[A-Z]", text):
        return None
    return text


def canonical_make(value: Any) -> Optional[str]:
    text = clean_text(value)
    if not text:
        return None
    key = text.lower().strip()
    if key in MAKE_ALIASES:
        return MAKE_ALIASES[key]
    # Try removing punctuation/hyphens and trailing "benz".
    key2 = re.sub(r"[-_]+", " ", key)
    key2 = re.sub(r"\s+", " ", key2).strip()
    if key2 in MAKE_ALIASES:
        return MAKE_ALIASES[key2]
    return text


def normalize_condition(value: Any) -> Optional[str]:
    text = (clean_text(value) or "").lower()
    if not text:
        return None
    if "certified" in text or re.search(r"\bcpo\b", text):
        return "cpo"
    if "new" in text:
        return "new"
    if "used" in text or "pre-owned" in text or "preowned" in text:
        return "used"
    return None


# New inventory should have delivery/test miles only.  More than this is a
# demo, loaner, or used car even if a seller labels it "new".
NEW_MAX_MILES = 500

# Lohith's current filters: model years 2024-2027 only, and gas / hybrid /
# plug-in hybrid only.  Electric and diesel cars are dropped everywhere.
ALLOWED_MODEL_YEARS = (2024, 2025, 2026, 2027)
ALLOWED_FUEL_TYPES = ("Gasoline", "Hybrid", "Plug-in Hybrid")
_ELECTRIC_ONLY_MAKES = {"tesla", "rivian", "lucid", "polestar"}
_ELECTRIC_MODEL_PATTERNS = (
    r"\bbolt(?:\s+euv)?\b", r"\bequinox\s+ev\b", r"\bblazer\s+ev\b",
    r"\bsilverado\s+ev\b", r"\bmach[\s-]?e\b", r"\blightning\b",
    r"\bprologue\b", r"\bbz4x\b", r"\bsolterra\b", r"\btrailseeker\b",
    r"\buncharted\b", r"\bioniq\b", r"\bev\d\b", r"\bniro\s+ev\b",
    r"\bkona\s+electric\b", r"\bleaf\b", r"\bariya\b", r"\bid[\s.]?[4-7]\b",
    r"\bmodel\s+[3sxy]\b", r"\bcybertruck\b", r"\bhummer\s+ev\b",
    r"\blyriq\b", r"\boptiq\b", r"\bescalade\s+iq\b", r"\btaycan\b",
    r"\be[\s-]?tron\b", r"\bi[4-7]\b", r"\bix[1-3]?\b", r"\beq[bs]\b",
    r"\belectrified\b",
)
_ELECTRIC_MODEL_RE = re.compile("|".join(_ELECTRIC_MODEL_PATTERNS), re.I)


def is_allowed_model_year(listing: Dict[str, Any]) -> bool:
    if not isinstance(listing, dict):
        return False
    year = parse_int(listing.get("year"))
    return year in ALLOWED_MODEL_YEARS


def _looks_like_electric_model(listing: Dict[str, Any]) -> bool:
    make = (clean_text(listing.get("make")) or "").lower()
    if make in _ELECTRIC_ONLY_MAKES:
        return True
    model = (clean_text(listing.get("model")) or "").lower()
    trim = (clean_text(listing.get("trim")) or "").lower()
    fuel = (clean_text(listing.get("fuel_type")) or "").lower()
    text = " ".join(part for part in (model, trim, fuel) if part)
    return bool(_ELECTRIC_MODEL_RE.search(text))


def is_allowed_fuel(listing: Dict[str, Any]) -> bool:
    """Keep gas, hybrid and plug-in hybrid; drop electric, diesel and other fuels.

    AutosXchange leaves fuel blank on some cars; a blank fuel is kept only when
    the model is not a known electric model.  Stated electric cars are always
    dropped.
    """
    if not isinstance(listing, dict):
        return False
    fuel = normalize_fuel(listing.get("fuel_type"))
    if fuel in ALLOWED_FUEL_TYPES:
        return True
    if fuel is None:
        return not _looks_like_electric_model(listing)
    return False

_FRANCHISE_BRAND_WORDS = (
    "acura", "alfa romeo", "aston martin", "audi", "bentley", "bmw",
    "buick", "cadillac", "chevrolet", "chevy", "chrysler", "dodge", "fiat",
    "ford", "genesis", "gmc", "honda", "hummer", "hyundai", "infiniti",
    "jaguar", "jeep", "kia", "lamborghini", "land rover", "range rover",
    "lexus", "lincoln", "lotus", "lucid", "maserati", "mazda", "mclaren",
    "mercedes", "mercedes-benz", "mini", "mitsubishi", "nissan", "polestar",
    "pontiac", "porsche", "ram", "rivian", "rolls-royce", "rolls royce",
    "saturn", "scion", "smart", "subaru", "suzuki", "tesla", "toyota",
    "volkswagen", "volvo",
)
_FRANCHISE_RE = re.compile(
    r"\b(?:" + "|".join(re.escape(w) for w in sorted(_FRANCHISE_BRAND_WORDS, key=len, reverse=True)) + r")\b",
    re.I,
)
_PLACEHOLDER_DEALERS = {
    "",
    "private seller",
    "craigslist seller",
    "craigslist dealer",
    "seller",
    "unknown",
    "dealer",
    "n/a",
    "na",
    "none",
}


def is_franchise_dealer(dealer_name: Any, make: Any = None) -> bool:
    """True when a dealer name identifies a new-car franchise or the car's make."""
    dealer = clean_text(dealer_name) or ""
    if not dealer:
        return False
    low = dealer.lower().strip(" .,-")
    if not low or low in _PLACEHOLDER_DEALERS:
        return False
    make_text = clean_text(make) or ""
    if make_text and make_text.lower() in low:
        return True
    return bool(_FRANCHISE_RE.search(dealer))


def is_showroom_listing(listing: Dict[str, Any]) -> bool:
    """True only for named dealership/showroom listings (never private sellers)."""
    if not isinstance(listing, dict):
        return False
    source = (clean_text(listing.get("source")) or "").lower()
    if source == "craigslist":
        return False
    seller_type = (clean_text(listing.get("seller_type")) or "").lower()
    if seller_type != "dealer":
        return False
    dealer = clean_text(listing.get("dealer_name")) or ""
    return dealer.lower().strip(" .,-") not in _PLACEHOLDER_DEALERS


def is_new_vehicle(listing: Dict[str, Any]) -> bool:
    """Keep only new cars.  Used, CPO, and uncertain listings are dropped.

    A stated condition of "new" is accepted when the car is a recent model
    with delivery miles only.  When the condition is missing, keep the car
    only when it is clearly new inventory: a 2026/2027 model at a franchise
    dealer with 500 miles or fewer.
    """
    if not isinstance(listing, dict):
        return False
    condition = normalize_condition(listing.get("condition"))
    if condition in ("used", "cpo"):
        return False
    year = parse_int(listing.get("year"))
    mileage = parse_int(listing.get("mileage"))
    seller_type = (clean_text(listing.get("seller_type")) or "").lower()
    dealer = clean_text(listing.get("dealer_name")) or ""
    make = clean_text(listing.get("make"))
    if seller_type == "private":
        return False
    if condition == "new":
        if mileage is not None and mileage > NEW_MAX_MILES:
            return False
        if year is not None and year not in ALLOWED_MODEL_YEARS:
            return False
        return True
    # Condition is not stated: keep only clearly-new dealer inventory.
    if year not in ALLOWED_MODEL_YEARS or year < 2026:
        return False
    if mileage is not None and mileage > NEW_MAX_MILES:
        return False
    return is_franchise_dealer(dealer, make)


def is_new_showroom_vehicle(listing: Dict[str, Any]) -> bool:
    """Final gate used by collectors, refresh, storage, and the API.

    Keeps new showroom cars, model years 2024-2027, and gas/hybrid/plug-in
    hybrid fuel only.
    """
    return (
        is_new_vehicle(listing)
        and is_showroom_listing(listing)
        and is_allowed_model_year(listing)
        and is_allowed_fuel(listing)
    )


def normalize_body(value: Any) -> Optional[str]:
    text = (clean_text(value) or "").lower()
    if not text:
        return None
    if "minivan" in text or "mini van" in text:
        return "Minivan"
    if "suv" in text or "sport utility" in text or "crossover" in text:
        return "SUV"
    if "truck" in text or "pickup" in text or re.search(r"\bcab\b", text):
        return "Truck"
    if "wagon" in text:
        return "Wagon"
    if "hatchback" in text or "hatch" in text:
        return "Hatchback"
    if "convertible" in text or "cabriolet" in text or "roadster" in text or "spyder" in text:
        return "Convertible"
    if "coupe" in text:
        return "Coupe"
    if "sedan" in text or "saloon" in text:
        return "Sedan"
    if "van" in text:
        return "Van"
    if text == "car" or text == "cars":
        return "Car"
    return clean_text(value).title() if text.islower() else clean_text(value)


def normalize_fuel(value: Any) -> Optional[str]:
    text = (clean_text(value) or "").lower()
    if not text:
        return None
    if "plug-in" in text or "plug in" in text or "phev" in text:
        return "Plug-in Hybrid"
    if "hybrid" in text:
        return "Hybrid"
    if "electric" in text or re.search(r"\bev\b", text) or "battery" in text:
        return "Electric"
    if "diesel" in text:
        return "Diesel"
    if "flex" in text or "e85" in text:
        return "Flex Fuel"
    if "hydrogen" in text or "fuel cell" in text:
        return "Hydrogen"
    if "gas" in text or "petrol" in text or "unleaded" in text:
        return "Gasoline"
    if "natural gas" in text or "cng" in text:
        return "Natural Gas"
    return clean_text(value)


def normalize_transmission(value: Any) -> Optional[str]:
    text = (clean_text(value) or "").lower()
    if not text:
        return None
    if "single-speed" in text or "single speed" in text or "fixed gear" in text or "direct drive" in text:
        return "Single-Speed"
    if "cvt" in text or "continuously variable" in text or "ecvt" in text:
        return "CVT"
    if "manual" in text:
        return "Manual"
    if "automatic" in text or re.search(r"\bauto\b", text) or "dual-clutch" in text or "dct" in text or "tiptronic" in text or "shiftable" in text:
        return "Automatic"
    return clean_text(value)


def normalize_drivetrain(value: Any) -> Optional[str]:
    text = (clean_text(value) or "").lower()
    if not text:
        return None
    if "awd" in text or "all-wheel" in text or "all wheel" in text:
        return "AWD"
    if "4wd" in text or "4x4" in text or "four-wheel" in text or "four wheel" in text:
        return "4WD"
    if "rwd" in text or "rear-wheel" in text or "rear wheel" in text:
        return "RWD"
    if "fwd" in text or "front-wheel" in text or "front wheel" in text:
        return "FWD"
    if "2wd" in text or "two-wheel" in text or "two wheel" in text:
        return "2WD"
    return clean_text(value).upper() if len(text) <= 5 else clean_text(value)


def format_phone(value: Any) -> Optional[str]:
    if not value:
        return None
    digits = re.sub(r"\D", "", str(value))
    if len(digits) == 11 and digits.startswith("1"):
        digits = digits[1:]
    if len(digits) != 10:
        return clean_text(value)
    return f"({digits[0:3]}) {digits[3:6]}-{digits[6:10]}"


def haversine_miles(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    r = 3958.7613
    p1 = math.radians(lat1)
    p2 = math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(min(1.0, math.sqrt(a)))


def distance_from_home(lat: Optional[float], lon: Optional[float]) -> Optional[float]:
    if lat is None or lon is None:
        return None
    try:
        return round(haversine_miles(HOME_LAT, HOME_LON, float(lat), float(lon)), 1)
    except Exception:
        return None


class ZipGeocoder:
    """Caches ZIP -> (lat, lon) lookups in data/zip_coords.json.

    Uses the public Zippopotam.us API for new ZIPs.  The cache is bundled with
    the app, so normal refreshes make no geocoding calls.
    """

    _lock = threading.Lock()
    _cache: Optional[Dict[str, List[float]]] = None

    @classmethod
    def _load(cls) -> Dict[str, List[float]]:
        if cls._cache is not None:
            return cls._cache
        cache: Dict[str, List[float]] = {}
        try:
            if ZIP_CACHE_PATH.exists():
                raw = json.loads(ZIP_CACHE_PATH.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    for k, v in raw.items():
                        if isinstance(v, (list, tuple)) and len(v) == 2:
                            cache[str(k)] = [float(v[0]), float(v[1])]
        except Exception:
            cache = {}
        cls._cache = cache
        return cache

    @classmethod
    def _save(cls) -> None:
        try:
            DATA_DIR.mkdir(parents=True, exist_ok=True)
            tmp = ZIP_CACHE_PATH.with_suffix(".tmp")
            tmp.write_text(json.dumps(cls._cache or {}, indent=0, sort_keys=True), encoding="utf-8")
            tmp.replace(ZIP_CACHE_PATH)
        except Exception:
            pass

    @classmethod
    def get(cls, zip_code: Any, allow_network: bool = True) -> Optional[Tuple[float, float]]:
        text = re.sub(r"\D", "", str(zip_code or ""))
        if len(text) < 5:
            return None
        text = text[:5]
        with cls._lock:
            cache = cls._load()
            if text in cache:
                return (cache[text][0], cache[text][1])
        if not allow_network:
            return None
        try:
            url = f"https://api.zippopotam.us/us/{text}"
            req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "application/json"})
            ctx = ssl.create_default_context()
            with urllib.request.urlopen(req, timeout=12, context=ctx) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            place = (data.get("places") or [])[0]
            lat, lon = float(place["latitude"]), float(place["longitude"])
        except Exception:
            return None
        with cls._lock:
            cache = cls._load()
            cache[text] = [lat, lon]
            cls._save()
        return (lat, lon)

    @classmethod
    def set_many(cls, values: Dict[str, Tuple[float, float]]) -> None:
        with cls._lock:
            cache = cls._load()
            for k, v in values.items():
                z = re.sub(r"\D", "", str(k))[:5]
                if len(z) == 5:
                    cache[z] = [float(v[0]), float(v[1])]
            cls._save()


def http_request(
    url: str,
    method: str = "GET",
    headers: Optional[Dict[str, str]] = None,
    json_body: Any = None,
    timeout: int = 30,
    retries: int = 2,
    backoff: float = 1.5,
    retry_forbidden: bool = False,
) -> Tuple[int, bytes, Dict[str, str]]:
    """Small urllib wrapper returning (status, bytes, lower-case headers).

    Raises urllib.error.HTTPError after retries only for non-2xx responses.
    """
    req_headers = {"User-Agent": USER_AGENT, "Accept-Language": "en-US,en;q=0.9"}
    if headers:
        req_headers.update(headers)
    data = None
    if json_body is not None:
        data = json.dumps(json_body).encode("utf-8")
        req_headers.setdefault("Content-Type", "application/json")
    last_error: Optional[Exception] = None
    slept = 0.0
    for attempt in range(retries + 1):
        req = urllib.request.Request(url, data=data, headers=req_headers, method=method)
        try:
            ctx = ssl.create_default_context()
            with urllib.request.urlopen(req, timeout=timeout, context=ctx) as resp:
                body = resp.read()
                hdrs = {k.lower(): v for k, v in resp.headers.items()}
                return resp.status, body, hdrs
        except urllib.error.HTTPError as exc:
            body = b""
            try:
                body = exc.read()
            except Exception:
                pass
            hdrs = {k.lower(): v for k, v in (exc.headers or {}).items()}
            retryable = exc.code in (429, 500, 502, 503, 504) or (retry_forbidden and exc.code == 403)
            if retryable and attempt < retries:
                # A short, polite pause.  If the site keeps refusing, we stop
                # and report the block; we never try to bypass it.
                wait = min(15.0, backoff * (2 ** attempt) + 0.35 * attempt)
                slept += wait
                time.sleep(wait)
                last_error = exc
                continue
            return exc.code, body, hdrs
        except Exception as exc:  # network timeout, DNS, SSL
            last_error = exc
            if attempt < retries:
                slept += backoff * (2 ** attempt)
                time.sleep(min(10.0, backoff * (2 ** attempt)))
                continue
            break
    if last_error:
        raise last_error
    return 0, b"", {}


def normalize_listing(raw: Dict[str, Any], now: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """Clean a raw listing from a source and compute its distance from 94588.

    Returns None when a listing has no usable price or no stable identity.
    The caller decides whether the car is inside the 100-mile radius.
    """
    if not isinstance(raw, dict):
        return None
    out: Dict[str, Any] = {}
    source = clean_text(raw.get("source")) or "unknown"
    source_name = clean_text(raw.get("source_name")) or source
    source_id = clean_text(raw.get("source_id")) or clean_text(raw.get("vin")) or clean_text(raw.get("url"))
    url = clean_text(raw.get("url"))
    if not source_id or not url:
        return None

    price = parse_int(raw.get("price"))
    price_note = clean_text(raw.get("price_note"))
    if price is None or price <= 0:
        return None
    if price < MIN_PRICE or price > MAX_PRICE:
        return None

    previous_price = parse_int(raw.get("previous_price"))
    if previous_price is not None and (previous_price < MIN_PRICE or previous_price > MAX_PRICE or previous_price == price):
        previous_price = None

    vin = normalize_vin(raw.get("vin"))
    year = parse_int(raw.get("year"))
    if year is not None and not (1900 <= year <= 2030):
        year = None
    mileage = parse_int(raw.get("mileage"))
    if mileage is not None and mileage < 0:
        mileage = None

    lat = parse_float(raw.get("latitude"))
    lon = parse_float(raw.get("longitude"))
    zip_code = re.sub(r"\D", "", str(raw.get("zip") or ""))[:5] or None
    if zip_code and len(zip_code) != 5:
        zip_code = None
    if lat is None or lon is None:
        coords = ZipGeocoder.get(zip_code) if zip_code else None
        if coords:
            lat, lon = coords

    distance = parse_float(raw.get("distance_miles"))
    computed = distance_from_home(lat, lon)
    # Prefer our own straight-line ZIP/coordinate calculation when available.
    if computed is not None:
        distance = computed

    state = clean_text(raw.get("state"))
    if state:
        state = state.upper()[:2]

    seller_type = clean_text(raw.get("seller_type"))
    seller_type = seller_type.lower() if seller_type else None
    if seller_type not in ("dealer", "private"):
        seller_type = "dealer" if clean_text(raw.get("dealer_name")) else None
    dealer_name = clean_text(raw.get("dealer_name"))
    if not dealer_name and seller_type == "private":
        dealer_name = "Private seller"

    features: List[str] = []
    raw_features = raw.get("features")
    if isinstance(raw_features, str):
        raw_features = [raw_features]
    if isinstance(raw_features, list):
        for entry in raw_features:
            text = clean_text(entry.get("name") if isinstance(entry, dict) else entry)
            if text and text not in features:
                features.append(text[:160])
            if len(features) >= 80:
                break

    photos: List[str] = []
    raw_photos = raw.get("photos")
    if isinstance(raw_photos, str):
        raw_photos = [raw_photos]
    if isinstance(raw_photos, list):
        for entry in raw_photos:
            text = clean_text(entry.get("url") if isinstance(entry, dict) else entry)
            if text and text.startswith(("http://", "https://")) and text not in photos:
                photos.append(text)
            if len(photos) >= 12:
                break
    primary_photo = clean_text(raw.get("photo_url"))
    if primary_photo and primary_photo.startswith(("http://", "https://")):
        if primary_photo in photos:
            photos.remove(primary_photo)
        photos.insert(0, primary_photo)
        photos = photos[:12]
    elif photos:
        primary_photo = photos[0]
    else:
        primary_photo = None

    dealer_url = clean_text(raw.get("dealer_url"))
    if dealer_url and not dealer_url.startswith(("http://", "https://")):
        dealer_url = None
    if not dealer_url and url and url.startswith(("http://", "https://")):
        # The source listing link is the showroom/maker inventory page.
        dealer_url = url

    out.update(
        {
            "source": source,
            "source_name": source_name,
            "source_id": source_id,
            "listing_id": f"{source}:{source_id}",
            "url": url,
            "vin": vin,
            "year": year,
            "make": canonical_make(raw.get("make")),
            "model": clean_text(raw.get("model")),
            "trim": strip_bracket_tags(raw.get("trim")),
            "price": price,
            "previous_price": previous_price,
            "price_note": price_note,
            "mileage": mileage,
            "condition": normalize_condition(raw.get("condition")),
            "body_type": normalize_body(raw.get("body_type") or raw.get("body")),
            "fuel_type": normalize_fuel(raw.get("fuel_type")),
            "transmission": normalize_transmission(raw.get("transmission")),
            "drivetrain": normalize_drivetrain(raw.get("drivetrain")),
            "exterior_color": strip_bracket_tags(raw.get("exterior_color")),
            "interior_color": strip_bracket_tags(raw.get("interior_color")),
            "dealer_name": dealer_name,
            "seller_type": seller_type,
            "address": clean_text(raw.get("address")),
            "city": clean_text(raw.get("city")),
            "state": state,
            "zip": zip_code,
            "dealer_phone": format_phone(raw.get("dealer_phone")),
            "latitude": lat,
            "longitude": lon,
            "distance_miles": round(distance, 1) if distance is not None else None,
            "photo_url": primary_photo,
            "photos": photos,
            "engine": clean_text(raw.get("engine")),
            "horsepower": parse_int(raw.get("horsepower")),
            "features": features,
            "dealer_url": dealer_url,
            "date_listed": clean_text(raw.get("date_listed")),
            "last_seen": clean_text(raw.get("last_seen")) or now or utc_now_iso(),
            "title_status": clean_text(raw.get("title_status")),
            "market_value": parse_int(raw.get("market_value")),
            "deal_label": clean_text(raw.get("deal_label")),
            "description": clean_text(raw.get("description")),
        }
    )
    # When a source omits drivetrain, fill it from the model's factory specs.
    try:
        from .specs import fill_drivetrain_for_car
        fill_drivetrain_for_car(out)
    except Exception:
        pass
    return out


def within_radius(listing: Dict[str, Any], radius: float = RADIUS_MILES) -> bool:
    d = listing.get("distance_miles")
    return d is not None and float(d) <= radius + 0.05
