"""Best-effort real-data enrichment for kept new showroom cars.

Only empty fields are filled, and only from public dealer pages:
- showroom street address and phone from schema.org AutoDealer JSON-LD
- extra vehicle photos from Subaru dealer listing pages whose VIN matches

No guessed values. Blocked or unreadable pages are skipped and recorded in the
cache so normal refreshes stay polite and fast.
"""
from __future__ import annotations

import html
import json
import logging
import os
import re
import ssl
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from typing import Any, Dict, Iterable, List, Optional, Tuple

try:
    from .common import DATA_DIR, USER_AGENT, clean_text, format_phone, parse_iso, utc_now_iso
except ImportError:  # pragma: no cover
    from collector.common import DATA_DIR, USER_AGENT, clean_text, format_phone, parse_iso, utc_now_iso  # type: ignore

_log = logging.getLogger(__name__)

DEFAULT_BRANDS = (
    "Toyota",
    "Honda",
    "Hyundai",
    "Kia",
    "Nissan",
    "Mazda",
    "Subaru",
    "Chevrolet",
    "Ford",
    "Volkswagen",
    "Mitsubishi",
)

DEALER_CACHE_PATH = DATA_DIR / "dealer_profiles.json"
PHOTO_CACHE_PATH = DATA_DIR / "subaru_photos.json"
DEALER_DIRECTORY_PATH = DATA_DIR / "dealer_directory.json"
CAR_LINKS_CACHE_PATH = DATA_DIR / "dealer_inventory_links.json"
LINKS_AUDIT_PATH = DATA_DIR / "dealer_link_audit.json"
LINKS_OK_TTL = 4 * 3600
LINKS_FAIL_TTL = 24 * 3600
SITEMAP_WORKERS = 4
VIN_RE = re.compile(r"(?<![A-Z0-9])([A-HJ-NPR-Z0-9]{17})(?![A-Z0-9])", re.I)
FETCH_TIMEOUT = 12
MAX_PAGE_BYTES = 1_600_000
DEALER_WORKERS = 4
PHOTO_WORKERS = 3
CACHE_OK_TTL = 7 * 24 * 3600
CACHE_FAIL_TTL = 24 * 3600
PHOTO_FAIL_TTL = 3 * 24 * 3600

DEALER_WEBSITE_HINTS = {
    "hyundai of gilroy": "https://www.hyundaiofgilroy.com/",
    "san leandro mitsubishi": "https://www.sanleandromitsubishi.com/",
    "putnam mazda": "https://www.putnammazda.com/",
    "mazda san francisco": "https://www.mazdasanfrancisco.com/",
}

SKIP_HOSTS = (
    "ford.com",
    "smartpath.toyota.com",
    "autos-xchange.com",
    "autosxchange.com",
    "honda.com",
    "toyota.com",
    "subaru.com",
    "hyundaiusa.com",
    "kia.com",
    "nissanusa.com",
    "mazdausa.com",
    "chevrolet.com",
    "vw.com",
    "mitsubishicars.com",
    "jeep.com",
    "chrysler.com",
    "dodge.com",
    "ramtrucks.com",
    "mbusa.com",
    "lincoln.com",
    "porsche.com",
    "audi.com",
    "acura.com",
    "buick.com",
    "gmc.com",
    "cadillac.com",
    "infiniti.com",
    "genesis.com",
    "landroverusa.com",
    "miniusa.com",
    "volvocars.com",
)

_NAME_STOP = {
    "of", "the", "and", "inc", "llc", "auto", "group", "motors", "motor",
    "sales", "new", "used", "car", "cars", "dealership", "center", "at", "a",
}


def _load_json(path) -> Dict[str, Any]:
    try:
        data = json.loads(path.read_text())
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _save_json(path, data: Dict[str, Any]) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_text(json.dumps(data, indent=1, sort_keys=True))
        tmp.replace(path)
    except Exception as exc:
        _log.warning("Could not save enrichment cache %s: %s", path, exc)


def _cache_fresh(entry: Any, ok_ttl: int, fail_ttl: int) -> bool:
    if not isinstance(entry, dict):
        return False
    checked = parse_iso(entry.get("checked_at"))
    if checked is None:
        return False
    age = (datetime.now(timezone.utc) - checked).total_seconds()
    return age < (ok_ttl if entry.get("status") == "ok" else fail_ttl)


def _is_skipped_host(host: str) -> bool:
    host = (host or "").lower().strip(".")
    if not host:
        return True
    return any(host == skip or host.endswith("." + skip) for skip in SKIP_HOSTS)


def _root_url(url: Any) -> Optional[str]:
    if not isinstance(url, str) or not url.strip():
        return None
    try:
        parts = urllib.parse.urlsplit(url.strip())
        if parts.scheme not in ("http", "https") or not parts.netloc:
            return None
        if _is_skipped_host(parts.netloc):
            return None
        return f"{parts.scheme}://{parts.netloc}/"
    except Exception:
        return None


def _norm_name(value: Any) -> str:
    return re.sub(r"[^a-z0-9]+", " ", str(value or "").lower()).strip()


def _host_key(website: Any) -> str:
    try:
        host = urllib.parse.urlsplit(clean_text(website) or "").netloc.lower().strip(".")
    except Exception:
        return ""
    if host.startswith("www."):
        host = host[4:]
    return host


def _host_matches_website(url_or_host: Any, website: Any) -> bool:
    raw = clean_text(url_or_host) or ""
    try:
        host = urllib.parse.urlsplit(raw).netloc.lower() if "://" in raw else raw.lower()
    except Exception:
        return False
    host = host.strip(".")
    if host.startswith("www."):
        host = host[4:]
    site_host = _host_key(website)
    if not host or not site_host:
        return False
    return host == site_host or host.endswith("." + site_host) or site_host.endswith("." + host)


def _load_dealer_directory() -> Dict[str, Dict[str, Any]]:
    raw = _load_json(DEALER_DIRECTORY_PATH)
    dealers = raw.get("dealers") if isinstance(raw.get("dealers"), dict) else raw
    out: Dict[str, Dict[str, Any]] = {}
    if isinstance(dealers, dict):
        for name, entry in dealers.items():
            if isinstance(entry, dict):
                key = _norm_name(entry.get("name") or name)
                if key:
                    out[key] = entry
    return out


