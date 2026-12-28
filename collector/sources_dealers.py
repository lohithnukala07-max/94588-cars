"""Direct showroom inventory collection through DealerOn.

Every DealerOn showroom publishes its complete new inventory in paginated
/searchnew.aspx pages and a direct VDP at /vehicledetailsvin.aspx?vin=<VIN>.
This collector follows every page for every DealerOn showroom, enriches
candidate Toyota SUVs from their VDP (fuel, drivetrain, body), and returns
normalized new showroom listings with the exact dealer-hosted car URL.
"""
from __future__ import annotations

import json
import logging
import math
import re
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple
from urllib.parse import urljoin, urlparse

from .common import (
    DATA_DIR,
    canonical_make,
    clean_text,
    normalize_body,
    normalize_drivetrain,
    normalize_fuel,
    normalize_listing,
    normalize_vin,
    parse_float,
    parse_int,
    utc_now_iso,
    within_radius,
)
from . import dealeron, net
from .specs import infer_body_type, infer_drivetrain, infer_fuel_type, infer_transmission

SOURCE_ID = "dealer_direct"
SOURCE_NAME = "DealerOn showroom inventory"
LOG = logging.getLogger(__name__)
PLATFORMS_PATH = DATA_DIR / "dealer_platforms.json"
DIRECTORY_PATH = DATA_DIR / "dealer_directory.json"
AUDIT_PATH = DATA_DIR / "dealer_link_audit.json"
LINKS_CACHE_PATH = DATA_DIR / "dealer_inventory_links.json"

# User-verified DealerOn sites that older platform scans did not flag.
KNOWN_DEALERON_SITES = (
    "dublintoyota.com", "dublinkia.com", "dublinnissan.com", "fremontford.com",
    "dublinhonda.com", "subaruofhayward.com",
)
TOYOTA_SUV_MODEL_RE = re.compile(
    r"rav4|corolla\s+cross|highlander|crown\s+signia|land\s+cruiser|4runner|sequoia|venza|c-?hr",
    re.I,
)


def _log(progress: Optional[Callable[[str], None]], status: Optional[Dict[str, Any]], message: str) -> None:
    LOG.info(message)
    if isinstance(status, dict):
        status["message"] = message
    if callable(progress):
        try:
            progress(message)
        except Exception:
            pass


def _load_json(path: Path) -> Dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _save_json(path: Path, data: Dict[str, Any]) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(path)
    except Exception:
        LOG.exception("Could not write %s", path)


def _directory() -> Dict[str, Dict[str, Any]]:
    raw = _load_json(DIRECTORY_PATH)
    dealers = raw.get("dealers") if isinstance(raw.get("dealers"), dict) else {}
    return {str(k): v for k, v in dealers.items() if isinstance(v, dict)}


def _host_of(url_or_host: Any) -> str:
    text = clean_text(url_or_host) or ""
    if "://" not in text:
        text = "https://" + text
    try:
        host = urlparse(text).netloc.lower()
    except Exception:
        return ""
    return host[4:] if host.startswith("www.") else host


def _addr_parts(info: Dict[str, Any]) -> Dict[str, Optional[str]]:
    full = clean_text(info.get("full_address")) or ""
    street = clean_text(info.get("street"))
    city = state = zip_code = None
    m = re.search(r",\s*([^,]+),\s*([A-Z]{2})\s+(\d{5})(?:-\d{4})?\b", full)
    if m:
        city, state, zip_code = m.group(1).strip(), m.group(2), m.group(3)
    if not street and full:
        street = full.split(",")[0].strip() or None
    return {"street": street, "city": city, "state": state, "zip": zip_code}


