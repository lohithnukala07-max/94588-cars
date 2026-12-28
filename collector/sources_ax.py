"""AutosXchange public MCP listing collector.

AutosXchange exposes a read-only MCP endpoint at
https://autos-xchange.com/api/mcp.  No login or API key is required for the
free anonymous tier, which is limited to roughly 10 rows per search call,
15 calls/minute, 45/hour and 100/day.  This module spends a small fixed call
budget per refresh on makes that OdoHunt does not cover, spreading calls over
price bands so the sample is not only the cheapest cars.

Dealer contact enrichment reads the public dealer agent cards
(``seller.agentCard`` -> ``.../agent.json``).  If a card does not contain a
phone or postal address, those fields are left empty.  Cloudflare-protected
HTML pages are never bypassed.
"""
from __future__ import annotations

import json
import logging
import re
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any, Callable, Dict, List, Optional, Tuple

from .common import (
    RADIUS_MILES,
    HOME_ZIP,
    clean_text,
    format_phone,
    http_request,
    is_new_showroom_vehicle,
    normalize_listing,
    normalize_vin,
    parse_float,
    parse_int,
    utc_now_iso,
    within_radius,
)

SOURCE_ID = "autosxchange"
SOURCE_NAME = "AutosXchange"
MCP_URL = "https://autos-xchange.com/api/mcp"
DEFAULT_MAX_CALLS = 28
MIN_CALL_INTERVAL = 4.25  # seconds: 15/min anonymous limit
ROWS_PER_CALL = 10

USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
MCP_HEADERS = {
    "User-Agent": USER_AGENT,
    "Content-Type": "application/json",
    "Accept": "application/json, text/event-stream",
    "MCP-Protocol-Version": "2025-06-18",
    "Accept-Language": "en-US,en;q=0.9",
}

# New-inventory search plan.  Every call asks the source for condition=new.
# The 11 popular affordable brands come first so even a short pull covers the
# default brand filter.  Toyota and Honda overlap OdoHunt, which lets the app
# find the same VIN at two showrooms.  Other makes and price bands go deeper
# after that.  The anonymous tier caps each call at 10 rows.
QUERY_PLAN: List[Tuple[str, Dict[str, Any]]] = [
    ("Toyota", {"sort": "newest"}),
    ("Honda", {"sort": "newest"}),
    ("Hyundai", {"sort": "newest"}),
    ("Kia", {"sort": "newest"}),
    ("Nissan", {"sort": "newest"}),
    ("Mazda", {"sort": "newest"}),
    ("Subaru", {"sort": "newest"}),
    ("Chevrolet", {"sort": "newest"}),
    ("Ford", {"sort": "newest"}),
    ("Volkswagen", {"sort": "newest"}),
    ("Mitsubishi", {"sort": "newest"}),
    ("GMC", {"sort": "newest"}),
    ("Volvo", {"sort": "newest"}),
    ("Acura", {"sort": "newest"}),
    ("Infiniti", {"sort": "newest"}),
    ("Cadillac", {"sort": "newest"}),
    ("Buick", {"sort": "newest"}),
    ("MINI", {"sort": "newest"}),
    ("Genesis", {"sort": "newest"}),
    ("Land Rover", {"sort": "newest"}),
    ("Alfa Romeo", {"sort": "newest"}),
    ("Jaguar", {"sort": "newest"}),
    ("Chevrolet", {"price_min": 0, "price_max": 35000, "sort": "price_asc"}),
    ("Nissan", {"price_min": 0, "price_max": 35000, "sort": "price_asc"}),
    ("Hyundai", {"price_min": 0, "price_max": 35000, "sort": "price_asc"}),
    ("Kia", {"price_min": 0, "price_max": 35000, "sort": "price_asc"}),
]

_log = logging.getLogger(__name__)
_CALL_LOCK = threading.Lock()
_last_call_started = 0.0
_AGENT_CACHE: Dict[str, Optional[Dict[str, Any]]] = {}
_AGENT_CACHE_LOCK = threading.Lock()


class AxLimitError(RuntimeError):
    """Raised when AutosXchange reports a rate or quota limit."""


class AxTransientError(RuntimeError):
    """Raised for a temporary MCP/network failure."""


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


def _pace() -> None:
    """Space MCP calls so we stay below the 15 calls/minute anonymous limit."""
    global _last_call_started
    with _CALL_LOCK:
        wait = MIN_CALL_INTERVAL - (time.monotonic() - _last_call_started)
        if wait > 0:
            time.sleep(wait)
        _last_call_started = time.monotonic()


