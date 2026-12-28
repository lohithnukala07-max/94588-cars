"""Craigslist SF Bay public search-page collector.

Reads the public HTML search page for cars & trucks within 100 miles of ZIP
94588 and enriches each result from its public posting page.  No login, API
key, CAPTCHA bypass, or undocumented SAPI endpoint is used.

The search page's static HTML contains a JSON-LD ItemList plus a hidden
<ul> of result links.  The two lists are in different order, so links are
paired to JSON-LD items by exact title.  Posting detail pages provide VIN
(when the seller wrote one), odometer, paint, fuel, transmission, drivetrain,
title status, body type, posting time, and sometimes dealer address/phone.
"""
from __future__ import annotations

import html as html_lib
import json
import logging
import re
import time
import urllib.parse
from collections import defaultdict, deque
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any, Callable, Deque, Dict, Iterable, List, Optional, Tuple

from .common import (
    MAKE_ALIASES,
    ZipGeocoder,
    canonical_make,
    clean_text,
    format_phone,
    http_request,
    normalize_body,
    normalize_listing,
    normalize_vin,
    parse_int,
    parse_iso,
    utc_now_iso,
    within_radius,
)

SOURCE_ID = "craigslist"
SOURCE_NAME = "Craigslist"
BASE_URL = "https://www.craigslist.org"
SEARCH_URL = "https://sfbay.craigslist.org/search/cta?postal=94588&search_distance=100"
DETAIL_WORKERS = 3
DETAIL_RETRIES = 2
DESCRIPTION_LIMIT = 4000

USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
HTML_HEADERS = {
    "User-Agent": USER_AGENT,
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
}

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


# ---------------------------------------------------------------------------
# Vehicle title parsing (year + make + model + trim)
# ---------------------------------------------------------------------------

# Extra classic/rare makes not in the shared alias table.  Kept local because
# this collector owns only its own source module.
_LOCAL_MAKES = {
    "mercury": "Mercury",
    "oldsmobile": "Oldsmobile",
    "plymouth": "Plymouth",
    "isuzu": "Isuzu",
    "eagle": "Eagle",
    "geo": "Geo",
    "daewoo": "Daewoo",
    "delorean": "DeLorean",
    "amc": "AMC",
    "studebaker": "Studebaker",
    "austin healy": "Austin Healey",
    "peugeot": "Peugeot",
    "lancia": "Lancia",
    "mg": "MG",
}


def _build_make_regex() -> re.Pattern:
    all_aliases = dict(MAKE_ALIASES)
    all_aliases.update(_LOCAL_MAKES)
    aliases = sorted(set(all_aliases.keys()), key=len, reverse=True)
    alternatives = []
    for alias in aliases:
        tokens = [re.escape(t) for t in re.split(r"[\s-]+", alias) if t]
        alternatives.append(r"[\s\-]+".join(tokens))
    return re.compile(r"(?<![A-Za-z0-9])(" + "|".join(alternatives) + r")(?![A-Za-z0-9])", re.I)


_MAKE_RE = _build_make_regex()

# Model names with more than one word.  Ordered longest first.
_MULTIWORD_MODELS: List[Tuple[str, re.Pattern]] = [
    ("Range Rover Evoque", re.compile(r"^range[\s\-]+rover[\s\-]+evoque\b", re.I)),
    ("Range Rover Sport", re.compile(r"^range[\s\-]+rover[\s\-]+sport\b", re.I)),
    ("Range Rover Velar", re.compile(r"^range[\s\-]+rover[\s\-]+velar\b", re.I)),
    ("Range Rover", re.compile(r"^range[\s\-]+rover\b", re.I)),
    ("Grand Cherokee L", re.compile(r"^grand[\s\-]+cherokee[\s\-]+l\b", re.I)),
    ("Grand Cherokee", re.compile(r"^grand[\s\-]+cherokee\b", re.I)),
    ("Grand Wagoneer", re.compile(r"^grand[\s\-]+wagoneer\b", re.I)),
    ("Grand Highlander", re.compile(r"^grand[\s\-]+highlander\b", re.I)),
    ("Land Cruiser", re.compile(r"^land[\s\-]+cruiser\b", re.I)),
    ("Model 3", re.compile(r"^model[\s\-]+3\b", re.I)),
    ("Model Y", re.compile(r"^model[\s\-]+y\b", re.I)),
    ("Model S", re.compile(r"^model[\s\-]+s\b", re.I)),
    ("Model X", re.compile(r"^model[\s\-]+x\b", re.I)),
    ("Transit Connect", re.compile(r"^transit[\s\-]+connect\b", re.I)),
    ("Discovery Sport", re.compile(r"^discovery[\s\-]+sport\b", re.I)),
    ("Mustang Mach-E", re.compile(r"^mustang[\s\-]+mach[\s\-]?e\b", re.I)),
]

# If a title omits the make, infer it only from unmistakable model names.
_MAKE_HINTS: List[Tuple[re.Pattern, str, str]] = [
    (re.compile(r"\bgrand[\s\-]+cherokee\b", re.I), "Jeep", "Grand Cherokee"),
    (re.compile(r"\brange[\s\-]+rover\b", re.I), "Land Rover", "Range Rover"),
    (re.compile(r"\bmodel[\s\-]+[3ysx]\b", re.I), "Tesla", "Model"),
    (re.compile(r"\bcougar\b", re.I), "Mercury", "Cougar"),
    (re.compile(r"\bwrangler\b", re.I), "Jeep", "Wrangler"),
    (re.compile(r"\bsilverado\b", re.I), "Chevrolet", "Silverado"),
    (re.compile(r"\bcamaro\b", re.I), "Chevrolet", "Camaro"),
    (re.compile(r"\bcorvette\b", re.I), "Chevrolet", "Corvette"),
    (re.compile(r"\bmustang\b", re.I), "Ford", "Mustang"),
    (re.compile(r"\bchallenger\b", re.I), "Dodge", "Challenger"),
    (re.compile(r"\baltima\b", re.I), "Nissan", "Altima"),
    (re.compile(r"\baccord\b", re.I), "Honda", "Accord"),
    (re.compile(r"\bcivic\b", re.I), "Honda", "Civic"),
]