def _apply_dealer_directory(cars: List[Dict[str, Any]], progress=None) -> None:
    directory = _load_dealer_directory()
    if not directory:
        return
    for car in cars:
        entry = directory.get(_norm_name(car.get("dealer_name")))
        if not entry:
            continue
        website = clean_text(entry.get("website"))
        if website and website.startswith(("http://", "https://")):
            car["dealer_url"] = website
        if not _valid_phone(car.get("dealer_phone")):
            phone = _valid_phone(entry.get("phone"))
            if phone:
                car["dealer_phone"] = phone
        if not clean_text(car.get("address")):
            street = _clean_street(entry.get("street"))
            if street:
                car["address"] = street


def _is_direct_source_car_url(url: Any, vin: Any, make: Any, website: Any = None) -> bool:
    """True when a source URL already opens this exact car on the dealer site."""
    text = clean_text(url)
    if not text:
        return False
    try:
        parts = urllib.parse.urlsplit(text)
    except Exception:
        return False
    if parts.scheme not in ("http", "https") or not parts.netloc:
        return False
    if _is_skipped_host(parts.netloc):
        return False
    if website and not _host_matches_website(parts.netloc, website):
        return False
    vin_low = (clean_text(vin) or "").lower()
    path = (parts.path or "/").lower()
    query = (parts.query or "").lower()
    if path in ("", "/") and not query:
        return False
    if vin_low and vin_low in text.lower():
        return True
    if "catcher.esl" in path and "vehicleid=" in query:
        return True
    if "vehicleid=" in query or "vehicle_id=" in query:
        return True
    if "vin=" in query and vin_low and vin_low in query:
        return True
    make_low = (clean_text(make) or "").lower()
    if make_low == "subaru" and "/auto/" in path:
        return True
    return False


def _vin_from_url(url: str) -> Optional[str]:
    try:
        text = urllib.parse.unquote(url)
    except Exception:
        text = url
    for match in VIN_RE.finditer(text):
        vin = match.group(1).upper()
        if any(ch.isdigit() for ch in vin) and any(ch.isalpha() for ch in vin):
            return vin
    return None


def _parse_locs(page: str) -> List[str]:
    locs: List[str] = []
    for match in re.finditer(r"<loc>\s*(.*?)\s*</loc>", page, re.I | re.S):
        raw = match.group(1).strip()
        raw = re.sub(r"^<!\[CDATA\[|\]\]>$", "", raw).strip()
        raw = html.unescape(raw)
        if raw.startswith(("http://", "https://")):
            locs.append(raw)
    return locs


def _links_from_sitemap_text(text: str, website: str, links: Dict[str, str]) -> None:
    for url in _parse_locs(text):
        low = url.lower()
        if low.endswith(".xml") or "/used" in low or "used-" in low:
            continue
        try:
            host = urllib.parse.urlsplit(url).netloc
        except Exception:
            continue
        if not _host_matches_website(host, website):
            continue
        vin = _vin_from_url(url)
        if vin and vin not in links and ("new" in low or "/auto/" in low or "vehicle" in low):
            links[vin] = url


def _origin(website: str) -> Optional[str]:
    try:
        parts = urllib.parse.urlsplit(website if "://" in website else "https://" + website)
        if not parts.netloc:
            return None
        return f"{parts.scheme or 'https'}://{parts.netloc}"
    except Exception:
        return None


def _extract_vin_links_from_html(text: str, website: str, vin: Optional[str] = None) -> Dict[str, str]:
    """Pull dealer-hosted car URLs (or one VIN's result link) from a page."""
    links: Dict[str, str] = {}
    if not text:
        return links
    try:
        from . import dealeron as _dealeron
        for v, u in _dealeron.extract_vdp_links(text, website).items():
            links.setdefault(v, u)
    except Exception:
        pass
    urls = set()
    for m in re.finditer(r'https?://[^\s"\'<>]+', text):
        urls.add(html.unescape(m.group(0)).rstrip('\\),.;'))
    for m in re.finditer(r'href\s*=\s*["\']([^"\']+)["\']', text, re.I):
        raw = html.unescape(m.group(1)).strip()
        if raw.startswith("/"):
            urls.add(urllib.parse.urljoin(website.rstrip("/") + "/", raw))
        elif raw.startswith(("http://", "https://")):
            urls.add(raw)
    for url in urls:
        try:
            parts = urllib.parse.urlsplit(url)
        except Exception:
            continue
        if not _host_matches_website(parts.netloc, website):
            continue
        found_vin = _vin_from_url(url)
        if found_vin and found_vin not in links:
            links[found_vin] = url.split("#")[0]
    if vin and vin not in links:
        low = text.lower()
        if vin.lower() in low and not re.search(r"just a moment|attention required|access denied|verify you are human|captcha", low[:3000]):
            cands: List[str] = []
            for url in urls:
                try:
                    parts = urllib.parse.urlsplit(url)
                except Exception:
                    continue
                if not _host_matches_website(parts.netloc, website):
                    continue
                path = (parts.path or "/").lower()
                query = (parts.query or "").lower()
                if any(x in path for x in ("/search", "inventory/index", "/new-inventory/", "/used", "/finance", "/contact")) and not any(
                    x in path for x in ("/auto/new-", "/vehicle", "/detail", "/vdp")
                ):
                    continue
                if any(x in path for x in ("/auto/new-", "/vehicle", "/detail", "/vdp", "/new-inventory/", "vehicledetails")) or "vehicleid=" in query:
                    if not any(x in query for x in ("search=", "q=", "vin=")) or "vehicleid=" in query:
                        cands.append(url.split("#")[0])
            uniq = sorted(set(cands))
            if len(uniq) == 1:
                links[vin] = uniq[0]
    return links