def _is_limit_message(text: str) -> bool:
    low = (text or "").lower()
    return any(
        needle in low
        for needle in (
            "rate limit",
            "ratelimit",
            "too many requests",
            "daily limit",
            "hourly limit",
            "quota",
            "call limit",
            "limit reached",
            "limit exceeded",
            "free tier",
            "upgrade",
        )
    )


def _decode_mcp_body(raw: bytes, content_type: str) -> Dict[str, Any]:
    text = raw.decode("utf-8", errors="replace").strip()
    if not text:
        raise AxTransientError("empty response from AutosXchange MCP")
    # Streamable HTTP servers may answer with SSE frames.
    if "text/event-stream" in (content_type or "").lower() or text.startswith(("event:", "data:")):
        payloads: List[Dict[str, Any]] = []
        for line in text.splitlines():
            line = line.strip()
            if not line.startswith("data:"):
                continue
            chunk = line[5:].strip()
            if not chunk or chunk == "[DONE]":
                continue
            try:
                obj = json.loads(chunk)
                if isinstance(obj, dict):
                    payloads.append(obj)
            except Exception:
                continue
        for obj in reversed(payloads):
            if "result" in obj or "error" in obj:
                return obj
        raise AxTransientError("could not parse AutosXchange SSE response")
    try:
        parsed = json.loads(text)
    except Exception as exc:
        raise AxTransientError(f"AutosXchange returned invalid JSON: {text[:200]}") from exc
    if not isinstance(parsed, dict):
        raise AxTransientError("AutosXchange returned a non-object JSON response")
    return parsed


def _parse_structured(result: Dict[str, Any]) -> Dict[str, Any]:
    structured = result.get("structuredContent")
    if isinstance(structured, dict):
        return structured
    content = result.get("content")
    if isinstance(content, list):
        for entry in content:
            if isinstance(entry, dict) and entry.get("type") == "text" and entry.get("text"):
                try:
                    parsed = json.loads(entry["text"])
                    if isinstance(parsed, dict):
                        return parsed
                except Exception:
                    pass
    raise AxTransientError("AutosXchange MCP response had no structured content")


def _mcp_search(arguments: Dict[str, Any], call_id: int, counter: Dict[str, int]) -> Dict[str, Any]:
    """Run one search_listings MCP call.  Retries once on transient errors."""
    payload = {
        "jsonrpc": "2.0",
        "id": call_id,
        "method": "tools/call",
        "params": {"name": "search_listings", "arguments": arguments},
    }
    body = json.dumps(payload).encode("utf-8")
    last_exc: Optional[Exception] = None
    for attempt in range(2):
        _pace()
        counter["requests"] = counter.get("requests", 0) + 1
        req = urllib.request.Request(MCP_URL, data=body, headers=MCP_HEADERS, method="POST")
        try:
            ctx = ssl.create_default_context()
            with urllib.request.urlopen(req, timeout=45, context=ctx) as resp:
                raw = resp.read()
                status_code = resp.status
                content_type = resp.headers.get("Content-Type", "")
        except urllib.error.HTTPError as exc:
            try:
                err_body = exc.read().decode("utf-8", errors="replace")[:400]
            except Exception:
                err_body = ""
            if exc.code == 429:
                retry_after = None
                try:
                    retry_after = parse_float((exc.headers or {}).get("Retry-After"))
                except Exception:
                    retry_after = None
                raise AxLimitError(
                    f"AutosXchange rate limit (HTTP 429; retry after {retry_after or 'unknown'}s)"
                ) from exc
            if exc.code in (500, 502, 503, 504) and attempt == 0:
                last_exc = AxTransientError(f"AutosXchange HTTP {exc.code}")
                time.sleep(2.0)
                continue
            if exc.code in (401, 402, 403) and _is_limit_message(err_body):
                raise AxLimitError(f"AutosXchange limit: {err_body}") from exc
            raise RuntimeError(f"AutosXchange HTTP {exc.code}: {err_body}") from exc
        except (urllib.error.URLError, TimeoutError, OSError, ssl.SSLError) as exc:
            if attempt == 0:
                last_exc = AxTransientError(f"AutosXchange network error: {exc}")
                time.sleep(2.0)
                continue
            raise AxTransientError(f"AutosXchange network error: {exc}") from exc

        if status_code == 429:
            raise AxLimitError("AutosXchange rate limit (HTTP 429)")
        try:
            doc = _decode_mcp_body(raw, content_type)
        except AxTransientError as exc:
            if attempt == 0:
                last_exc = exc
                time.sleep(1.5)
                continue
            raise
        if isinstance(doc.get("error"), dict):
            err = doc["error"]
            message = clean_text(err.get("message")) or json.dumps(err)[:300]
            if _is_limit_message(message) or int(err.get("code") or 0) in (429, -32029):
                raise AxLimitError(f"AutosXchange limit: {message}")
            raise RuntimeError(f"AutosXchange MCP error: {message}")
        result = doc.get("result")
        if not isinstance(result, dict):
            if attempt == 0:
                last_exc = AxTransientError("AutosXchange MCP response had no result")
                time.sleep(1.5)
                continue
            raise AxTransientError("AutosXchange MCP response had no result")
        # Some servers put a limit notice in content while isError=true.
        if result.get("isError"):
            pieces = []
            for entry in result.get("content") or []:
                if isinstance(entry, dict) and entry.get("text"):
                    pieces.append(str(entry["text"]))
            message = clean_text(" ".join(pieces)) or "AutosXchange tool error"
            if _is_limit_message(message):
                raise AxLimitError(f"AutosXchange limit: {message}")
            raise RuntimeError(f"AutosXchange tool error: {message}")
        try:
            structured = _parse_structured(result)
        except AxTransientError as exc:
            if attempt == 0:
                last_exc = exc
                time.sleep(1.5)
                continue
            raise
        return structured
    raise last_exc or AxTransientError("AutosXchange MCP call failed")