_STOP_MODEL_TOKENS = {
    "clean",
    "title",
    "used",
    "new",
    "sale",
    "wow",
    "huge",
    "low",
    "only",
    "must",
    "see",
    "financing",
    "call",
    "text",
    "electric",
    "hybrid",
    "automatic",
    "manual",
    "awd",
    "fwd",
    "rwd",
    "4wd",
    "4x4",
    "4dr",
    "sedan",
    "suv",
    "truck",
    "pickup",
    "coupe",
    "wagon",
    "hatchback",
    "convertible",
    "van",
    "minivan",
    "runs",
    "great",
    "good",
    "excellent",
    "smogged",
    "registered",
    "price",
    "one",
    "owner",
    "2nd",
    "3rd",
    "personal",
    "california",
    "buy",
    "here",
    "affordable",
    "nice",
    "super",
    "loaded",
    "fully",
    "rare",
    "gas",
    "saver",
    "miles",
    "mileage",
}

_TRIM_STOP_PHRASES = sorted(
    {
        "clean title",
        "clean car",
        "clean",
        "one owner",
        "1-owner",
        "1 owner",
        "2nd owner",
        "2 owner",
        "3rd owner",
        "second owner",
        "low miles",
        "low mileage",
        "low mi",
        "financing",
        "must see",
        "must sell",
        "gas saver",
        "excel",
        "excellent",
        "smogged",
        "registered",
        "fully loaded",
        "loaded",
        "new tires",
        "no accidents",
        "carfax",
        "backup camera",
        "rear camera",
        "rr camera",
        "navi",
        "navigation",
        "leather",
        "moon roof",
        "sunroof",
        "3rd row",
        "third row",
        "7-passenger",
        "7 passenger",
        "call now",
        "call or text",
        "4dr",
        "4 dr",
        "sport utility",
        "sedan",
        "suv",
        "truck",
        "pickup",
        "minivan",
        "mini van",
        "wagon",
        "hatchback",
        "convertible",
        "coupe",
        "all options",
        "personal vehicle",
        "california car",
        "price reduced",
        "warranty",
        "oac",
        "trade in",
        "we finance",
        "runs great",
        "great condition",
        "good condition",
        "excellent condition",
        "for sale",
        "runs and drives",
        "runs & drives",
        "runs good",
        "drives good",
        "deal of the day",
        "just pass smog",
        "pass smog",
        "passed smog",
        "needs nothing",
        "needs work",
        "project car",
        "mechanic special",
        "parts car",
        "as is",
        "best offer",
        "or best offer",
        "price reduced",
        "price drop",
        "low price",
        "great deal",
        "good deal",
        "only",
        "wow",
        "huge",
        "must",
        "see",
    },
    key=len,
    reverse=True,
)


def _smart_case_model(token: str) -> Optional[str]:
    token = clean_text(token) or ""
    token = token.strip(" -–—,.;:*/!~()[]")
    if not token:
        return None
    low = token.lower()
    fixes = {
        "f150": "F-150",
        "f-150": "F-150",
        "f250": "F-250",
        "f-250": "F-250",
        "f350": "F-350",
        "f-350": "F-350",
        "f450": "F-450",
        "f-450": "F-450",
        "crv": "CR-V",
        "cr-v": "CR-V",
        "hrv": "HR-V",
        "hr-v": "HR-V",
        "rav4": "RAV4",
        "4runner": "4Runner",
        "crf": "CRF",
        "gtr": "GT-R",
    }
    if low in fixes:
        return fixes[low]
    if token.isupper() or any(c.isupper() for c in token[1:]):
        return token
    if token.islower():
        # Keep common alphanumeric names readable: "e350" -> "E350".
        return token[:1].upper() + token[1:]
    return token