def _dealeron_links_for_site(origin: str, allow_browser: bool = False) -> Dict[str, Any]:
    """Read all DealerOn searchnew pages and return VIN -> VDP links."""
    try:
        from . import dealeron, net
    except Exception:
        return {"links": {}, "method": "dealeron", "attempts": []}
    search_url = origin + dealeron.SEARCH_NEW_PATH
    first = net.fetch(search_url, allow_browser=allow_browser, timeout=6)
    attempts = first.get("attempts") or []
    text = first.get("text") or ""
    if first.get("status", 0) >= 400 or not text:
        return {"links": {}, "http": first.get("status"), "method": first.get("method"), "attempts": attempts, "error": first.get("error")}
    parsed = dealeron.parse_inventory_page(text, search_url)
    if not parsed.get("is_dealeron") and not parsed.get("items") and not parsed.get("links"):
        return {"links": {}, "http": first.get("status"), "method": first.get("method"), "attempts": attempts, "is_dealeron": False}
    links: Dict[str, str] = {}
    for item in parsed.get("items") or []:
        v = clean_text(item.get("vin"))
        u = clean_text(item.get("vdpHref"))
        if v and u:
            links[v] = u
    links.update({k: v for k, v in (parsed.get("links") or {}).items() if k not in links})
    total = parsed.get("total")
    first_count = len(parsed.get("items") or [])
    page_size = first_count if first_count else 12
    pages = int((total + page_size - 1) // page_size) if total and first_count else (int((total + 11) // 12) if total else 1)
    pages = max(1, min(pages, 90))
    if pages > 1:
        def fetch_page(n: int) -> Dict[str, Any]:
            res = net.fetch(f"{origin}{dealeron.SEARCH_NEW_PATH}?pt={n}", allow_browser=False, allow_curl=False, alternate=False, timeout=6)
            return res
        with ThreadPoolExecutor(max_workers=3, thread_name_prefix="do-links") as pool:
            futures = [pool.submit(fetch_page, n) for n in range(2, pages + 1)]
            for fut in as_completed(futures):
                try:
                    res = fut.result()
                except Exception:
                    continue
                if res.get("status", 0) >= 400 or not res.get("text"):
                    continue
                pp = dealeron.parse_inventory_page(res.get("text") or "", search_url)
                for item in pp.get("items") or []:
                    v = clean_text(item.get("vin"))
                    u = clean_text(item.get("vdpHref")) or (dealeron.direct_vdp_url(origin, v) if v else None)
                    if v and u:
                        links[v] = u
                for k, v in (pp.get("links") or {}).items():
                    links.setdefault(k, v)
    return {
        "links": links, "http": first.get("status"), "method": "dealeron_pages",
        "attempts": attempts, "is_dealeron": True, "pages": pages, "total": total,
    }


def _sitemap_links_for_site(origin: str, allow_browser: bool = False) -> Dict[str, Any]:
    try:
        from . import net
    except Exception:
        return {"links": {}, "attempts": []}
    attempts: List[Dict[str, Any]] = []
    robots = net.fetch(origin + "/robots.txt", allow_browser=False, allow_curl=True, alternate=True, timeout=5)
    sitemaps: List[str] = []
    if robots.get("text"):
        for m in re.finditer(r"(?im)^\s*sitemap\s*:\s*(https?://\S+)", robots.get("text") or ""):
            sitemaps.append(m.group(1).strip())
        attempts.extend(robots.get("attempts") or [])
    if not sitemaps:
        sitemaps = [origin.rstrip("/") + "/sitemap.xml"]
    seen = set()
    queue = list(dict.fromkeys(sitemaps))
    links: Dict[str, str] = {}
    fetched_maps = 0
    processed = 0
    while queue and processed < 45:
        batch = [u for u in queue[:8] if u not in seen]
        if not batch:
            break
        queue = queue[len(batch):]
        def fetch_map(u: str) -> Tuple[str, Dict[str, Any]]:
            return u, net.fetch(u, allow_browser=False, allow_curl=True, alternate=True, timeout=6)
        with ThreadPoolExecutor(max_workers=SITEMAP_WORKERS, thread_name_prefix="smap") as pool:
            futures = [pool.submit(fetch_map, u) for u in batch]
            for fut in as_completed(futures):
                try:
                    u, res = fut.result()
                except Exception:
                    continue
                processed += 1
                seen.add(u)
                if res.get("status", 0) >= 400 or not res.get("text"):
                    attempts.append({"url": u, "method": res.get("method"), "status": res.get("status"), "error": res.get("error")})
                    continue
                fetched_maps += 1
                _links_from_sitemap_text(res.get("text") or "", origin, links)
                for child in _parse_locs(res.get("text") or ""):
                    if child.lower().split("?")[0].endswith(".xml") and child not in seen and child not in queue:
                        queue.append(child)
    ordered = sorted(queue, key=lambda u: (0 if any(k in u.lower() for k in ("new", "vehicle", "inventory")) else 1, len(u)))
    for child in ordered[:20]:
        if child in seen:
            continue
        res = net.fetch(child, allow_browser=False, allow_curl=True, alternate=True, timeout=6)
        seen.add(child)
        if res.get("status", 0) < 400 and res.get("text"):
            fetched_maps += 1
            _links_from_sitemap_text(res.get("text") or "", origin, links)
    attempts.extend([{"url": origin + "/robots.txt", "method": robots.get("method"), "status": robots.get("status"), "chars": len(robots.get("text") or "")}])
    return {"links": links, "sitemaps": fetched_maps, "attempts": attempts, "http": robots.get("status")}


def _platform_inventory_links(origin: str, missing_vins: List[str], website: str, allow_browser: bool = False) -> Dict[str, Any]:
    """Try platform data endpoints and VIN lookup paths on the showroom's own site."""
    try:
        from . import net
    except Exception:
        return {"links": {}, "attempts": []}
    attempts: List[Dict[str, Any]] = []
    links: Dict[str, str] = {}
    if allow_browser is False and not missing_vins:
        return {"links": links, "attempts": attempts}
    # Dealer eProcess public inventory endpoint (allowed by its robots).
    llm_url = origin.rstrip("/") + "/llm/inventory?page=1"
    res = net.fetch(llm_url, allow_browser=False, timeout=5)
    attempts.append({"url": llm_url, "method": res.get("method"), "status": res.get("status"), "chars": len(res.get("text") or "")})
    if res.get("status", 0) < 400 and res.get("text"):
        links.update(_extract_vin_links_from_html(res.get("text") or "", website))
    # VIN lookup probes.  One probe reveals whether the site answers; only
    # then do we spend requests for the remaining VINs.
    if missing_vins:
        probe_vin = missing_vins[0]
        patterns = [
            "/vehicledetailsvin.aspx?vin={vin}",
            "/searchnew.aspx?search={vin}",
            "/new-inventory/index.htm?search={vin}",
            "/searchnew.aspx?q={vin}",
            "/inventory/new/?search={vin}",
            "/search/?q={vin}",
            "/searchnew.aspx?vin={vin}",
        ]
        working: Optional[str] = None
        for pat in patterns:
            url = origin.rstrip("/") + pat.format(vin=urllib.parse.quote(probe_vin))
            r = net.fetch(url, allow_browser=False, timeout=4)
            attempts.append({"url": url, "method": r.get("method"), "status": r.get("status"), "chars": len(r.get("text") or "")})
            if r.get("status", 0) >= 400 or not r.get("text"):
                continue
            txt = r.get("text") or ""
            if "vehicledetailsvin" in pat or '"Vehicle"' in txt or "vehicleIdentificationNumber" in txt:
                got = _extract_vin_links_from_html(txt, website, probe_vin)
                if not got.get(probe_vin) and '"Vehicle"' in txt:
                    final_u = r.get("final") or url
                    if probe_vin.lower() in txt.lower() and _host_matches_website(urllib.parse.urlsplit(final_u).netloc, website):
                        got[probe_vin] = final_u.split("#")[0]
                if got.get(probe_vin):
                    links.update(got)
                    working = pat
                    break
            else:
                got = _extract_vin_links_from_html(txt, website, probe_vin)
                if got.get(probe_vin):
                    links.update(got)
                    working = pat
                    break
        if working:
            rest = [v for v in missing_vins if v not in links][:250]
            def lookup(v: str) -> Tuple[str, Dict[str, str]]:
                u = origin.rstrip("/") + working.format(vin=urllib.parse.quote(v))
                rr = net.fetch(u, allow_browser=False, timeout=4)
                if rr.get("status", 0) >= 400 or not rr.get("text"):
                    return v, {}
                txt = rr.get("text") or ""
                got = _extract_vin_links_from_html(txt, website, v)
                if not got.get(v) and '"Vehicle"' in txt and v.lower() in txt.lower():
                    final_u = rr.get("final") or u
                    if _host_matches_website(urllib.parse.urlsplit(final_u).netloc, website):
                        got[v] = final_u.split("#")[0]
                return v, got
            with ThreadPoolExecutor(max_workers=4, thread_name_prefix="vin-lookup") as pool:
                futures = [pool.submit(lookup, v) for v in rest]
                for fut in as_completed(futures):
                    try:
                        v, got = fut.result()
                    except Exception:
                        continue
                    if got.get(v):
                        links[v] = got[v]
    return {"links": links, "attempts": attempts}


def _fallback_search_template(entry: Any, website: str) -> str:
    """Return the saved showroom-site inventory search template with {vin}."""
    if isinstance(entry, dict):
        tpl = clean_text(entry.get("fallback_template")) or clean_text(entry.get("search_template"))
        if tpl and "{vin}" in tpl and tpl.lower().startswith(("http://", "https://")):
            return tpl
    origin = _origin(website)
    if not origin:
        return ""
    platform = str((entry or {}).get("platform") or "").lower() if isinstance(entry, dict) else ""
    if platform == "carvana":
        return origin + "/cars?search={vin}"
    if platform == "carscommerce":
        return origin + "/new-vehicles/?search={vin}"
    if platform == "dealeron":
        return origin + "/searchnew.aspx?search={vin}"
    return origin + "/new-inventory/index.htm?search={vin}"


def _resolve_site_links(
    website: str,
    missing_vins: List[str],
    *,
    aggressive: bool = True,
    dealer_name: str = "",
    hard_blocked: bool = False,
    cached: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    try:
        from . import net
    except Exception:
        return {"website": website, "status": "error", "error": "net helper unavailable", "links": {}, "checked_at": utc_now_iso()}
    origin = _origin(website)
    entry: Dict[str, Any] = {"website": website, "checked_at": utc_now_iso(), "links": {}, "attempts": []}
    if not origin:
        entry.update({"status": "error", "error": "bad website"})
        return entry
    # 0) Reuse the saved working browser method (Playwright + real Chrome) for
    # known JS portals and hard-blocked showrooms.  This is the method stored
    # by the resolver (Dealer.com JSON-LD, Cars Commerce API, Carvana, generic
    # rendered-page reader).  Fall back to the older HTTP flow if it fails.
    saved = cached if isinstance(cached, dict) else {}
    saved_platform = str(saved.get("platform") or "").lower()
    saved_method = str(saved.get("method") or "")
    pw_enabled = os.environ.get("CAR_LINKS_PLAYWRIGHT", "1") != "0"
    if aggressive and pw_enabled and (
        hard_blocked
        or saved_platform in ("dealer.com", "carscommerce", "carvana")
        or saved_method.startswith(("dealercom", "carscommerce", "carvana", "fallback_search", "browser_blocked"))
        or bool(saved.get("resolver"))
    ):
        try:
            from .playwright_resolve import resolve_dealer
            pw = resolve_dealer(
                dealer_name or website,
                website,
                [{"vin": v} for v in missing_vins],
                hard_blocked=bool(hard_blocked or saved.get("status") == "blocked"),
                pace_seconds=2.0,
            )
            if pw.get("links") or pw.get("fallback_template") or pw.get("attempts"):
                entry.update({
                    "website": website,
                    "checked_at": utc_now_iso(),
                    "links": pw.get("links") or {},
                    "attempts": pw.get("attempts") or [],
                    "method": pw.get("method") or "playwright",
                    "platform": pw.get("platform"),
                    "http": pw.get("http"),
                    "fallback_template": pw.get("fallback_template"),
                    "fallback_checked": pw.get("fallback_checked"),
                    "inventory_url": pw.get("inventory_url"),
                    "resolver": {
                        "engine": "playwright",
                        "method": pw.get("method"),
                        "platform": pw.get("platform"),
                        "inventory_url": pw.get("inventory_url"),
                        "fallback_template": pw.get("fallback_template"),
                        "api": pw.get("api"),
                    },
                })
                if pw.get("links"):
                    entry["status"] = "ok"
                elif pw.get("status") == "blocked":
                    entry["status"] = "blocked"
                else:
                    entry["status"] = "ok"
                    entry["note"] = "site accessible; no exact VIN page found"
                return entry
        except Exception as exc:
            entry.setdefault("attempts", []).append({"stage": "playwright", "method": "playwright", "error": f"{type(exc).__name__}: {exc}"})
    # 1) Plain / alternate host / curl home + searchnew.
    home = net.fetch(origin + "/", allow_browser=False, timeout=5)
    attempts = list(home.get("attempts") or [])
    entry["http"] = home.get("status")
    entry["method"] = home.get("method")
    block_status = home.get("status") in (0, 401, 403, 407, 429, 500, 502, 503, 504)
    search_origin = origin
    if home.get("final"):
        try:
            fp = urllib.parse.urlsplit(home.get("final"))
            if fp.netloc:
                search_origin = f"{fp.scheme or 'https'}://{fp.netloc}"
        except Exception:
            pass
    # 2) DealerOn parser on searchnew.aspx when the site answers normally.
    if home.get("status", 0) < 400:
        do = _dealeron_links_for_site(search_origin, allow_browser=False)
        attempts.extend(do.get("attempts") or [])
        if do.get("links"):
            entry.update({"status": "ok", "links": do["links"], "method": "dealeron_pages", "platform": "dealeron", "pages": do.get("pages"), "total": do.get("total"), "attempts": attempts})
            return entry
    links: Dict[str, str] = {}
    methods: List[str] = []
    home_ok = home.get("status", 0) < 400
    # 3) Public sitemaps / robots (including sitemap indexes).
    if home_ok:
        try:
            sm = _sitemap_links_for_site(search_origin, allow_browser=False)
            attempts.extend(sm.get("attempts") or [])
            if sm.get("links"):
                links.update(sm["links"]); methods.append("sitemap")
        except Exception:
            pass
        # 4) Platform data endpoint + VIN lookup paths.
        try:
            pi = _platform_inventory_links(search_origin, missing_vins, website, allow_browser=False)
            attempts.extend(pi.get("attempts") or [])
            if pi.get("links"):
                links.update(pi["links"]); methods.append("vin_lookup")
        except Exception:
            pass
    # 5) Real browser engine for blocked sites / pages.
    browser_ok = False
    if aggressive and (block_status or not links):
        for target in (origin + "/", origin + "/searchnew.aspx"):
            b = net.fetch(target, allow_browser=True, allow_curl=False, alternate=False, timeout=6)
            attempts.extend(b.get("attempts") or [])
            if b.get("status") in (0, 401, 403, 407, 429) and not (b.get("text") or ""):
                # Host is blocked or browser failed; the second target on the
                # same host cannot do better.
                break
            if b.get("status", 0) < 400 and b.get("text"):
                browser_ok = True
                methods.append("browser")
                try:
                    from . import dealeron as _dealeron
                    if _dealeron.is_dealeron_html(b.get("text") or ""):
                        # Browser got through a DealerOn page: link patterns are now known.
                        do_links = _extract_vin_links_from_html(b.get("text") or "", website)
                        links.update(do_links)
                        try:
                            bo = urllib.parse.urlsplit(b.get("final") or target)
                            bo_origin = f"{bo.scheme or 'https'}://{bo.netloc}" if bo.netloc else search_origin
                        except Exception:
                            bo_origin = search_origin
                        more = _dealeron_links_for_site(bo_origin, allow_browser=False)
                        attempts.extend(more.get("attempts") or [])
                        if more.get("links"):
                            links.update(more["links"]); methods.append("dealeron_pages")
                            entry["platform"] = "dealeron"
                except Exception:
                    pass
                links.update(_extract_vin_links_from_html(b.get("text") or "", website))
                if links:
                    break
        if not links and browser_ok:
            try:
                sm = _sitemap_links_for_site(search_origin, allow_browser=False)
                if sm.get("links"):
                    links.update(sm["links"]); methods.append("sitemap")
                pi = _platform_inventory_links(search_origin, missing_vins, website, allow_browser=False)
                if pi.get("links"):
                    links.update(pi["links"]); methods.append("vin_lookup")
            except Exception:
                pass
    entry["attempts"] = attempts
    entry["links"] = links
    entry["method"] = "+".join(dict.fromkeys(methods)) or (home.get("method") or "plain")
    if links:
        entry["status"] = "ok"
    elif block_status and not browser_ok:
        entry["status"] = "rate_limited" if home.get("status") == 429 else ("blocked" if home.get("status") in (401, 403, 407) or browser_ok is False else "error")
        if home.get("status") == 0:
            entry["status"] = "blocked" if any("browser" in str(a.get("method")) for a in attempts) else "error"
    else:
        entry["status"] = "ok"
        entry["note"] = "site accessible; no exact VIN page found"
    return entry


def enrich_showroom_car_links(cars: List[Dict[str, Any]], progress=None, force: bool = False) -> None:
    """Find the exact car page on the showroom's own site.

    Order: source URL -> DealerOn searchnew/VDP -> robots/sitemaps -> platform
    data endpoint / VIN lookup -> real browser engine.  Never falls back to a
    search page or a different car.  Records the method and attempts per site.
    """
    targets = [car for car in cars if clean_text(car.get("vin")) and clean_text(car.get("dealer_url"))]
    if not targets:
        return
    aggressive = os.environ.get("CAR_LINKS_BROWSER", "1") != "0"
    force = force or os.environ.get("FORCE_LINK_REFRESH", "0") == "1"
    by_site: Dict[str, List[Dict[str, Any]]] = {}
    for car in targets:
        vin = clean_text(car.get("vin")).upper()
        source_url = clean_text(car.get("url"))
        website = clean_text(car.get("dealer_url"))
        if _is_direct_source_car_url(source_url, vin, car.get("make"), website):
            car["showroom_car_url"] = source_url
            continue
        car.pop("showroom_car_url", None)
        car.pop("showroom_search_url", None)
        if not website or not _root_url(website):
            continue
        site = _host_key(website)
        if not site:
            continue
        by_site.setdefault(site, []).append(car)
    if not by_site:
        return

    cache = _load_json(CAR_LINKS_CACHE_PATH)
    jobs: Dict[str, Tuple[str, List[str], str, bool]] = {}
    for site, group in by_site.items():
        website = clean_text(group[0].get("dealer_url"))
        dealer_name = clean_text(group[0].get("dealer_name"))
        cached = cache.get(site)
        fresh = isinstance(cached, dict) and _host_key(cached.get("website")) == site and _cache_fresh(cached, LINKS_OK_TTL, LINKS_FAIL_TTL)
        # A forced refresh re-attempts failed/blocked sites, but keeps verified
        # working link maps so we do not throw away known-good car pages.
        cached_ok = isinstance(cached, dict) and cached.get("status") == "ok" and bool(cached.get("links"))
        if fresh and (not force or cached_ok):
            continue
        vins = sorted({clean_text(c.get("vin")).upper() for c in group if clean_text(c.get("vin"))})
        hard_blocked = isinstance(cached, dict) and cached.get("status") == "blocked"
        jobs[site] = (website, vins, dealer_name, hard_blocked)
    if jobs:
        done = 0
        total = len(jobs)
        workers = int(os.environ.get("CAR_LINKS_WORKERS", "4" if aggressive else str(SITEMAP_WORKERS)))
        with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="links") as pool:
            futures = {
                pool.submit(
                    _resolve_site_links,
                    website,
                    vins,
                    aggressive=aggressive,
                    dealer_name=dealer_name,
                    hard_blocked=hard_blocked,
                    cached=cache.get(site) if isinstance(cache.get(site), dict) else None,
                ): site
                for site, (website, vins, dealer_name, hard_blocked) in jobs.items()
            }
            for future in as_completed(futures):
                site = futures[future]
                try:
                    entry = future.result()
                except Exception as exc:
                    entry = {"website": jobs[site][0], "status": "error", "error": f"{type(exc).__name__}: {exc}", "checked_at": utc_now_iso(), "links": {}, "attempts": []}
                # Merge with any cached links (e.g. DealerOn map) so we never lose verified links.
                old = cache.get(site) if isinstance(cache.get(site), dict) else {}
                # Keep saved working-method metadata if the new attempt is thinner.
                for meta_key in ("fallback_template", "inventory_url", "platform", "resolver"):
                    if old.get(meta_key) and not entry.get(meta_key):
                        entry[meta_key] = old.get(meta_key)
                old_links = old.get("links") if isinstance(old.get("links"), dict) else {}
                merged_links = dict(old_links)
                merged_links.update(entry.get("links") or {})
                entry["links"] = merged_links
                if merged_links and entry.get("status") not in ("ok", "partial"):
                    entry["status"] = "ok"
                cache[site] = entry
                done += 1
                if callable(progress) and (done % 3 == 0 or done == total):
                    try:
                        progress(f"Finding exact showroom car pages: {done}/{total} showrooms ({sum(len(v.get('links') or {}) for v in cache.values() if isinstance(v, dict))} links cached)")
                    except Exception:
                        pass
        _save_json(CAR_LINKS_CACHE_PATH, cache)

    audit = _load_json(LINKS_AUDIT_PATH)
    audit_dealers = audit.get("dealers") if isinstance(audit.get("dealers"), dict) else (audit if isinstance(audit, dict) else {})
    for site, group in by_site.items():
        entry = cache.get(site)
        if not isinstance(entry, dict):
            continue
        links = entry.get("links") if isinstance(entry.get("links"), dict) else {}
        website = clean_text(group[0].get("dealer_url"))
        matched = 0
        fallback_count = 0
        fallback_template = _fallback_search_template(entry, website)
        for car in group:
            vin = clean_text(car.get("vin")).upper()
            url = clean_text(links.get(vin))
            if url and _host_matches_website(urllib.parse.urlsplit(url).netloc, website):
                car["showroom_car_url"] = url
                car.pop("showroom_search_url", None)
                matched += 1
            elif vin and fallback_template:
                car["showroom_search_url"] = fallback_template.replace("{vin}", urllib.parse.quote(vin))
                car.pop("showroom_car_url", None)
                fallback_count += 1
        dealer_names = sorted({clean_text(c.get("dealer_name")) for c in group if clean_text(c.get("dealer_name"))})
        for dname in dealer_names:
            prev = audit_dealers.get(dname) if isinstance(audit_dealers.get(dname), dict) else {}
            prev.update({
                "dealer_name": dname,
                "website": website,
                "checked_at": utc_now_iso(),
                "status": "ok" if matched == len(group) else ("partial" if matched else ("blocked" if entry.get("status") in ("blocked", "rate_limited") else entry.get("status", "no_link"))),
                "method": entry.get("method"),
                "http": entry.get("http"),
                "cars_missing_direct_link": len(group),
                "cars_matched_direct_link": matched,
                "cars_fallback_search": fallback_count,
                "fallback_template": fallback_template,
                "inventory_url": entry.get("inventory_url"),
                "platform": entry.get("platform") or prev.get("platform"),
                "links_cached_for_site": len(links),
                "link_attempts": (entry.get("attempts") or [])[-12:],
                "link_error": entry.get("error") or entry.get("note"),
            })
            audit_dealers[dname] = prev
    _save_json(LINKS_AUDIT_PATH, {"updated_at": utc_now_iso(), "dealers": audit_dealers})



def _fetch_text(url: str) -> Tuple[int, str, str, Optional[str]]:
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": USER_AGENT,
            "Accept": "text/html,application/xhtml+xml;q=0.9,*/*;q=0.5",
            "Accept-Language": "en-US,en;q=0.9",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=FETCH_TIMEOUT, context=ssl.create_default_context()) as resp:
            status = getattr(resp, "status", 200)
            final = resp.geturl() or url
            raw = resp.read(MAX_PAGE_BYTES)
            charset = resp.headers.get_content_charset() or "utf-8"
            return int(status), final, raw.decode(charset, "replace"), None
    except urllib.error.HTTPError as exc:
        return int(exc.code or 0), url, "", f"HTTP {exc.code}"
    except Exception as exc:
        return 0, url, "", f"{type(exc).__name__}: {exc}"