def _dealeron_targets() -> List[Dict[str, Any]]:
    """Return DealerOn showrooms with their directory data."""
    directory = _directory()
    by_site: Dict[str, Tuple[str, Dict[str, Any]]] = {}
    for name, info in directory.items():
        host = _host_of(info.get("website") or "")
        if host:
            by_site[host] = (name, info)
    platforms = _load_json(PLATFORMS_PATH)
    targets: List[Dict[str, Any]] = []
    seen_hosts = set()
    for name, entry in platforms.items():
        if not isinstance(entry, dict):
            continue
        site = clean_text(entry.get("site") or entry.get("final") or "")
        host = _host_of(site)
        if not host:
            continue
        is_do = str(entry.get("platform") or "").lower() == "dealeron"
        if not is_do and not any(host == h or host.endswith("." + h) for h in KNOWN_DEALERON_SITES):
            continue
        # Match directory entry by host, then exact/close name.
        match = by_site.get(host)
        if not match:
            for h2, pair in by_site.items():
                if h2 == host or h2.endswith("." + host) or host.endswith("." + h2):
                    match = pair
                    break
        if not match and name in directory:
            match = (name, directory[name])
        if match:
            dname, info = match
        else:
            dname, info = name, {"website": site, "name": name}
        targets.append({
            "dealer_name": dname,
            "info": info,
            "site": clean_text(info.get("website")) or site,
            "platform_site": site,
            "scan_platform": entry.get("platform") or "",
        })
        seen_hosts.add(host)
    # Known DealerOn sites in the directory even if the old scan missed them.
    for name, info in directory.items():
        host = _host_of(info.get("website") or "")
        if not host or host in seen_hosts:
            continue
        if any(host == h or host.endswith("." + h) for h in KNOWN_DEALERON_SITES):
            targets.append({
                "dealer_name": name, "info": info,
                "site": clean_text(info.get("website")) or ("https://www." + host),
                "platform_site": "https://" + host, "scan_platform": "",
            })
            seen_hosts.add(host)
    return targets