def _clean_trim(raw: Optional[str]) -> Optional[str]:
    text = clean_text(raw) or ""
    if not text:
        return None
    # Cut at obvious delimiters / formatting marks.
    text = re.split(r"\s*[~|*!(\[]|\s[-–—]\s", text)[0]
    text = re.split(r"[,;:]", text)[0]
    low = text.lower()
    cut = len(text)
    for phrase in _TRIM_STOP_PHRASES:
        m = re.search(r"(?:^|\s)" + re.escape(phrase) + r"(?=\b|\s|$)", low)
        if m:
            pos = m.start() + (1 if low[m.start():m.start() + 1].isspace() else 0)
            if pos < cut:
                cut = pos
    # Stop before a mileage token such as "60K Miles" or "19K".
    m_miles = re.search(r"(?:^|\s)\d{1,3}\s*[kK]\s*(?:mi|miles)\b", low[:cut])
    if m_miles:
        cut = min(cut, m_miles.start())
    text = text[:cut].strip(" -–—.,;:/*!~()[]")
    tokens = text.split()[:6]
    text = " ".join(tokens).strip(" -–—.,;:/*!~()[]")
    if not text:
        return None
    lower = text.lower()
    if lower in _STOP_MODEL_TOKENS or lower in {"base black", "black", "white", "silver", "gray", "grey", "blue", "red"}:
        return None
    # Reject prose that is clearly a seller comment, not a trim name.  A real
    # trim is a short code/name ("XLE", "4x4 TRD Off Road", "Crew Cab");
    # phrases like "runs and drives good" or "deal of the day" are not trims.
    prose_tokens = {
        "for", "sale", "runs", "run", "drives", "drive", "deal", "today",
        "smog", "pass", "passed", "just", "needs", "need", "selling", "sell",
        "obo", "firm", "cash", "cheap", "reliable", "wow", "huge", "price",
        "priced", "must", "going", "quick", "special", "offer", "available",
        "good", "great", "excellent", "nice", "clean", "issues", "issue",
        "mechanic", "project", "parts", "salvage", "rebuilt", "trades", "trade",
    }
    toks = [re.sub(r"[^a-z0-9]", "", t) for t in lower.split()]
    if any(t in prose_tokens for t in toks):
        return None
    # All-lowercase two/three-letter trim codes look better in caps.
    if lower in {"se", "le", "lx", "ex", "xle", "xse", "lt", "ls", "ltz", "rs", "ss", "sx", "dx", "lx", "sport", "touring", "limited", "premium", "base", "plat", "sr", "sr5", "trd", "xlt", "xl", "lariat", "laramie", "z71", "zr2"}:
        return text.upper() if len(text) <= 4 else text.title()
    return text


def _split_model_and_trim(make: Optional[str], after_text: str) -> Tuple[Optional[str], Optional[str]]:
    text = clean_text(after_text) or ""
    text = re.sub(r"^[\s,:\-–—|/]+", "", text)
    if not text:
        return None, None
    if text.lower() in _STOP_MODEL_TOKENS:
        return None, None

    for display, pattern in _MULTIWORD_MODELS:
        m = pattern.match(text)
        if m:
            rest = text[m.end():]
            return display, _clean_trim(rest)

    tokens = text.split()
    if not tokens:
        return None, None
    first_raw = tokens[0]
    first = _smart_case_model(first_raw)
    if not first or first.lower().strip(".,;:") in _STOP_MODEL_TOKENS:
        return None, _clean_trim(text)
    # Keyword-stuffed titles ("2010 Honda Toyota ...") often put another make
    # where the model belongs.  Never show a make name as the model.
    first_key = first.lower().strip(".,;:")
    all_make_keys = set(MAKE_ALIASES.keys()) | set(_LOCAL_MAKES.keys())
    if first_key in all_make_keys:
        return None, None

    # Mercedes-Benz and Lexus model names are commonly two tokens: "GLE 350",
    # "E 320", "600 SEL", "AMG GT", "RX 350", "LS 460".  "C300"/"CLA35"/"E-350"
    # stay one token.
    second_raw = tokens[1] if len(tokens) > 1 else ""
    second_clean = re.sub(r"^[^A-Za-z0-9]+|[^A-Za-z0-9]+$", "", second_raw)
    if make == "Mercedes-Benz":
        if first.upper() == "AMG" and second_clean and second_clean.lower() not in _STOP_MODEL_TOKENS:
            return f"AMG {second_clean}", _clean_trim(" ".join(tokens[2:]))
        if re.fullmatch(r"[A-Za-z]{1,3}\d{0,4}", first) and re.fullmatch(r"\d{2,4}[A-Za-z]?", second_clean or ""):
            return f"{first} {second_clean}", _clean_trim(" ".join(tokens[2:]))
        if re.fullmatch(r"\d{3}[A-Za-z]?", first) and second_clean and second_clean.lower() in {
            "sel",
            "se",
            "s",
            "sl",
            "sec",
            "sdl",
        }:
            return f"{first} {second_clean.upper()}", _clean_trim(" ".join(tokens[2:]))
    if make == "Lexus":
        if re.fullmatch(r"[A-Za-z]{2,3}", first) and re.fullmatch(r"\d{2,4}[A-Za-z]?", second_clean or ""):
            return f"{first} {second_clean}", _clean_trim(" ".join(tokens[2:]))

    return first, _clean_trim(" ".join(tokens[1:]))


def parse_vehicle_title(raw_text: Optional[str]) -> Dict[str, Any]:
    """Parse year/make/model/trim from a Craigslist title or 'important' attr.

    Conservative: returns None for anything that cannot be read from the text.
    """
    text = clean_text(raw_text) or ""
    result: Dict[str, Any] = {"year": None, "make": None, "model": None, "trim": None}
    if not text:
        return result

    # Strip a trailing price ("... - $6,500") and HTML-ish fragments.
    text = re.sub(r"\s*[-–—|]\s*\$\s*[\d,]+(?:\.\d+)?\s*$", "", text).strip()
    m_year = re.search(r"(?<!\d)(19[5-9]\d|20[0-1]\d|202[0-9])(?!\d)", text)
    if m_year:
        result["year"] = int(m_year.group(1))

    m_make = _MAKE_RE.search(text)
    if m_make:
        raw_make = clean_text(m_make.group(1)) or ""
        result["make"] = _LOCAL_MAKES.get(raw_make.lower()) or canonical_make(raw_make)
        after = text[m_make.end():]
        # Handle titles such as "Mitsubishi 2008 clean title ...".
        after = re.sub(r"^\s*(?:19[5-9]\d|20[0-2]\d)(?!\d)[\s,:\-–—]*", "", after)
        model, trim = _split_model_and_trim(result["make"], after)
        result["model"] = model
        result["trim"] = trim
        return result

    # No explicit make: try a small set of unmistakable model hints.
    for pattern, make, default_model in _MAKE_HINTS:
        m = pattern.search(text)
        if not m:
            continue
        result["make"] = make
        matched = clean_text(m.group(0)) or default_model
        if make == "Tesla" and m.group(0).lower().startswith("model"):
            digit = re.search(r"[3ysx]", m.group(0), re.I)
            result["model"] = "Model " + (digit.group(0).upper() if digit else "")
        elif make == "Land Rover":
            result["model"] = "Range Rover"
        else:
            result["model"] = _smart_case_model(matched) or default_model
        before = text[:m.start()]
        after = text[m.end():]
        # Remove the year from the prefix and keep any remaining prefix tokens
        # (for example "L322") as part of the trim.
        before = re.sub(r"(?<!\d)(?:19[5-9]\d|20[0-2]\d)(?!\d)", " ", before)
        before = re.sub(r"[^A-Za-z0-9\- ]+", " ", before)
        before = clean_text(before) or ""
        result["trim"] = _clean_trim((before + " " + after).strip())
        return result

    return result