def _iter_ld_nodes(page: str) -> Iterable[Dict[str, Any]]:
    for match in re.finditer(r"<script[^>]*application/ld\+json[^>]*>(.*?)</script>", page, re.S | re.I):
        raw = match.group(1).strip()
        if not raw:
            continue
        try:
            data = json.loads(raw)
        except Exception:
            continue
        stack: List[Any] = [data]
        while stack:
            node = stack.pop()
            if isinstance(node, dict):
                yield node
                for value in node.values():
                    if isinstance(value, (dict, list)):
                        stack.append(value)
            elif isinstance(node, list):
                stack.extend(node)


def _types(node: Dict[str, Any]) -> List[str]:
    value = node.get("@type")
    if isinstance(value, str):
        return [value.lower()]
    if isinstance(value, list):
        return [str(item).lower() for item in value]
    return []


def _name_tokens(value: Any) -> set:
    text = re.sub(r"[^a-z0-9 ]+", " ", str(value or "").lower())
    return {token for token in text.split() if len(token) > 1 and token not in _NAME_STOP}


def _name_matches(dealer_name: Any, ld_name: Any) -> bool:
    a = _name_tokens(dealer_name)
    b = _name_tokens(ld_name)
    return bool(a and b and (a & b))


def _clean_street(value: Any) -> Optional[str]:
    text = clean_text(value)
    if not text:
        return None
    text = re.sub(r"^(?:new car sales|new vehicle sales|sales|main|showroom|address)\s*[:\-]\s*", "", text, flags=re.I)
    match = re.search(r"\d", text)
    if not match:
        return None
    text = text[match.start():].strip(" ,;")
    if "," in text:
        first = text.split(",")[0].strip()
        if re.search(r"\d", first):
            text = first
    if len(text) < 5 or len(text) > 90:
        return None
    return text