def _first_value(mapping: Any, keys: Tuple[str, ...]) -> Any:
    if not isinstance(mapping, dict):
        return None
    for key in keys:
        value = mapping.get(key)
        if value not in (None, "", [], {}):
            return value
    return None


def _first_photo(item: Dict[str, Any]) -> Optional[str]:
    for key in ("image", "photo_url", "photoUrl", "primaryImage", "photo"):
        val = clean_text(item.get(key))
        if val:
            return val
    for key in ("images", "photos"):
        arr = item.get(key)
        if isinstance(arr, list) and arr:
            first = arr[0]
            if isinstance(first, str):
                return clean_text(first)
            if isinstance(first, dict):
                val = clean_text(_first_value(first, ("url", "src", "large", "medium")))
                if val:
                    return val
    return None


def _to_raw_listing(item: Dict[str, Any], now_iso: str) -> Optional[Dict[str, Any]]:
    seller = item.get("seller") if isinstance(item.get("seller"), dict) else {}
    location = item.get("location") if isinstance(item.get("location"), dict) else {}
    vin = normalize_vin(item.get("vin"))
    url = clean_text(item.get("url") or item.get("listingUrl"))
    source_id = vin or clean_text(item.get("slug")) or url
    if not source_id or not url:
        return None

    dealer_name = clean_text(seller.get("name")) or clean_text(item.get("dealer_name"))
    seller_type = clean_text(seller.get("type")) or ("dealer" if dealer_name else None)
    agent_card = clean_text(seller.get("agentCard"))

    model = clean_text(item.get("model"))
    if model:
        model = re.sub(r"\s+", " ", model)
    date_listed = (
        clean_text(item.get("dateListed"))
        or clean_text(item.get("listedAt"))
        or clean_text(item.get("firstSeen"))
        or clean_text(item.get("firstSeenAt"))
        or clean_text(item.get("createdAt"))
    )

    raw: Dict[str, Any] = {
        "source": SOURCE_ID,
        "source_name": SOURCE_NAME,
        "source_id": source_id,
        "url": url,
        "vin": vin,
        "year": item.get("year"),
        "make": item.get("make"),
        "model": model,
        "trim": item.get("trim"),
        "price": item.get("price"),
        "previous_price": _first_value(item, ("previous_price", "previousPrice", "oldPrice")),
        "price_note": _first_value(item, ("priceNote", "price_note")),
        "mileage": _first_value(item, ("miles", "mileage", "odometer")),
        "condition": item.get("condition"),
        "body_type": _first_value(item, ("body", "body_type", "bodyStyle", "body_style")),
        "fuel_type": _first_value(item, ("fuel_type", "fuelType", "fuel")),
        "transmission": _first_value(item, ("transmission", "transmissionDescription", "transmission_description")),
        "drivetrain": _first_value(item, ("drivetrain", "driveTrain", "drive_type", "drive")),
        "exterior_color": _first_value(item, ("exterior_color", "exteriorColor", "exterior", "color")),
        "interior_color": _first_value(item, ("interior_color", "interiorColor", "interior")),
        "dealer_name": dealer_name,
        "seller_type": seller_type,
        "address": _first_value(item, ("address", "dealerAddress")) or _first_value(seller, ("address",)),
        "city": clean_text(location.get("city") or item.get("city")),
        "state": clean_text(location.get("state") or item.get("state")),
        "zip": clean_text(location.get("zip") or location.get("postalCode") or item.get("zip")),
        "dealer_phone": _first_value(item, ("dealer_phone", "dealerPhone", "phone"))
        or _first_value(seller, ("phone", "dealerPhone", "telephone")),
        "dealer_url": _first_value(item, ("dealer_url", "dealerUrl", "dealerWebsite"))
        or _first_value(seller, ("url", "website", "dealerWebsite")),
        "distance_miles": _first_value(item, ("distanceMi", "distance_miles", "distance")),
        "photo_url": _first_photo(item),
        "date_listed": date_listed,
        "last_seen": clean_text(item.get("lastChecked") or item.get("lastSeen")) or now_iso,
        "title_status": _first_value(item, ("title_status", "titleStatus")),
        "market_value": _first_value(item, ("market_value", "marketValue")),
        "deal_label": _first_value(item, ("deal_label", "dealLabel", "deal_tier", "dealTier")),
        "description": _first_value(item, ("description", "sellerComments")),
    }
    if agent_card:
        raw["_agent_card"] = agent_card
    return raw