# ---------------------------------------------------------------------------
# HTML parsing helpers
# ---------------------------------------------------------------------------

def _strip_tags(fragment: str) -> str:
    text = re.sub(r"<br\s*/?>", " ", fragment, flags=re.I)
    text = re.sub(r"<[^>]+>", " ", text)
    return clean_text(html_lib.unescape(text)) or ""


def _load_json_ld_blocks(html_text: str) -> List[Dict[str, Any]]:
    blocks: List[Dict[str, Any]] = []
    for m in re.finditer(
        r'<script[^>]*type=["\']application/ld\+json["\'][^>]*>(.*?)</script>',
        html_text,
        re.S | re.I,
    ):
        try:
            parsed = json.loads(m.group(1).strip())
        except Exception:
            continue
        if isinstance(parsed, dict):
            blocks.append(parsed)
        elif isinstance(parsed, list):
            blocks.extend(x for x in parsed if isinstance(x, dict))
    return blocks


def parse_search_page(html_text: str) -> List[Dict[str, Any]]:
    """Return search-page entries with JSON-LD data and a paired posting URL."""
    items: List[Dict[str, Any]] = []
    m_list = re.search(
        r'<script[^>]*id=["\']ld_searchpage_results["\'][^>]*>(.*?)</script>',
        html_text,
        re.S | re.I,
    )
    if m_list:
        try:
            doc = json.loads(m_list.group(1).strip())
            raw_items = doc.get("itemListElement") if isinstance(doc, dict) else None
            if isinstance(raw_items, list):
                items = [x for x in raw_items if isinstance(x, dict) and isinstance(x.get("item"), dict)]
        except Exception:
            items = []
    if not items:
        for block in _load_json_ld_blocks(html_text):
            if isinstance(block.get("itemListElement"), list) and block.get("@type") == "ItemList":
                items = [x for x in block["itemListElement"] if isinstance(x, dict) and isinstance(x.get("item"), dict)]
                if items:
                    break
    if not items:
        raise RuntimeError("Craigslist search page had no JSON-LD results")

    # Collect (title, url) pairs from the hidden static result list.
    anchors: List[Tuple[Optional[str], str]] = []
    for li in re.finditer(r'<li\b[^>]*class="[^"]*cl-static-search-result[^"]*"[^>]*>', html_text, re.I):
        tag = li.group(0)
        title_m = re.search(r'title="([^"]*)"', tag)
        list_title = clean_text(html_lib.unescape(html_lib.unescape(title_m.group(1)))) if title_m else None
        end = html_text.find("</li>", li.end())
        block = html_text[li.end(): end if end != -1 else li.end() + 1500]
        a_m = re.search(r'<a\b[^>]*href="([^"]+)"', block, re.I)
        if not a_m:
            continue
        url = html_lib.unescape(a_m.group(1)).strip()
        if url.startswith("/"):
            url = BASE_URL + url
        if url.startswith("http"):
            anchors.append((list_title, url))

    by_title: Dict[str, Deque[str]] = defaultdict(deque)
    for title, url in anchors:
        if title:
            by_title[title].append(url)

    paired: List[Dict[str, Any]] = []
    used_urls: set = set()
    for entry in items:
        item = entry["item"]
        name = clean_text(html_lib.unescape(str(item.get("name") or ""))) or ""
        url: Optional[str] = None
        q = by_title.get(name)
        if q:
            while q and (not q[0] or q[0] in used_urls):
                q.popleft()
            if q:
                url = q.popleft()
        if not url:
            # Fallback: pair by position if titles were reformatted.
            idx = len(paired)
            if idx < len(anchors) and anchors[idx][1] not in used_urls:
                url = anchors[idx][1]
        if not url or url in used_urls:
            continue
        used_urls.add(url)
        paired.append(
            {
                "ld": item,
                "name": name,
                "url": url,
                "list_item": entry,
            }
        )
    if not paired:
        raise RuntimeError("Craigslist search page results could not be paired with posting links")
    return paired


def _parse_ld_detail(html_text: str) -> Dict[str, Any]:
    m = re.search(
        r'<script[^>]*id=["\']ld_posting_data["\'][^>]*>(.*?)</script>',
        html_text,
        re.S | re.I,
    )
    if m:
        try:
            parsed = json.loads(m.group(1).strip())
            if isinstance(parsed, dict):
                return parsed
        except Exception:
            pass
    for block in _load_json_ld_blocks(html_text):
        if block.get("@type") == "Product" and isinstance(block.get("offers"), dict):
            return block
    return {}