def _valid_phone(value: Any) -> Optional[str]:
    if value is None:
        return None
    digits = re.sub(r"\D", "", str(value))
    if len(digits) == 11 and digits.startswith("1"):
        digits = digits[1:]
    if len(digits) != 10 or digits.startswith("0") or digits.startswith("1") and len(set(digits)) == 1:
        return None
    return format_phone(digits)


def _extract_dealer_profile(page: str, dealer_name: str) -> Optional[Dict[str, Any]]:
    nodes = list(_iter_ld_nodes(page))
    by_id: Dict[str, Dict[str, Any]] = {}
    for node in nodes:
        nid = node.get("@id")
        if isinstance(nid, str) and nid and nid not in by_id:
            by_id[nid] = node

    dealer_nodes = []
    for node in nodes:
        types = _types(node)
        if any(t in ("autodealer", "cardealer", "automotivebusiness") for t in types):
            dealer_nodes.append(node)

    postal_nodes = [node for node in nodes if "postaladdress" in _types(node) or "postaladdress" in " ".join(_types(node))]

    for node in dealer_nodes:
        ld_name = clean_text(node.get("name"))
        if not _name_matches(dealer_name, ld_name):
            continue
        address_obj: Any = node.get("address")
        if isinstance(address_obj, dict) and address_obj.get("@id") and not address_obj.get("streetAddress"):
            ref = by_id.get(str(address_obj.get("@id")))
            if ref:
                address_obj = ref
        if not isinstance(address_obj, dict) and len(postal_nodes) == 1:
            address_obj = postal_nodes[0]
        street = None
        if isinstance(address_obj, dict):
            street = _clean_street(address_obj.get("streetAddress"))
        elif isinstance(address_obj, str):
            street = _clean_street(address_obj)
        if not street and len(postal_nodes) == 1:
            street = _clean_street(postal_nodes[0].get("streetAddress"))
        phone = _valid_phone(node.get("telephone"))
        if street or phone:
            return {"address": street, "phone": phone, "ld_name": ld_name}
    return None