def _parse_item(item: Dict[str, Any], dealer: Dict[str, Any], base_url: str) -> Optional[Dict[str, Any]]:
    vin = normalize_vin(item.get("vin"))
    if not vin:
        return None
    # Dealer feeds sometimes include accessories (e-bikes, scooters, etc.) with
    # placeholder VINs; those are not cars and must never enter the app.
    blob_low = " ".join(
        str(item.get(k) or "") for k in ("model", "trim", "marketingName", "marketingSeries", "bodyType")
    ).lower()
    if vin.startswith("000000") or re.search(r"\b(e-?bike|bike|scooter|atv|utv|golf\s*car|mower|generator)\b", blob_low):
        return None
    sales = str(item.get("salesClass") or item.get("vehicleType") or item.get("type") or "").lower()
    if sales and any(x in sales for x in ("used", "certified", "preowned", "cpo")):
        return None
    year = parse_int(item.get("year"))
    make = canonical_make(item.get("brand") or item.get("make"))
    series = clean_text(item.get("marketingSeries")) or ""
    marketing_name = clean_text(item.get("marketingName")) or series
    if not make or not year:
        return None
    raw_model = clean_text(item.get("model"))
    if raw_model:
        model = raw_model
        trim = clean_text(item.get("trim"))
    else:
        model, trim = dealeron.split_marketing_name(marketing_name, make)
        model = clean_text(model) or clean_text(series)
        trim = clean_text(trim)
    if not model:
        return None
    # Preserve hybrid/powertrain identity in the model when DealerOn's older
    # template only puts it in marketingName (so gas and hybrid versions never merge).
    blob = f"{series} {marketing_name}".lower()
    if not raw_model:
        if "plug-in" in blob or "phev" in blob:
            if "plug" not in model.lower() and "phev" not in model.lower():
                model = re.sub(r"\s*(plug-?in\s+hybrid|hybrid|phev)\s*$", "", model, flags=re.I).strip() + " Plug-in Hybrid"
        elif "hybrid" in blob and "hybrid" not in model.lower():
            model = model + " Hybrid"
        elif re.search(r"i-force\s+max", blob) and "i-force" not in model.lower():
            model = model + " i-FORCE MAX"
    if not trim and marketing_name:
        # Trim is the part of marketingName after the model words.
        rest = re.sub(r"^\s*" + re.escape(make) + r"\s*", "", marketing_name, flags=re.I).strip()
        if model and rest.lower().startswith(model.lower()):
            rest = rest[len(model):].strip()
        trim = rest or None
    if trim:
        # DealerOn repeats the powertrain/model words inside marketingName.
        t = trim.strip()
        for prefix in (series, marketing_name, model, make):
            if prefix and t.lower().startswith(str(prefix).lower() + " "):
                t = t[len(str(prefix)):].strip()
        for _ in range(3):
            new_t = re.sub(
                r"^(?:plug[- ]?in\s+hybrid|hybrid|phev|i[- ]?force\s+max|e[- ]?awd|e[- ]?4wd)\b[\s-]*",
                "", t, flags=re.I,
            ).strip()
            if new_t == t:
                break
            t = new_t
        trim = t or None
    raw_fuel = normalize_fuel(item.get("fuelType"))
    raw_body = normalize_body(item.get("bodyType"))
    raw_drive = normalize_drivetrain(item.get("drivetrain"))
    fuel = raw_fuel or infer_fuel_type(make, model, trim, year) or "Gasoline"
    body = raw_body or infer_body_type(make, model, trim)
    drivetrain = raw_drive or infer_drivetrain(make, model, trim, fuel)
    transmission = clean_text(item.get("transmission")) or infer_transmission(make, model, trim)
    price = None
    for key in ("advertisedPrice", "ePrice", "price", "internetPrice", "sellingPrice"):
        val = parse_float(item.get(key))
        if val and val > 500:
            price = int(round(val))
            break
    if not price:
        return None
    vdp = clean_text(item.get("vdpHref"))
    if not vdp:
        vdp = dealeron.direct_vdp_url(base_url, vin)
    else:
        vdp = urljoin(base_url + "/", vdp)
    image = clean_text(item.get("imageHref"))
    addr = _addr_parts(dealer.get("info") or {})
    website = clean_text((dealer.get("info") or {}).get("website")) or base_url
    if not website.endswith("/"):
        website += "/"
    now = utc_now_iso()
    return {
        "source": SOURCE_ID,
        "source_name": SOURCE_NAME,
        "source_id": f"{_host_of(base_url)}:{vin}",
        "url": vdp,
        "vin": vin,
        "year": year,
        "make": make,
        "model": model,
        "trim": trim,
        "price": price,
        "mileage": 0,
        "condition": "new",
        "body_type": body,
        "fuel_type": fuel,
        "transmission": transmission,
        "drivetrain": drivetrain,
        "exterior_color": clean_text(item.get("exteriorColor")),
        "interior_color": clean_text(item.get("interiorColor")),
        "engine": clean_text(item.get("engine")),
        "features": [clean_text(x) for x in (item.get("features") or []) if clean_text(x)][:80],
        "dealer_name": dealer.get("dealer_name"),
        "seller_type": "dealer",
        "address": addr.get("street"),
        "city": addr.get("city"),
        "state": addr.get("state"),
        "zip": addr.get("zip"),
        "dealer_phone": (dealer.get("info") or {}).get("phone"),
        "latitude": None,
        "longitude": None,
        "_dealer_website": website,
        "photo_url": image if image and image.startswith(("http://", "https://")) else None,
        "photos": [x for x in (item.get("photos") or []) if isinstance(x, str) and x.startswith(("http://", "https://"))][:12] or ([image] if image and image.startswith(("http://", "https://")) else []),
        "dealer_url": website,
        "date_listed": None,
        "last_seen": now,
        "description": None,
        "_site_base": base_url,
    }