def _norm_cl_datetime(value: Any) -> Optional[str]:
    text = clean_text(value)
    if not text:
        return None
    # Convert "-0800" / "+0530" offsets to "-08:00" for Python 3.9 fromisoformat.
    text = re.sub(r"([+-]\d{2})(\d{2})$", r"\1:\2", text)
    dt = parse_iso(text)
    if dt:
        return dt.strftime("%Y-%m-%dT%H:%M:%SZ")
    return text[:40]


_ADDRESS_RE = re.compile(
    r"(?<![\d-])"
    r"(\d{2,6}\s+[A-Za-z][A-Za-z .'\-]{1,38}?\b"
    r"(?:Ave|Avenue|St|Street|Blvd|Boulevard|Rd|Road|Way|Pkwy|Parkway|Dr|Drive|Ln|Lane|Ct|Court|Cir|Circle)\.?)"
    r"(?:\s*,?\s*(?:Ste|Suite|Unit|#)\.?\s*[A-Za-z0-9\-]+)?"
    r"\s*,?\s+([A-Za-z .'\-]{2,28})\s*,\s*CA\s*,?\s*(\d{5})",
    re.I,
)
_PHONE_RE = re.compile(
    r"(?<![\d-])(?:\+?1[\s.-]?)?\(?\d{3}\)?[\s.-]\d{3}[\s.-]\d{4}(?![\d-])"
)
_BIZ_WORD_RE = re.compile(
    r"\b(?:Auto|Autos|Automotive|Motors|Motorsports|Inc\.?|LLC|Corp\.?|Sales|Group|Center|Dealership|"
    r"Honda|Toyota|Ford|Chevrolet|Nissan|Lexus|BMW|Mercedes|Hyundai|Kia|Mazda|Subaru|Volkswagen|Audi|"
    r"Acura|Infiniti|Cadillac|Buick|GMC|Chrysler|Dodge|Jeep|Ram|Volvo|Porsche|Land Rover|Jaguar|"
    r"MINI|Mitsubishi|Fiat|Alfa)\b",
    re.I,
)


def _dealer_contact_from_body(
    body_text: str,
) -> Tuple[Optional[str], Optional[str], Optional[str], Optional[str], Optional[str]]:
    """Extract (dealer_name, address, phone, city, zip) from clearly written details."""
    addr_match = _ADDRESS_RE.search(body_text or "")
    address: Optional[str] = None
    dealer_name: Optional[str] = None
    addr_city: Optional[str] = None
    addr_zip: Optional[str] = None
    if addr_match:
        address = clean_text(addr_match.group(0).replace(", CA,", ", CA"))
        addr_city = clean_text(addr_match.group(2))
        addr_zip = clean_text(addr_match.group(3))
        pre = body_text[max(0, addr_match.start() - 110): addr_match.start()]
        # Keep only the text after the last sentence/line separator, so hours
        # or slogans ("Sundays 10am-5pm. Roseville Auto Sales") are dropped.
        pre = re.split(r"[.!?•|]\s+|:\s+|\n+", pre.strip())[-1].strip()
        # Grab up to 5 capitalized words immediately before the street number.
        m_biz = re.search(
            r"([A-Z][A-Za-z0-9&.'\-]*(?:\s+[A-Z0-9][A-Za-z0-9&.'\-]*){0,4})\s*$",
            pre,
        )
        if m_biz:
            candidate = clean_text(m_biz.group(1)) or ""
            if candidate and _BIZ_WORD_RE.search(candidate) and len(candidate) <= 60:
                dealer_name = candidate.strip(" .,-")
    phone: Optional[str] = None
    for m_phone in _PHONE_RE.finditer(body_text or ""):
        formatted = format_phone(m_phone.group(0))
        if formatted and re.search(r"\d{3}", formatted):
            phone = formatted
            break
    return dealer_name, address, phone, addr_city, addr_zip


def _find_vin(*texts: Optional[str]) -> Optional[str]:
    joined = " \n ".join(t for t in texts if t)
    if not joined:
        return None
    # Prefer an explicitly labeled VIN.
    for m in re.finditer(
        r"\b(?:VIN|vehicle\s+identification\s+number)\b\s*(?:is|no\.?|number|#)?\s*[:\-]?\s*([A-HJ-NPR-Z0-9]{17})\b",
        joined,
        re.I,
    ):
        vin = normalize_vin(m.group(1))
        if vin:
            return vin
    # Otherwise accept a standalone 17-character VIN-like token that has both
    # letters and digits (avoids phone numbers and long numeric stock codes).
    for m in re.finditer(r"(?<![A-Za-z0-9])([A-HJ-NPR-Z0-9]{17})(?![A-Za-z0-9])", joined.upper()):
        token = m.group(1)
        if re.search(r"\d", token) and re.search(r"[A-Z]", token) and not token.isdigit():
            vin = normalize_vin(token)
            if vin:
                return vin
    return None


def _infer_body(*texts: Optional[str]) -> Optional[str]:
    text = " ".join(t for t in texts if t).lower()
    if not text.strip():
        return None
    patterns = (
        (r"\bminivan\b|\bmini[- ]van\b", "Minivan"),
        (r"\bsuvs?\b|sport utility|crossover", "SUV"),
        (r"\btrucks?\b|\bpickups?\b", "Truck"),
        (r"\bwagon\b", "Wagon"),
        (r"\bhatchback\b", "Hatchback"),
        (r"\bconvertible\b|\bcabriolet\b|\broadster\b|\bspyder\b", "Convertible"),
        (r"\bcoupe\b", "Coupe"),
        (r"\bsedan\b|\bsaloon\b", "Sedan"),
        (r"\bvan\b", "Van"),
    )
    for pattern, label in patterns:
        if re.search(pattern, text):
            return label
    return None