def _dealer_key(car: Dict[str, Any]) -> str:
    name = re.sub(r"[^a-z0-9]+", "-", str(car.get("dealer_name") or "").lower()).strip("-")
    city = re.sub(r"[^a-z0-9]+", "-", str(car.get("city") or "").lower()).strip("-")
    zip_code = str(car.get("zip") or "").strip()
    if not name:
        return ""
    return "|".join((name, city, zip_code))


def _fetch_dealer_profile(job: Dict[str, Any]) -> Dict[str, Any]:
    website = job["website"]
    status, final, page, error = _fetch_text(website)
    entry: Dict[str, Any] = {"website": website, "checked_at": utc_now_iso()}
    if error or status >= 400 or status == 0:
        if status == 429:
            entry.update({"status": "rate_limited", "http": status})
        elif status in (401, 403):
            entry.update({"status": "blocked", "http": status})
        else:
            entry.update({"status": "error", "http": status, "error": error})
        return entry
    profile = _extract_dealer_profile(page, job["dealer_name"])
    if profile and (profile.get("address") or profile.get("phone")):
        entry.update({
            "status": "ok",
            "http": status,
            "address": profile.get("address"),
            "phone": profile.get("phone"),
            "ld_name": profile.get("ld_name"),
        })
    else:
        entry.update({"status": "no_data", "http": status})
    return entry