def _fetch_inventory_for_dealer(
    dealer: Dict[str, Any],
    *,
    allow_browser: bool = True,
    max_pages: int = 120,
    page_delay: float = 0.08,
) -> Dict[str, Any]:
    """Fetch all new-inventory pages for one DealerOn showroom."""
    site = clean_text(dealer.get("site")) or ""
    if not site:
        return {"ok": False, "error": "no website", "items": [], "attempts": []}
    parsed = urlparse(site if "://" in site else "https://" + site)
    origin = f"{parsed.scheme or 'https'}://{parsed.netloc}"
    search_url = origin + dealeron.SEARCH_NEW_PATH
    attempts: List[Dict[str, Any]] = []
    first = net.fetch(search_url, allow_browser=allow_browser, timeout=14)
    attempts.extend(first.get("attempts") or [])
    if first.get("status", 0) >= 400 or not first.get("text"):
        return {
            "ok": False, "error": first.get("error") or f"HTTP {first.get('status')}",
            "http": first.get("status"), "attempts": attempts, "items": [],
            "site": origin, "method": first.get("method"),
        }
    # Use the canonical host after redirects.
    final_url = first.get("final") or search_url
    fparsed = urlparse(final_url)
    if fparsed.netloc:
        origin = f"{fparsed.scheme or 'https'}://{fparsed.netloc}"
    first_text = first.get("text") or ""
    # Newer DealerOn showrooms render the SRP client-side and expose a JSON
    # vehicle endpoint at /api/vhcliaa/vehicle-pages/cosmos/srp/vehicles/...
    cosmos_cfg = dealeron.parse_cosmos_config(first_text)
    if cosmos_cfg:
        host = urlparse(origin).netloc
        base_api = (
            f"{origin}/api/vhcliaa/vehicle-pages/cosmos/srp/vehicles/"
            f"{cosmos_cfg['dealer_id']}/{cosmos_cfg['page_id']}"
        )

        def fetch_cosmos_page(page_no: int) -> Dict[str, Any]:
            api_url = f"{base_api}?host={host}&pt={page_no}"
            res = net.fetch(api_url, allow_browser=False, allow_curl=False, alternate=False, timeout=16)
            parsed_json = None
            if res.get("status", 0) < 400 and res.get("text"):
                try:
                    parsed_json = json.loads(res.get("text") or "")
                except Exception:
                    parsed_json = None
            return {"res": res, "json": parsed_json, "page": page_no}

        first_api = fetch_cosmos_page(1)
        if first_api.get("json") is not None:
            parsed_first = dealeron.parse_cosmos_response(first_api["json"], origin)
            items_by_vin_c: Dict[str, Dict[str, Any]] = {
                it["vin"]: it for it in (parsed_first.get("items") or []) if it.get("vin")
            }
            total_c = parsed_first.get("total") or cosmos_cfg.get("item_count")
            page_size_c = parsed_first.get("page_size") or 12
            total_pages_c = parsed_first.get("total_pages") or (
                int(math.ceil(total_c / max(page_size_c, 1))) if total_c else 1
            )
            total_pages_c = max(1, min(int(total_pages_c), max_pages))
            page_failures_c = 0
            if total_pages_c > 1:
                def get_one_c(n: int) -> Dict[str, Any]:
                    if page_delay:
                        time.sleep(page_delay)
                    return fetch_cosmos_page(n)
                with ThreadPoolExecutor(max_workers=3, thread_name_prefix="do-cosmos") as pool:
                    futures = [pool.submit(get_one_c, n) for n in range(2, total_pages_c + 1)]
                    for future in as_completed(futures):
                        try:
                            data_c = future.result()
                        except Exception:
                            page_failures_c += 1
                            continue
                        if data_c.get("json") is None:
                            page_failures_c += 1
                            continue
                        pc = dealeron.parse_cosmos_response(data_c["json"], origin)
                        for item in pc.get("items") or []:
                            vin = item.get("vin")
                            if vin and vin not in items_by_vin_c:
                                items_by_vin_c[vin] = item
            if items_by_vin_c:
                return {
                    "ok": True,
                    "site": origin,
                    "http": first.get("http") or first_api["res"].get("status"),
                    "method": "cosmos_api",
                    "pages": total_pages_c,
                    "total": total_c,
                    "items": list(items_by_vin_c.values()),
                    "attempts": (first.get("attempts") or []) + (first_api["res"].get("attempts") or []),
                    "is_dealeron": True,
                    "page_failures": page_failures_c,
                    "api": base_api,
                }
    first_page = dealeron.parse_inventory_page(first_text, origin + dealeron.SEARCH_NEW_PATH)
    items_by_vin: Dict[str, Dict[str, Any]] = {}
    for item in first_page.get("items", []):
        if item.get("vin"):
            items_by_vin[item["vin"]] = item
    total = first_page.get("total")
    first_count = len(first_page.get("items") or [])
    page_size = first_count if first_count else 12
    if total and first_count:
        pages = int(math.ceil(total / max(page_size, 1)))
    elif total and not first_count:
        pages = int(math.ceil(total / 12))
    else:
        pages = 1
    pages = max(1, min(pages, max_pages))
    is_dealeron = bool(first_page.get("is_dealeron")) or bool(items_by_vin)
    method = first.get("method") or "plain"

    if pages > 1:
        def fetch_page(page_no: int) -> Dict[str, Any]:
            if page_delay:
                time.sleep(page_delay)
            page_url = f"{origin}{dealeron.SEARCH_NEW_PATH}?pt={page_no}"
            res = net.fetch(page_url, allow_browser=False, allow_curl=False, alternate=False, timeout=14)
            return {"page": page_no, "res": res}

        page_failures = 0
        with ThreadPoolExecutor(max_workers=3, thread_name_prefix="dealeron-page") as pool:
            futures = [pool.submit(fetch_page, n) for n in range(2, pages + 1)]
            for future in as_completed(futures):
                try:
                    data = future.result()
                except Exception:
                    page_failures += 1
                    continue
                res = data["res"]
                if res.get("status", 0) >= 400 or not res.get("text"):
                    page_failures += 1
                    continue
                parsed_page = dealeron.parse_inventory_page(res.get("text") or "", f"{origin}{dealeron.SEARCH_NEW_PATH}")
                new_count = 0
                for item in parsed_page.get("items", []):
                    vin = item.get("vin")
                    if vin and vin not in items_by_vin:
                        items_by_vin[vin] = item
                        new_count += 1
                if new_count == 0 and len(parsed_page.get("items") or []) == 0:
                    page_failures += 1
    return {
        "ok": True,
        "site": origin,
        "http": first.get("status"),
        "method": method if not pages or pages == 1 else method,
        "pages": pages,
        "total": total,
        "items": list(items_by_vin.values()),
        "attempts": attempts,
        "is_dealeron": is_dealeron,
        "page_failures": page_failures if pages > 1 else 0,
    }