def parse_detail_page(html_text: str) -> Dict[str, Any]:
    """Extract all usable listing details from a Craigslist posting page."""
    out: Dict[str, Any] = {}
    ld = _parse_ld_detail(html_text)
    out["ld"] = ld

    # Attribute blocks: condition, odometer, paint, fuel, transmission, etc.
    attrs: Dict[str, str] = {}
    for m in re.finditer(r'<div\b[^>]*class="attr ([^"]+)"[^>]*>(.*?)</div>', html_text, re.S | re.I):
        key = clean_text(m.group(1)) or ""
        if not key:
            continue
        text = _strip_tags(m.group(2))
        if ":" in text:
            label, _, value = text.partition(":")
            # Only strip a real label prefix, not part of the value.
            if len(label.strip()) <= 24:
                text = clean_text(value) or ""
        attrs[key] = text
    out["attrs"] = attrs

    # Posting body text (used for VIN, dealer address, CPO, description).
    body_text = ""
    m_body = re.search(r'<section\b[^>]*id="postingbody"[^>]*>(.*?)</section>', html_text, re.S | re.I)
    if m_body:
        body_text = _strip_tags(m_body.group(1))
        body_text = re.sub(r"^QR\s+Code\s+Link\s+to\s+This\s+Post\s*", "", body_text, flags=re.I).strip()
    out["body_text"] = body_text

    description = clean_text(ld.get("description") if isinstance(ld, dict) else None)
    if not description:
        description = body_text
    out["description"] = description[:DESCRIPTION_LIMIT] if description else None

    # Posting title/time/id.
    m_title = re.search(r"<title[^>]*>(.*?)</title>", html_text, re.S | re.I)
    page_title = clean_text(html_lib.unescape(m_title.group(1))) if m_title else None
    out["page_title"] = page_title

    m_time = re.search(
        r'<time\b[^>]*class="[^"]*date[^"]*"[^>]*datetime="([^"]+)"',
        html_text,
        re.I,
    ) or re.search(r'<time\b[^>]*datetime="([^"]+)"', html_text, re.I)
    out["date_listed"] = _norm_cl_datetime(m_time.group(1)) if m_time else None

    m_post = re.search(r"post\s+id\s*:\s*(\d+)", html_text, re.I)
    out["post_id"] = m_post.group(1) if m_post else None

    # Seller type from Craigslist breadcrumb, with page-title fallback.
    low_title = (page_title or "").lower()
    if "for sale by owner" in low_title:
        seller_type = "private"
    elif "purveyor=dealer" in html_text:
        seller_type = "dealer"
    elif "purveyor=owner" in html_text:
        seller_type = "private"
    elif "dealer" in low_title:
        seller_type = "dealer"
    else:
        seller_type = None
    out["seller_type"] = seller_type

    dealer_name = address = phone = addr_city = addr_zip = None
    if seller_type == "dealer":
        dealer_name, address, phone, addr_city, addr_zip = _dealer_contact_from_body(body_text)
        if not dealer_name:
            dealer_name = "Craigslist dealer"
    elif seller_type == "private":
        dealer_name = "Private seller"
    out["dealer_name"] = dealer_name
    out["address"] = address
    out["dealer_phone"] = phone
    out["addr_city"] = addr_city
    out["addr_zip"] = addr_zip

    # VIN, where the seller wrote one.
    out["vin"] = _find_vin(
        attrs.get("auto_vin"),
        attrs.get("vin"),
        attrs.get("important"),
        page_title,
        description,
    )

    # Listing condition: CPO when explicitly stated.  Craigslist's "condition"
    # attr is the seller's rating (new / like new / excellent / good / fair /
    # poor / salvage).  "new" maps to new; every other real rating describes a
    # used vehicle.  With no rating at all, leave condition empty.
    title_desc = " ".join(filter(None, [page_title, description]))
    cond_attr = (attrs.get("condition") or "").strip().lower()
    if re.search(r"\bcertified\s+pre[- ]?owned\b|\bcpo\b", title_desc, re.I):
        out["condition"] = "cpo"
    elif cond_attr == "new":
        out["condition"] = "new"
    elif cond_attr in {"like new", "excellent", "good", "fair", "poor", "salvage"}:
        out["condition"] = "used"
    else:
        out["condition"] = None

    return out


def _clean_color(value: Optional[str]) -> Optional[str]:
    text = clean_text(value)
    if not text:
        return None
    if text.islower():
        return text.title()
    return text


def _price_from_offer(ld: Dict[str, Any]) -> Optional[int]:
    offers = ld.get("offers") if isinstance(ld, dict) else None
    if isinstance(offers, dict):
        return parse_int(offers.get("price"))
    return None


def _location_from_ld(ld: Dict[str, Any]) -> Dict[str, Any]:
    out: Dict[str, Any] = {}
    offers = ld.get("offers") if isinstance(ld, dict) else None
    if not isinstance(offers, dict):
        return out
    place = offers.get("availableAtOrFrom")
    if not isinstance(place, dict):
        return out
    geo = place.get("geo") if isinstance(place.get("geo"), dict) else {}
    address = place.get("address") if isinstance(place.get("address"), dict) else {}
    try:
        out["latitude"] = float(geo.get("latitude")) if geo.get("latitude") not in (None, "") else None
        out["longitude"] = float(geo.get("longitude")) if geo.get("longitude") not in (None, "") else None
    except Exception:
        out["latitude"] = out["longitude"] = None
    out["city"] = clean_text(address.get("addressLocality"))
    out["state"] = clean_text(address.get("addressRegion")) or "CA"
    zip_code = re.sub(r"\D", "", str(address.get("postalCode") or ""))[:5]
    out["zip"] = zip_code if len(zip_code) == 5 else None
    out["address"] = clean_text(address.get("streetAddress"))
    return out