def enrich_dealers(cars: List[Dict[str, Any]], progress=None) -> None:
    by_key: Dict[str, List[Dict[str, Any]]] = {}
    for car in cars:
        if car.get("make") not in DEFAULT_BRANDS:
            continue
        key = _dealer_key(car)
        if key:
            by_key.setdefault(key, []).append(car)
    if not by_key:
        return

    jobs: Dict[str, Dict[str, Any]] = {}
    for key, group in by_key.items():
        needs = any(not clean_text(car.get("address")) or not clean_text(car.get("dealer_phone")) for car in group)
        if not needs:
            continue
        first = group[0]
        website = None
        for car in group:
            website = _root_url(car.get("dealer_url")) or _root_url(car.get("url"))
            if website:
                break
        if not website:
            hint_name = re.sub(r"\s+", " ", re.sub(r"[^a-z0-9 ]+", " ", str(first.get("dealer_name") or "").lower())).strip()
            website = DEALER_WEBSITE_HINTS.get(hint_name)
        if not website:
            continue
        jobs[key] = {"dealer_name": clean_text(first.get("dealer_name")), "website": website}

    cache = _load_json(DEALER_CACHE_PATH)
    to_fetch: Dict[str, Dict[str, Any]] = {}
    for key, job in jobs.items():
        cached = cache.get(key)
        if isinstance(cached, dict) and cached.get("website") == job["website"] and _cache_fresh(cached, CACHE_OK_TTL, CACHE_FAIL_TTL):
            continue
        to_fetch[key] = job

    if to_fetch:
        done = 0
        total = len(to_fetch)
        with ThreadPoolExecutor(max_workers=DEALER_WORKERS, thread_name_prefix="dealer") as pool:
            futures = {pool.submit(_fetch_dealer_profile, job): key for key, job in to_fetch.items()}
            for future in as_completed(futures):
                key = futures[future]
                try:
                    entry = future.result()
                except Exception as exc:  # defensive; fetch helper catches
                    entry = {"website": to_fetch[key]["website"], "status": "error", "error": f"{type(exc).__name__}: {exc}", "checked_at": utc_now_iso()}
                cache[key] = entry
                done += 1
                if callable(progress) and (done % 10 == 0 or done == total):
                    try:
                        progress(f"Checking showroom pages for addresses and phones: {done}/{total}")
                    except Exception:
                        pass
        _save_json(DEALER_CACHE_PATH, cache)

    for key, group in by_key.items():
        entry = cache.get(key)
        if not isinstance(entry, dict) or entry.get("status") != "ok":
            continue
        address = clean_text(entry.get("address"))
        phone = _valid_phone(entry.get("phone"))
        for car in group:
            if address and not clean_text(car.get("address")):
                car["address"] = address
            if phone and not clean_text(car.get("dealer_phone")):
                car["dealer_phone"] = phone