def _enrich_toyota_suv_vdps(
    listings: List[Dict[str, Any]],
    vdp_workers: int = 4,
    progress: Optional[Callable[[str], None]] = None,
) -> int:
    """Verify fuel/drivetrain/body on dealer-hosted VDPs for Toyota SUV candidates."""
    candidates = [
        c for c in listings
        if c.get("make") == "Toyota"
        and TOYOTA_SUV_MODEL_RE.search(str(c.get("model") or ""))
        and 2024 <= int(c.get("year") or 0) <= 2027
        and (c.get("price") or 0) <= 50000
        and str(c.get("url") or "").lower().find("vehicledetailsvin.aspx") >= 0
    ]
    if not candidates:
        return 0
    updated = 0

    def fetch_one(raw: Dict[str, Any]) -> Tuple[Dict[str, Any], Optional[Dict[str, Any]]]:
        res = net.fetch(str(raw.get("url")), allow_browser=False, allow_curl=False, alternate=False, timeout=12)
        if res.get("status", 0) >= 400 or not res.get("text"):
            return raw, None
        parsed = dealeron.parse_vdp(res.get("text") or "", raw.get("vin"))
        return raw, parsed

    with ThreadPoolExecutor(max_workers=vdp_workers, thread_name_prefix="dealeron-vdp") as pool:
        futures = [pool.submit(fetch_one, c) for c in candidates]
        done = 0
        for future in as_completed(futures):
            done += 1
            try:
                raw, vdp = future.result()
            except Exception:
                continue
            if not vdp:
                continue
            changed = False
            if vdp.get("fuel_type"):
                raw["fuel_type"] = vdp["fuel_type"]; changed = True
            if vdp.get("body_type"):
                raw["body_type"] = vdp["body_type"]; changed = True
            if vdp.get("drivetrain"):
                raw["drivetrain"] = vdp["drivetrain"]; changed = True
            if vdp.get("engine"):
                raw["engine"] = vdp["engine"]; changed = True
            if vdp.get("transmission"):
                raw["transmission"] = vdp["transmission"]; changed = True
            if vdp.get("exterior_color"):
                raw["exterior_color"] = vdp["exterior_color"]; changed = True
            if vdp.get("interior_color"):
                raw["interior_color"] = vdp["interior_color"]; changed = True
            if vdp.get("stock_number"):
                raw["stock_number"] = vdp["stock_number"]; changed = True
            if changed:
                updated += 1
            if callable(progress) and (done % 25 == 0 or done == len(candidates)):
                try:
                    progress(f"DealerOn VDP specs: {done}/{len(candidates)} Toyota SUV pages checked")
                except Exception:
                    pass
    return updated