def _images_from_ld(ld: Dict[str, Any]) -> List[str]:
    img = ld.get("image") if isinstance(ld, dict) else None
    if isinstance(img, str):
        return [img]
    if isinstance(img, list):
        return [x for x in img if isinstance(x, str) and x.strip()]
    return []


def build_listing(
    search_entry: Dict[str, Any],
    detail: Optional[Dict[str, Any]],
    seen_at: str,
) -> Optional[Dict[str, Any]]:
    """Combine search-page JSON-LD with optional detail-page data."""
    search_ld = search_entry.get("ld") if isinstance(search_entry.get("ld"), dict) else {}
    url = clean_text(search_entry.get("url"))
    if not url:
        return None
    title_search = clean_text(search_entry.get("name")) or clean_text(search_ld.get("name")) or ""
    loc_search = _location_from_ld(search_ld)
    images_search = _images_from_ld(search_ld)
    price_search = _price_from_offer(search_ld)

    if detail:
        ld = detail.get("ld") if isinstance(detail.get("ld"), dict) else {}
        attrs = detail.get("attrs") if isinstance(detail.get("attrs"), dict) else {}
        title_detail = clean_text(ld.get("name"))
        title = title_detail or title_search
        price = _price_from_offer(ld) or price_search
        loc_detail = _location_from_ld(ld)
        images_detail = _images_from_ld(ld)
        description = detail.get("description")
        date_listed = detail.get("date_listed")
        post_id = detail.get("post_id")
        seller_type = detail.get("seller_type")
        dealer_name = detail.get("dealer_name")
        dealer_phone = detail.get("dealer_phone")
        body_address = detail.get("address")
        addr_city = detail.get("addr_city")
        addr_zip = detail.get("addr_zip")
        vin = detail.get("vin")
        condition = detail.get("condition")
    else:
        attrs = {}
        title = title_search
        price = price_search
        loc_detail = {}
        images_detail = []
        description = None
        date_listed = None
        post_id = None
        seller_type = None
        dealer_name = None
        dealer_phone = None
        body_address = None
        addr_city = None
        addr_zip = None
        vin = None
        condition = None

    # Parse structured vehicle fields: prefer clean "important" attr, fill
    # missing trim/model from the posting title.
    p_imp = parse_vehicle_title(attrs.get("important"))
    p_title = parse_vehicle_title(title)
    year = p_imp.get("year") or p_title.get("year")
    make = p_imp.get("make") or p_title.get("make")
    model = p_imp.get("model") or p_title.get("model")
    trim = p_imp.get("trim") or p_title.get("trim")

    # Location: the body address (if present) is more precise; keep geo from LD.
    loc = dict(loc_search)
    for key in ("latitude", "longitude", "city", "state", "zip", "address"):
        if loc_detail.get(key) not in (None, ""):
            loc[key] = loc_detail[key]
    # Street addresses are shown for identified dealers only.  For private or
    # unidentified sellers keep the public city/ZIP area and omit a street.
    address = body_address if seller_type == "dealer" else None
    if seller_type == "dealer" and not address:
        address = loc_detail.get("address") or None
    if body_address and addr_city and addr_zip:
        # The dealer's printed street address is more accurate than the
        # city-level map point on the post.  Resolve that ZIP when possible;
        # otherwise keep Craigslist's map point as the distance fallback.
        loc["city"] = addr_city
        loc["state"] = "CA"
        loc["zip"] = addr_zip
        coords = ZipGeocoder.get(addr_zip)
        if coords:
            loc["latitude"], loc["longitude"] = coords[0], coords[1]
    elif loc_detail.get("zip"):
        loc["zip"] = loc_detail.get("zip")
        if loc_detail.get("city"):
            loc["city"] = loc_detail.get("city")
        if loc_detail.get("state"):
            loc["state"] = loc_detail.get("state")

    # Body type: structured attr first, otherwise only explicit style words.
    if attrs.get("auto_bodytype"):
        body_type = _infer_body(str(attrs.get("auto_bodytype")).replace("-", " "))
        if not body_type:
            body_type = normalize_body(str(attrs.get("auto_bodytype")).replace("-", " "))
            if body_type and body_type.lower() == str(attrs.get("auto_bodytype")).lower():
                body_type = None
    else:
        body_type = _infer_body(title, attrs.get("important"))

    photos = images_detail or images_search
    photo_url = clean_text(photos[0]) if photos else None
    source_id = post_id or urllib.parse.urlsplit(url).path.rstrip("/").split("/")[-1] or url

    raw_dealer_name = dealer_name if seller_type in ("dealer", "private") else None
    raw: Dict[str, Any] = {
        "source": SOURCE_ID,
        "source_name": SOURCE_NAME,
        "source_id": source_id,
        "url": url,
        "vin": vin,
        "year": year,
        "make": make,
        "model": model,
        "trim": trim,
        "price": price,
        "previous_price": None,
        "price_note": None,
        "mileage": attrs.get("auto_miles"),
        "condition": condition,
        "body_type": body_type,
        "fuel_type": attrs.get("auto_fuel_type"),
        "transmission": attrs.get("auto_transmission"),
        "drivetrain": attrs.get("auto_drivetrain"),
        "exterior_color": _clean_color(attrs.get("auto_paint")),
        "interior_color": None,
        "dealer_name": raw_dealer_name,
        "seller_type": seller_type,
        "address": address,
        "city": loc.get("city"),
        "state": loc.get("state"),
        "zip": loc.get("zip"),
        "dealer_phone": dealer_phone,
        "latitude": loc.get("latitude"),
        "longitude": loc.get("longitude"),
        "photo_url": photo_url,
        "date_listed": date_listed,
        "last_seen": seen_at,
        "title_status": attrs.get("auto_title_status"),
        "market_value": None,
        "deal_label": None,
        "description": description,
    }

    listing = normalize_listing(raw, now=seen_at)
    if not listing:
        return None
    if not listing.get("dealer_name"):
        # Honest fallback when Craigslist does not identify the seller type.
        listing["dealer_name"] = "Craigslist seller"
    return listing