def _phone_from_value(value: Any) -> Optional[str]:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        raw = str(int(value)) if float(value).is_integer() else ""
    elif isinstance(value, str):
        raw = value
    else:
        return None
    digits = re.sub(r"\D", "", raw)
    if len(digits) == 11 and digits.startswith("1"):
        digits = digits[1:]
    if len(digits) != 10 or len(set(digits)) == 1:
        return None
    # Reject values that were just long numeric IDs (no formatting, no context).
    if isinstance(value, (int, float)) and len(str(int(value))) > 11:
        return None
    return format_phone(digits)


def _walk_contact(node: Any, phones: List[str], addresses: List[str], depth: int = 0) -> None:
    if depth > 8:
        return
    if isinstance(node, dict):
        for key, value in node.items():
            lk = str(key).lower()
            if isinstance(value, (str, int, float)) and not isinstance(value, bool):
                if any(tok in lk for tok in ("phone", "telephone", "tel")) and not any(
                    bad in lk for bad in ("calls", "preferred", "whatsapp", "rcs", "voice", "concierge")
                ):
                    phone = _phone_from_value(value)
                    if phone and phone not in phones:
                        phones.append(phone)
                elif lk in (
                    "formattedaddress",
                    "formatted_address",
                    "streetaddress",
                    "street_address",
                    "address1",
                    "dealeraddress",
                    "dealer_address",
                    "fulladdress",
                    "full_address",
                ):
                    text = clean_text(value)
                    if text and re.search(r"\d", text) and len(text) >= 8:
                        addresses.append(text)
                    elif text:
                        addresses.append(text)
                elif lk in ("address", "dealer_location", "location") and isinstance(value, str):
                    text = clean_text(value)
                    if text and re.search(r"\d", text) and len(text) >= 8:
                        addresses.append(text)
            else:
                _walk_contact(value, phones, addresses, depth + 1)
    elif isinstance(node, list):
        for entry in node[:40]:
            _walk_contact(entry, phones, addresses, depth + 1)


def _address_from_maps_uri(uri: str, dealer_name: Optional[str]) -> Optional[str]:
    if not isinstance(uri, str) or "google." not in uri or "maps" not in uri:
        return None
    try:
        parsed = urllib.parse.urlsplit(uri)
        query = urllib.parse.parse_qs(parsed.query)
        candidate = None
        for key in ("query", "q"):
            vals = query.get(key)
            if vals:
                candidate = vals[0]
                break
        if not candidate:
            return None
        text = clean_text(urllib.parse.unquote_plus(candidate))
        if not text:
            return None
        text = re.sub(r"\s+car\s+dealership\s*$", "", text, flags=re.I)
        text = re.sub(r"\s+car\s+dealer\s*$", "", text, flags=re.I)
        text = clean_text(text) or ""
        if dealer_name:
            dn = clean_text(dealer_name) or ""
            if dn and text.lower().startswith(dn.lower()):
                text = clean_text(text[len(dn):].lstrip(" ,-–—:|")) or ""
            else:
                # Try without common corporate suffixes.
                short = re.sub(r"\b(inc\.?|llc|corp\.?|co\.?|ltd\.?)\s*$", "", dn, flags=re.I).strip()
                if short and text.lower().startswith(short.lower()):
                    text = clean_text(text[len(short):].lstrip(" ,-–—:|")) or ""
        # A real street address must start with a street number and contain a comma.
        if not re.match(r"^\d{1,6}\s+\S", text) or "," not in text:
            return None
        return clean_text(text.rstrip(" ,;-"))
    except Exception:
        return None