def _vehicle_matches(page: str, vin: str) -> Tuple[bool, bool, List[str]]:
    """Return (vin_seen, matched_vehicle, matched_vehicle_images)."""
    vin_upper = vin.upper()
    vin_seen = vin_upper in page.upper()
    matched = False
    vehicle_vins: set = set()
    images: List[str] = []
    for node in _iter_ld_nodes(page):
        types = _types(node)
        if not any("vehicle" in t for t in types):
            continue
        node_vin = node.get("vehicleIdentificationNumber")
        if isinstance(node_vin, str) and node_vin.strip():
            vehicle_vins.add(node_vin.strip().upper())
        if isinstance(node_vin, str) and node_vin.strip().upper() == vin_upper:
            matched = True
            value = node.get("image")
            stack = [value]
            while stack:
                item = stack.pop(0)
                if isinstance(item, str):
                    images.append(item)
                elif isinstance(item, list):
                    stack.extend(item)
                elif isinstance(item, dict):
                    for key in ("url", "contentUrl"):
                        if isinstance(item.get(key), str):
                            images.append(item[key])
    if matched:
        return vin_seen, True, images
    if vehicle_vins and not matched:
        return vin_seen, False, []
    return vin_seen, False, []


def _extract_gallery_photos(page: str, vin: str) -> List[str]:
    vin_seen, matched, ld_images = _vehicle_matches(page, vin)
    if not vin_seen:
        return []
    # If the page has vehicle schema for a different VIN, never borrow its photos.
    has_vehicle_schema = False
    for node in _iter_ld_nodes(page):
        if any("vehicle" in t for t in _types(node)):
            if isinstance(node.get("vehicleIdentificationNumber"), str) and node.get("vehicleIdentificationNumber").strip():
                has_vehicle_schema = True
                break
    if has_vehicle_schema and not matched:
        return []

    photos: List[str] = []

    def add_url(value: Any) -> None:
        if not isinstance(value, str):
            return
        for part in value.replace("\n", ",").split(","):
            url = html.unescape(part).strip().strip("'\"[] ")
            if not url.startswith(("http://", "https://")):
                continue
            if not re.search(r"\.(?:jpe?g|png|webp)(?:\?|$)", url, re.I):
                continue
            if url not in photos:
                photos.append(url)

    for match in re.finditer(r"photoUrls\s*=\s*([\"'])(.*?)\1", page, re.I | re.S):
        add_url(match.group(2))
    for url in ld_images:
        add_url(url)
    # Team Velocity Subaru dealer pages also expose a comma-separated gallery.
    if not photos:
        for match in re.finditer(r"photoUrls\s*[:=]\s*([\"'])(.*?)\1", page, re.I | re.S):
            add_url(match.group(2))
    for match in re.finditer(r"https://content\.homenetiol\.com/[^\s\"'<>\\,]+", page, re.I):
        add_url(match.group(0))
    return photos[:12]


def _fetch_subaru_photos(job: Dict[str, Any]) -> Dict[str, Any]:
    url = job["url"]
    status, final, page, error = _fetch_text(url)
    entry: Dict[str, Any] = {"url": url, "checked_at": utc_now_iso()}
    if error or status >= 400 or status == 0:
        if status == 429:
            entry.update({"status": "rate_limited", "http": status})
        elif status in (401, 403):
            entry.update({"status": "blocked", "http": status})
        else:
            entry.update({"status": "error", "http": status, "error": error})
        return entry
    photos = _extract_gallery_photos(page, job["vin"])
    if photos:
        entry.update({"status": "ok", "http": status, "photos": photos})
    else:
        entry.update({"status": "no_data", "http": status})
    return entry


def enrich_subaru_photos(cars: List[Dict[str, Any]], progress=None) -> None:
    subarus = [
        car for car in cars
        if car.get("make") == "Subaru"
        and car.get("source") == "odohunt"
        and clean_text(car.get("vin"))
        and clean_text(car.get("url"))
    ]
    if not subarus:
        return

    cache = _load_json(PHOTO_CACHE_PATH)
    to_fetch: Dict[str, Dict[str, Any]] = {}
    for car in subarus:
        vin = clean_text(car.get("vin")).upper()
        url = clean_text(car.get("url"))
        cached = cache.get(vin)
        if isinstance(cached, dict) and cached.get("url") == url and _cache_fresh(cached, CACHE_OK_TTL, PHOTO_FAIL_TTL):
            continue
        if vin not in to_fetch:
            to_fetch[vin] = {"vin": vin, "url": url}

    if to_fetch:
        done = 0
        total = len(to_fetch)
        changed = 0
        with ThreadPoolExecutor(max_workers=PHOTO_WORKERS, thread_name_prefix="photos") as pool:
            futures = {pool.submit(_fetch_subaru_photos, job): vin for vin, job in to_fetch.items()}
            for future in as_completed(futures):
                vin = futures[future]
                try:
                    entry = future.result()
                except Exception as exc:
                    entry = {"url": to_fetch[vin]["url"], "status": "error", "error": f"{type(exc).__name__}: {exc}", "checked_at": utc_now_iso()}
                cache[vin] = entry
                done += 1
                changed += 1
                if callable(progress) and (done % 25 == 0 or done == total):
                    try:
                        progress(f"Checking Subaru dealer pages for real vehicle photos: {done}/{total}")
                    except Exception:
                        pass
                if changed >= 50:
                    _save_json(PHOTO_CACHE_PATH, cache)
                    changed = 0
        _save_json(PHOTO_CACHE_PATH, cache)

    for car in subarus:
        vin = clean_text(car.get("vin")).upper()
        entry = cache.get(vin)
        if not isinstance(entry, dict) or entry.get("status") != "ok":
            continue
        gallery = [clean_text(url) for url in (entry.get("photos") or []) if clean_text(url)]
        if not gallery:
            continue
        existing = [clean_text(url) for url in (car.get("photos") or []) if clean_text(url)]
        merged: List[str] = []
        seen = set()
        for url in gallery + existing:
            if url and url not in seen:
                seen.add(url)
                merged.append(url)
        merged = merged[:12]
        if merged:
            car["photos"] = merged
            car["photo_url"] = merged[0]


def enrich_cars(cars: List[Dict[str, Any]], progress=None) -> List[Dict[str, Any]]:
    if not cars:
        return cars
    try:
        _apply_dealer_directory(cars, progress)
    except Exception:
        _log.exception("Dealer directory enrichment failed")
    try:
        enrich_dealers(cars, progress)
    except Exception:
        _log.exception("Dealer profile enrichment failed")
    try:
        enrich_showroom_car_links(cars, progress)
    except Exception:
        _log.exception("Exact showroom car link enrichment failed")
    try:
        enrich_subaru_photos(cars, progress)
    except Exception:
        _log.exception("Subaru photo enrichment failed")
    return cars