def collect_dealeron(
    progress: Optional[Callable[[str], None]] = None,
    status: Optional[Dict[str, Any]] = None,
    dealer_limit: Optional[int] = None,
    include_vdp: bool = True,
    allow_browser: bool = True,
) -> List[Dict[str, Any]]:
    """Collect complete new inventory from every DealerOn showroom."""
    targets = _dealeron_targets()
    if dealer_limit is not None:
        targets = targets[: max(0, int(dealer_limit))]
    _log(progress, status, f"DealerOn: checking {len(targets)} showrooms")
    audit = _load_json(AUDIT_PATH)
    link_cache = _load_json(LINKS_CACHE_PATH)
    directory = _directory()
    if isinstance(audit.get("dealers"), dict):
        audit_dealers = audit["dealers"]
    else:
        audit_dealers = audit

    raw_by_dealer: List[Tuple[Dict[str, Any], Dict[str, Any]]] = []
    total_items = 0
    ok_dealers = 0
    blocked_dealers = 0
    workers = 4
    with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="dealeron-inv") as pool:
        futures = {pool.submit(_fetch_inventory_for_dealer, t, allow_browser=False): t for t in targets}
        done = 0
        for future in as_completed(futures):
            target = futures[future]
            done += 1
            try:
                result = future.result()
            except Exception as exc:
                result = {"ok": False, "error": f"{type(exc).__name__}: {exc}", "items": [], "attempts": []}
            site_host = _host_of(target.get("site"))
            dname = target.get("dealer_name") or site_host
            entry = audit_dealers.get(dname) if isinstance(audit_dealers.get(dname), dict) else {}
            entry.update({
                "dealer_name": dname,
                "website": target.get("site"),
                "platform": "dealeron",
                "checked_at": utc_now_iso(),
                "source": "direct_collector",
            })
            if result.get("ok"):
                ok_dealers += 1
                items = result.get("items") or []
                total_items += len(items)
                parsed_raw: List[Dict[str, Any]] = []
                for item in items:
                    raw = _parse_item(item, target, result.get("site") or target.get("site") or "")
                    if raw:
                        parsed_raw.append(raw)
                raw_by_dealer.append((target, {
                    "raw": parsed_raw,
                    "result": result,
                    "site": result.get("site") or target.get("site"),
                }))
                site_origin = result.get("site") or target.get("site") or ""
                links_found = {}
                if result.get("is_dealeron"):
                    for item in items:
                        vin = normalize_vin(item.get("vin"))
                        if not vin:
                            continue
                        href = clean_text(item.get("vdpHref")) or dealeron.direct_vdp_url(site_origin, vin)
                        if href:
                            links_found[vin] = href
                    site_host = _host_of(site_origin)
                    if site_host and links_found:
                        link_cache[site_host] = {
                            "website": site_origin.rstrip("/") + "/",
                            "status": "ok",
                            "http": result.get("http"),
                            "checked_at": utc_now_iso(),
                            "links": links_found,
                            "method": "dealeron/" + (result.get("method") or "searchnew.aspx"),
                            "platform": "dealeron",
                            "dealer_name": dname,
                            "fetched": len(items),
                            "page_failures": result.get("page_failures", 0),
                            "pages": result.get("pages"),
                            "total": result.get("total"),
                            "attempts": result.get("attempts") or [],
                            "source": "direct_collector",
                        }
                entry.update({
                    "status": "ok" if result.get("is_dealeron") else "not_dealeron",
                    "method": result.get("method") or "plain",
                    "http": result.get("http"),
                    "inventory_total": result.get("total"),
                    "inventory_fetched": len(items),
                    "pages": result.get("pages"),
                    "page_failures": result.get("page_failures", 0),
                    "is_dealeron": result.get("is_dealeron", False),
                    "links_found": len(links_found),
                    "attempts": result.get("attempts") or [],
                    "error": None if result.get("is_dealeron") else "DealerOn markers not found on search page",
                })
            else:
                blocked_dealers += 1
                entry.update({
                    "status": "blocked",
                    "http": result.get("http"),
                    "method": result.get("method"),
                    "attempts": result.get("attempts") or [],
                    "error": result.get("error"),
                    "is_dealeron": False,
                })
            if isinstance(audit_dealers, dict):
                audit_dealers[dname] = entry
            if callable(progress) and (done % 4 == 0 or done == len(targets)):
                try:
                    progress(f"DealerOn inventory: {done}/{len(targets)} showrooms checked ({total_items} vehicles)")
                except Exception:
                    pass

    # Build raw listings across all successful dealers.
    all_raw: List[Dict[str, Any]] = []
    for _target, bundle in raw_by_dealer:
        all_raw.extend(bundle["raw"])
    vdp_updated = 0
    if include_vdp and all_raw:
        _log(progress, status, f"DealerOn: verifying specs from {sum(1 for r in all_raw if r.get('make') == 'Toyota' and TOYOTA_SUV_MODEL_RE.search(str(r.get('model') or '')) and (r.get('price') or 0) <= 50000)} Toyota SUV VDPs")
        vdp_updated = _enrich_toyota_suv_vdps(all_raw, progress=progress)

    kept: List[Dict[str, Any]] = []
    seen = set()
    for raw in all_raw:
        key = (raw.get("vin"), _host_of(raw.get("_dealer_website")))
        if key in seen:
            continue
        seen.add(key)
        # Backfill phone/address from directory if the scan entry lacked it.
        listing = normalize_listing(raw)
        if not listing:
            continue
        if listing.get("fuel_type") not in (None, "Gasoline", "Hybrid", "Plug-in Hybrid"):
            continue
        if not within_radius(listing):
            continue
        listing["dealer_website"] = raw.get("_dealer_website")
        kept.append(listing)

    # Attach audit counts for matched showrooms.
    audit_dealers_out: Dict[str, Any] = audit_dealers if isinstance(audit_dealers, dict) else {}
    for target, _bundle in raw_by_dealer:
        dname = target.get("dealer_name")
        if dname in audit_dealers_out:
            cnt = sum(1 for c in kept if c.get("dealer_name") == dname)
            audit_dealers_out[dname]["listings_kept"] = cnt

    _save_json(AUDIT_PATH, {"updated_at": utc_now_iso(), "dealers": audit_dealers_out})
    if link_cache:
        _save_json(LINKS_CACHE_PATH, link_cache)
    status["ok_dealers"] = ok_dealers
    status["blocked_dealers"] = blocked_dealers
    status["total_dealers"] = len(targets)
    status["vdp_updated"] = vdp_updated
    kept.sort(key=lambda x: (x.get("price") or 0, x.get("distance_miles") or 999))
    _log(progress, status, f"DealerOn: {len(kept)} new showroom cars within 100 mi from {ok_dealers}/{len(targets)} showrooms ({total_items} raw vehicles, {vdp_updated} VDP specs corrected)")
    if not kept:
        status["empty_ok"] = False
        status["partial"] = True
    return kept


# Source registry alias used by refresh.py.
collect_dealer_direct = collect_dealeron