def _extract_website(card: Dict[str, Any]) -> Optional[str]:
    candidates: List[Any] = [card.get("dealerWebsite")]
    domain_conn = card.get("domainConnection")
    if isinstance(domain_conn, dict):
        candidates.append(domain_conn.get("dealerWebsite"))
    for value in candidates:
        text = clean_text(value)
        if text and text.startswith(("http://", "https://")):
            return text
    return None


def _extract_contact(card: Dict[str, Any], dealer_name: Optional[str]) -> Tuple[Optional[str], Optional[str]]:
    phones: List[str] = []
    addresses: List[str] = []
    _walk_contact(card, phones, addresses)
    # Google Maps query URLs often carry the only structured street address.
    candidates: List[str] = []
    trust = card.get("trustIdentity") if isinstance(card.get("trustIdentity"), dict) else {}
    for key in ("googleMapsUri", "mapsUri", "google_maps_uri"):
        candidates.append(trust.get(key))
    same_as = card.get("sameAs")
    if isinstance(same_as, list):
        candidates.extend(same_as)
    for key in ("mapsUri", "googleMapsUri"):
        candidates.append(card.get(key))
    for uri in candidates:
        addr = _address_from_maps_uri(uri, dealer_name)
        if addr:
            addresses.append(addr)
            break

    address: Optional[str] = None
    # Prefer the most complete address (contains a comma and a digit).
    complete = [a for a in addresses if a and re.search(r"\d", a) and "," in a]
    if complete:
        address = max(complete, key=len)
    elif addresses:
        address = addresses[0]
    phone = phones[0] if phones else None
    return address, phone


def _load_agent_card(url: str) -> Optional[Dict[str, Any]]:
    with _AGENT_CACHE_LOCK:
        if url in _AGENT_CACHE:
            return _AGENT_CACHE[url]
    card: Optional[Dict[str, Any]] = None
    try:
        status, raw, _headers = http_request(
            url,
            method="GET",
            headers={"Accept": "application/json"},
            timeout=12,
            retries=0,
            backoff=0.5,
        )
        if status == 200:
            parsed = json.loads(raw.decode("utf-8", errors="replace"))
            if isinstance(parsed, dict) and parsed.get("dealerId"):
                card = parsed
    except Exception as exc:
        _log.debug("AutosXchange agent card unavailable (%s): %s", url, exc)
        card = None
    with _AGENT_CACHE_LOCK:
        _AGENT_CACHE[url] = card
    return card


def _enrich_from_agent_cards(raw_listings: List[Dict[str, Any]]) -> int:
    """Fill missing dealer address/phone from public AutosXchange agent cards."""
    urls = sorted({r["_agent_card"] for r in raw_listings if r.get("_agent_card")})
    if not urls:
        return 0
    # Only fetch cards not already cached; failures are cached as None.
    with _AGENT_CACHE_LOCK:
        pending = [u for u in urls if u not in _AGENT_CACHE]
    if pending:
        with ThreadPoolExecutor(max_workers=3) as pool:
            futures = {pool.submit(_load_agent_card, u): u for u in pending}
            for fut in as_completed(futures):
                try:
                    fut.result()
                except Exception:
                    pass
    enriched = 0
    for record in raw_listings:
        url = record.get("_agent_card")
        if not url:
            continue
        with _AGENT_CACHE_LOCK:
            card = _AGENT_CACHE.get(url)
        if not card:
            continue
        address, phone = _extract_contact(card, record.get("dealer_name"))
        website = _extract_website(card)
        changed = False
        if address and not record.get("address"):
            record["address"] = address
            changed = True
        if phone and not record.get("dealer_phone"):
            record["dealer_phone"] = phone
            changed = True
        if website:
            record["dealer_url"] = website
            changed = True
        if changed:
            enriched += 1
    return enriched