# ---------------------------------------------------------------------------
# Network collection
# ---------------------------------------------------------------------------

def _fetch_detail(url: str) -> Dict[str, Any]:
    try:
        status, raw, _headers = http_request(
            url,
            method="GET",
            headers=HTML_HEADERS,
            timeout=30,
            retries=DETAIL_RETRIES,
            backoff=2.0,
            retry_forbidden=True,
        )
    except Exception as exc:
        return {"ok": False, "error": str(exc)}
    if status != 200:
        return {"ok": False, "error": f"HTTP {status}"}
    text = raw.decode("utf-8", errors="replace")
    if "ld_posting_data" not in text and "postingbody" not in text:
        return {"ok": False, "error": "unexpected page"}
    try:
        parsed = parse_detail_page(text)
    except Exception as exc:
        return {"ok": False, "error": f"parse error: {exc}"}
    parsed["ok"] = True
    return parsed


def collect_craigslist(
    progress: Optional[Callable[[str], None]] = None,
    status: Optional[Dict[str, Any]] = None,
    max_details: Optional[int] = None,
) -> List[Dict[str, Any]]:
    """Collect real Craigslist SF Bay cars within 100 miles of 94588."""
    status = status if status is not None else {}
    _set_status(status, partial=False, requests=0)
    requests = 0

    _emit(progress, status, "Craigslist: loading public search results...")
    try:
        http_status, raw_body, _headers = http_request(
            SEARCH_URL,
            method="GET",
            headers=HTML_HEADERS,
            timeout=30,
            retries=3,
            backoff=2.0,
            retry_forbidden=True,
        )
        requests += 1
    except Exception as exc:
        _set_status(status, requests=requests, partial=True)
        raise RuntimeError(f"Craigslist search request failed: {exc}") from exc
    if http_status != 200:
        _set_status(status, requests=requests, partial=True)
        raise RuntimeError(f"Craigslist search returned HTTP {http_status}")
    search_html = raw_body.decode("utf-8", errors="replace")
    try:
        entries = parse_search_page(search_html)
    except Exception as exc:
        _set_status(status, requests=requests, partial=True)
        raise RuntimeError(f"Craigslist search parse failed: {exc}") from exc

    if max_details is not None:
        try:
            max_n = max(0, int(max_details))
        except Exception:
            max_n = len(entries)
        entries = entries[:max_n]

    _emit(
        progress,
        status,
        f"Craigslist: {len(entries)} search results; reading posting pages...",
    )

    details_by_url: Dict[str, Optional[Dict[str, Any]]] = {}
    detail_errors: List[str] = []
    if entries:
        with ThreadPoolExecutor(max_workers=DETAIL_WORKERS) as pool:
            future_map = {pool.submit(_fetch_detail, e["url"]): e["url"] for e in entries}
            done = 0
            for fut in as_completed(future_map):
                url = future_map[fut]
                requests += 1
                try:
                    res = fut.result()
                except Exception as exc:
                    res = {"ok": False, "error": str(exc)}
                if res.get("ok"):
                    details_by_url[url] = res
                else:
                    details_by_url[url] = None
                    detail_errors.append(f"{url.rsplit('/', 1)[-1]}: {res.get('error')}")
                done += 1
                if done == 1 or done % 50 == 0 or done == len(entries):
                    _emit(
                        progress,
                        status,
                        f"Craigslist: read {done}/{len(entries)} posting pages "
                        f"({len(detail_errors)} failed)",
                    )
                # Be polite to the public site between bursts.
                if done % 25 == 0:
                    time.sleep(0.25)

    seen_at = utc_now_iso()
    kept: List[Dict[str, Any]] = []
    seen_ids: set = set()
    for entry in entries:
        detail = details_by_url.get(entry["url"])
        listing = build_listing(entry, detail, seen_at)
        if not listing:
            continue
        key = listing.get("source_id") or listing.get("url")
        if key in seen_ids:
            continue
        seen_ids.add(key)
        if within_radius(listing):
            kept.append(listing)

    if not kept:
        detail = "; ".join(detail_errors[:2])
        _set_status(status, requests=requests, partial=bool(detail_errors))
        raise RuntimeError(
            f"Craigslist returned {len(entries)} search results but no usable listings inside 100 miles"
            + (f" ({detail})" if detail else "")
        )

    kept.sort(key=lambda x: (x.get("price") or 0, x.get("distance_miles") or 999))
    partial = bool(detail_errors)
    _set_status(status, partial=partial, requests=requests)
    fallback_count = sum(1 for e in entries if details_by_url.get(e["url"]) is None)
    tail = f" ({fallback_count} used search-page data only)" if fallback_count else ""
    _emit(
        progress,
        status,
        f"Craigslist: {len(kept)} cars within 100 mi from {len(entries)} search results{tail}",
    )
    return kept