def collect_autosxchange(
    progress: Optional[Callable[[str], None]] = None,
    status: Optional[Dict[str, Any]] = None,
    max_calls: Optional[int] = None,
) -> List[Dict[str, Any]]:
    """Collect real AutosXchange dealer listings within 100 miles of 94588."""
    status = status if status is not None else {}
    counter: Dict[str, int] = {"requests": 0}
    now_iso = utc_now_iso()
    _set_status(status, partial=False, requests=0)

    budget = DEFAULT_MAX_CALLS if max_calls is None else int(max_calls)
    budget = max(1, min(len(QUERY_PLAN), budget))
    plan = QUERY_PLAN[:budget]
    plan_truncated = budget < len(QUERY_PLAN)

    raw_records: List[Dict[str, Any]] = []
    errors: List[str] = []
    limit_hit = False
    completed_calls = 0

    for idx, (make, extra) in enumerate(plan):
        args: Dict[str, Any] = {
            "zip": HOME_ZIP,
            "radius_mi": int(RADIUS_MILES),
            "limit": ROWS_PER_CALL,
            "page": 1,
            "condition": "new",
            "make": make,
        }
        args.update(extra)
        try:
            structured = _mcp_search(args, idx + 1, counter)
        except AxLimitError as exc:
            errors.append(str(exc))
            limit_hit = True
            _log.warning("AutosXchange stopped early: %s", exc)
            break
        except Exception as exc:
            errors.append(f"{make}: {exc}")
            _log.warning("AutosXchange query failed (%s): %s", make, exc)
            # If the very first call fails and nothing has been collected there
            # is no point spending more calls against a failing endpoint.
            if not raw_records:
                break
            continue
        completed_calls += 1
        results = structured.get("results")
        if not isinstance(results, list):
            errors.append(f"{make}: missing results array")
            continue
        for item in results:
            if isinstance(item, dict):
                raw = _to_raw_listing(item, now_iso)
                if raw:
                    raw_records.append(raw)
        _emit(
            progress,
            status,
            f"AutosXchange: call {idx + 1}/{len(plan)} ({make}) - {len(raw_records)} raw listings",
        )

    if not raw_records:
        detail = "; ".join(errors[:2])
        _set_status(status, partial=True, requests=counter["requests"])
        raise RuntimeError("AutosXchange returned no listings" + (f" ({detail})" if detail else ""))

    # Best-effort dealer address/phone enrichment via public agent cards.
    try:
        enriched = _enrich_from_agent_cards(raw_records)
    except Exception as exc:  # enrichment is optional, never fail the source
        _log.warning("AutosXchange dealer card enrichment failed: %s", exc)
        enriched = 0

    kept: List[Dict[str, Any]] = []
    seen: set = set()
    for raw in raw_records:
        key = raw.get("vin") or raw.get("source_id") or raw.get("url")
        if key in seen:
            continue
        seen.add(key)
        listing = normalize_listing(raw, now=now_iso)
        if listing and within_radius(listing) and is_new_showroom_vehicle(listing):
            kept.append(listing)

    if not kept:
        if raw_records:
            _set_status(status, partial=bool(limit_hit or errors or plan_truncated), requests=counter["requests"], empty_ok=True)
            _emit(
                progress,
                status,
                f"AutosXchange: 0 new showroom cars from {len(raw_records)} raw listings",
            )
            return []
        detail = "; ".join(errors[:2])
        _set_status(status, partial=True, requests=counter["requests"])
        raise RuntimeError(
            f"AutosXchange returned no listings" + (f" ({detail})" if detail else "")
        )

    kept.sort(key=lambda x: (x.get("price") or 0, x.get("distance_miles") or 999))
    partial = bool(limit_hit or errors or plan_truncated)
    _set_status(status, partial=partial, requests=counter["requests"])
    tail = ""
    if limit_hit:
        tail = " (stopped early at rate/quota limit)"
    elif errors:
        tail = f" (partial: {len(errors)} call(s) failed)"
    elif plan_truncated:
        tail = f" (partial plan: {len(plan)} of {len(QUERY_PLAN)} calls)"
    msg = (
        f"AutosXchange: {len(kept)} new showroom cars within 100 mi from {completed_calls} call(s)"
        f"{'; ' + str(enriched) + ' dealer contact(s) enriched' if enriched else ''}{tail}"
    )
    _emit(progress, status, msg)
    return kept
