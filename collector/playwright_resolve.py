"""Resolve exact showroom car pages with a real Chromium browser (Playwright).

Handles JavaScript dealer portals (Dealer.com / Cars Commerce-DealerInspire and
generic JSON/DOM pages), sitemaps, and hard-blocked sites with alternate hosts
and human pacing.  Each showroom result records the method and platform that
worked so later refreshes can reuse it.
"""
from __future__ import annotations

import json
import re
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

VIN_RE = re.compile(r"\b[A-HJ-NPR-Z0-9]{17}\b")
UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
BLOCK_TEXT = (
    "access denied", "attention required", "just a moment", "verify you are human",
    "verifying you are human", "request blocked", "403 forbidden", "enable javascript and cookies",
    "pardon our interruption", "bot protection", "are you a robot", "human verification",
)
BAD_URL_PARTS = (
    "facebook.com", "instagram.com", "twitter.com", "youtube.com", "google.com",
    "maps.google", "cdn.", "static.", "pictures.", "doubleclick", "sentry", "datadog",
    "google-analytics", "googletagmanager", "recaptcha", "cookie", "privacy", "legal",
    "javascript:", "mailto:", "tel:", "sms:",
)
IMAGE_EXT = (".jpg", ".jpeg", ".png", ".gif", ".webp", ".svg", ".ico", ".mp4", ".pdf", ".css", ".js")


def _now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _host_key(url: str) -> str:
    try:
        h = (urllib.parse.urlsplit(url).netloc or "").lower().split("@")[-1]
    except Exception:
        h = ""
    if h.startswith("www."):
        h = h[4:]
    return h


def _origin(url: str) -> str:
    try:
        p = urllib.parse.urlsplit(url if "://" in url else "https://" + url)
        if p.scheme and p.netloc:
            return f"{p.scheme}://{p.netloc}"
    except Exception:
        pass
    return ""


def _blocked(status: int, html: str) -> bool:
    low = (html or "")[:20000].lower()
    if status in (401, 403, 407, 429, 503):
        return True
    if len(html or "") < 600 and any(t in low for t in BLOCK_TEXT):
        return True
    return any(t in low for t in BLOCK_TEXT[:9])


def _valid_vin(value: Any) -> bool:
    return isinstance(value, str) and bool(VIN_RE.fullmatch(value.strip().upper()))


def _clean_url(url: Any, origin: str) -> Optional[str]:
    if not isinstance(url, str):
        return None
    u = url.strip()
    if not u or u.startswith(("javascript:", "mailto:", "tel:", "data:", "#")):
        return None
    if u.startswith("//"):
        u = "https:" + u
    elif u.startswith("/"):
        u = origin.rstrip("/") + u
    elif not u.startswith("http"):
        return None
    low = u.lower()
    if any(b in low for b in BAD_URL_PARTS) or low.split("?")[0].endswith(IMAGE_EXT):
        return None
    return u.split("#")[0]


def _find_vin_values(obj: Any) -> List[str]:
    found: List[str] = []
    if isinstance(obj, str):
        if _valid_vin(obj):
            found.append(obj.strip().upper())
    elif isinstance(obj, dict):
        for k, v in obj.items():
            if isinstance(v, str) and re.search(r"vin|vehicleIdentification", str(k), re.I) and _valid_vin(v):
                found.append(v.strip().upper())
    return list(dict.fromkeys(found))


URL_KEYS = (
    "vdp_url", "vdpUrl", "vdp", "vehicle_url", "vehicleUrl", "detail_url", "detailUrl",
    "details_url", "detailsUrl", "vehicle_detail_url", "web_url", "webUrl", "seo_url",
    "canonical_url", "permalink", "public_url", "page_url", "href", "link", "url", "path",
)


def _find_url_values(obj: Any, origin: str) -> List[str]:
    out: List[str] = []
    if not isinstance(obj, dict):
        return out
    lowered = {str(k).lower(): v for k, v in obj.items()}
    for key in URL_KEYS:
        if key.lower() in lowered:
            val = lowered[key.lower()]
            if isinstance(val, dict):
                val = val.get("href") or val.get("url") or val.get("path")
            if isinstance(val, str):
                u = _clean_url(val, origin)
                if u and not re.search(r"/api/|/assets?/|/static/", u.lower()):
                    out.append(u)
    return list(dict.fromkeys(out))


def _links_from_json_obj(obj: Any, origin: str, out: Dict[str, str], depth: int = 0) -> None:
    if depth > 14:
        return
    if isinstance(obj, list):
        for item in obj:
            _links_from_json_obj(item, origin, out, depth + 1)
        return
    if not isinstance(obj, dict):
        return
    vins = _find_vin_values(obj)
    urls = _find_url_values(obj, origin)
    if len(vins) == 1 and urls:
        # Prefer a URL that looks like a vehicle page.
        best = next((u for u in urls if re.search(r"/vehicle|/new/|/used/|/inventory|/vdp|/detail|[A-Z0-9]{17}", u, re.I)), urls[0])
        out.setdefault(vins[0], best)
    for value in obj.values():
        if isinstance(value, (dict, list)):
            _links_from_json_obj(value, origin, out, depth + 1)


def _walk_ld(node: Any, out: List[Dict[str, str]]) -> None:
    if isinstance(node, list):
        for x in node:
            _walk_ld(x, out)
        return
    if not isinstance(node, dict):
        return
    vin = node.get("vehicleIdentificationNumber")
    if isinstance(vin, str) and _valid_vin(vin):
        url = node.get("url")
        if not url and isinstance(node.get("offers"), dict):
            url = node["offers"].get("url")
        if not url and isinstance(node.get("offers"), list) and node["offers"]:
            off = node["offers"][0]
            if isinstance(off, dict):
                url = off.get("url")
                if not url and isinstance(off.get("itemOffered"), dict):
                    url = off["itemOffered"].get("url")
        if isinstance(url, str) and url:
            out.append({"vin": vin.strip().upper(), "url": url})
    for value in node.values():
        if isinstance(value, (dict, list)):
            _walk_ld(value, out)


def _links_from_html(html: str, origin: str) -> Dict[str, str]:
    out: Dict[str, str] = {}
    # JSON-LD
    for m in re.finditer(r'<script[^>]*type=["\']application/ld\+json["\'][^>]*>(.*?)</script>', html or "", re.S | re.I):
        raw = m.group(1).strip()
        try:
            data = json.loads(raw)
        except Exception:
            continue
        items: List[Dict[str, str]] = []
        _walk_ld(data, items)
        for item in items:
            u = _clean_url(item.get("url"), origin)
            if u:
                out.setdefault(item["vin"], u)
    if html:
        # Regex for vin/href in anchor tags.
        for m in re.finditer(r'<a[^>]+href=["\']([^"\']+)["\'][^>]*>(.*?)</a>', html, re.S | re.I):
            href = _clean_url(m.group(1), origin)
            if not href:
                continue
            vm = VIN_RE.search(href.upper())
            if vm:
                out.setdefault(vm.group(0), href)
        # VIN and URL in nearby JSON fields.
        for m in re.finditer(r'"(?:vin|vehicleIdentificationNumber)"\s*:\s*"([A-HJ-NPR-Z0-9]{17})"', html):
            vin = m.group(1).upper()
            if vin in out:
                continue
            window = html[max(0, m.start() - 900): m.end() + 1200]
            um = re.search(r'"(?:vdp_url|vdpUrl|vehicle_url|detail_url|url|link|href|permalink)"\s*:\s*"([^"]+)"', window)
            if um:
                u = _clean_url(um.group(1).replace("\\/", "/"), origin)
                if u:
                    out.setdefault(vin, u)
    return out


def _dom_links(page, origin: str) -> Dict[str, str]:
    js = """(origin) => {
      const out = {};
      const isCarUrl = (u) => /new-|used-|/new/|/used/|/inventory|/vehicle|vehicledetails|vdp|detail|[A-HJ-NPR-Z0-9]{17}/i.test(u);
      const vinRe = /\\b[A-HJ-NPR-Z0-9]{17}\\b/g;
      const anchors = Array.from(document.querySelectorAll('a[href]'));
      for (const a of anchors) {
        const href = a.href || '';
        if (!href || !isCarUrl(href)) continue;
        const m = href.toUpperCase().match(vinRe);
        if (m) { for (const v of m) out[v] = href; continue; }
        let el = a;
        for (let depth = 0; depth < 5 && el; depth++, el = el.parentElement) {
          const txt = (el.innerText || '') + ' ' + (el.getAttribute && el.getAttribute('data-vin') || '') + ' ' + (el.innerHTML || '');
          const vm = txt.toUpperCase().match(vinRe);
          if (vm) { out[vm[0]] = href; break; }
        }
      }
      for (const el of document.querySelectorAll('[data-vin],[data-vehicle-vin],[data-vin-number]')) {
        const v = (el.getAttribute('data-vin') || el.getAttribute('data-vehicle-vin') || el.getAttribute('data-vin-number') || '').toUpperCase();
        if (!/^[A-HJ-NPR-Z0-9]{17}$/.test(v)) continue;
        const a = el.matches('a[href]') ? el : el.querySelector('a[href]');
        if (a && a.href) out[v] = a.href;
      }
      return out;
    }"""
    try:
        return {str(k).upper(): str(v) for k, v in (page.evaluate(js, origin) or {}).items() if _valid_vin(str(k))}
    except Exception:
        return {}


def _host_variants(website: str) -> List[str]:
    base = _origin(website) or ("https://" + website.strip("/"))
    p = urllib.parse.urlsplit(base)
    host = p.netloc.lower()
    bare = host[4:] if host.startswith("www.") else host
    schemes = [p.scheme or "https", "https" if p.scheme == "http" else "http"]
    hosts = [host]
    if host.startswith("www."):
        hosts.append(bare)
    else:
        hosts.append("www." + bare)
    for extra in ("m." + bare, "shop." + bare):
        if extra not in hosts:
            hosts.append(extra)
    out: List[str] = []
    for h in hosts:
        for sch in schemes:
            u = f"{sch}://{h}/"
            if u not in out:
                out.append(u)
    return out


def _launch(playwright):
    try:
        return playwright.chromium.launch(
            channel="chrome", headless=True,
            args=["--disable-blink-features=AutomationControlled", "--disable-dev-shm-usage"],
        )
    except Exception:
        return playwright.chromium.launch(
            headless=True,
            args=["--disable-blink-features=AutomationControlled", "--disable-dev-shm-usage"],
        )


def _new_context(browser):
    ctx = browser.new_context(
        user_agent=UA, viewport={"width": 1366, "height": 900}, locale="en-US",
        extra_http_headers={"Accept-Language": "en-US,en;q=0.9"},
    )
    def route(route_obj):
        try:
            if route_obj.request.resource_type in ("image", "media", "font"):
                route_obj.abort()
            else:
                route_obj.continue_()
        except Exception:
            try:
                route_obj.continue_()
            except Exception:
                pass
    ctx.route("**/*", route)
    return ctx


def _capture(page):
    cap: Dict[str, Any] = {"requests": [], "json": [], "api": []}

    def on_request(req):
        try:
            u = req.url
            if any(x in u.lower() for x in ("carscommerce.inc", "/api/", "/graphql", "/search", "/inventory")):
                entry = {"url": u, "method": req.method, "headers": dict(req.headers), "post_data": req.post_data}
                if len(cap["requests"]) < 120:
                    cap["requests"].append(entry)
                if "websites-search.api.carscommerce.inc" in u and "/listings/" in u and "/search" in u and req.method == "POST":
                    cap["api"] = entry
        except Exception:
            pass

    def on_response(resp):
        try:
            rt = resp.request.resource_type
            ct = (resp.headers.get("content-type") or "").lower()
            if rt not in ("xhr", "fetch", "document"):
                return
            if "json" not in ct and "javascript" not in ct and "text/plain" not in ct:
                return
            u = resp.url
            if any(bad in u.lower() for bad in ("sentry", "datadog", "google", "facebook", "doubleclick", "cookie", "recaptcha", "impel", "autohub", "accu-trade", "cognito", "demdex", "carnow", "tradepending", "iperceptions", "ipify")):
                return
            body = resp.text()
            if len(body) > 8_000_000:
                body = body[:8_000_000]
            if VIN_RE.search(body) or "vin" in body[:200000].lower():
                cap["json"].append({"url": u, "body": body})
        except Exception:
            pass

    page.on("request", on_request)
    page.on("response", on_response)
    return cap


# In-page fetch helper for Dealer.com (Sonic) JSON-LD pagination.
_DC_FETCH_JS = r"""
async ({urls, walkSrc}) => {
  const walk = eval('(' + walkSrc + ')');
  const out = [];
  let idx = 0, pages = 0;
  async function worker() {
    while (idx < urls.length) {
      const u = urls[idx++];
      try {
        const r = await fetch(u, {credentials: 'include'});
        if (!r.ok) continue;
        const t = await r.text();
        pages++;
        const doc = new DOMParser().parseFromString(t, 'text/html');
        for (const s of doc.querySelectorAll('script[type="application/ld+json"]')) {
          try { walk(JSON.parse(s.textContent), out); } catch (e) {}
        }
      } catch (e) {}
    }
  }
  await Promise.all(Array.from({length: 6}, () => worker()));
  return {out, pages};
}
"""
_WALK_FN_JS = r"""
function walk(node, out) {
  if (Array.isArray(node)) { for (const x of node) walk(x, out); return; }
  if (node && typeof node === 'object') {
    if (typeof node.vehicleIdentificationNumber === 'string' &&
        /^[A-HJ-NPR-Z0-9]{17}$/.test(node.vehicleIdentificationNumber)) {
      let u = node.url;
      if (!u && node.offers) {
        if (Array.isArray(node.offers) && node.offers.length) {
          u = node.offers[0].url || (node.offers[0].offers && node.offers[0].offers.url);
        } else if (typeof node.offers === 'object') {
          u = node.offers.url;
        }
      }
      if (u) out.push({vin: node.vehicleIdentificationNumber, url: u});
    }
    for (const k of Object.keys(node)) walk(node[k], out);
  }
}
"""


def _dealercom_links(page, inv_url: str, origin: str, target_vins: set) -> Tuple[Dict[str, str], Dict[str, Any]]:
    info: Dict[str, Any] = {"inventory_url": inv_url, "pages_fetched": 0}
    try:
        starts = page.eval_on_selector_all(
            "a",
            """els => els.map(a => a.getAttribute('href') || '').map(h => {
                const m = h.match(/[?&]start=(\\d+)/); return m ? parseInt(m[1], 10) : null;
            }).filter(x => x !== null)""",
        )
    except Exception:
        starts = []
    starts = sorted({int(x) for x in starts if isinstance(x, (int, float)) and x >= 0})
    diffs = [starts[i + 1] - starts[i] for i in range(len(starts) - 1) if starts[i + 1] > starts[i]]
    step = min(diffs) if diffs else 12
    if step <= 0:
        step = 12
    max_start = max(starts) if starts else 0
    base = inv_url.split("?")[0]
    urls = [base + f"?start={s}" for s in range(step, max_start + step, step)] if starts else []
    # Cap unrealistic page counts.
    urls = urls[:240]
    links: Dict[str, str] = {}
    first_items: List[Dict[str, str]] = []
    try:
        html = page.content()
        first_items = page.evaluate(
            """({html, walkSrc}) => { const walk = eval('(' + walkSrc + ')'); const out = [];
                const doc = new DOMParser().parseFromString(html, 'text/html');
                for (const s of doc.querySelectorAll('script[type="application/ld+json"]')) {
                  try { walk(JSON.parse(s.textContent), out); } catch (e) {}
                } return out; }""",
            {"html": html, "walkSrc": _WALK_FN_JS},
        ) or []
    except Exception:
        pass
    for item in first_items:
        u = _clean_url(item.get("url"), origin)
        if u:
            links[str(item.get("vin", "")).upper()] = u
    if urls:
        try:
            res = page.evaluate(_DC_FETCH_JS, {"urls": urls, "walkSrc": _WALK_FN_JS}) or {}
            info["pages_fetched"] = int(res.get("pages") or 0)
            for item in res.get("out") or []:
                u = _clean_url(item.get("url"), origin)
                if u:
                    links[str(item.get("vin", "")).upper()] = u
        except Exception as exc:
            info["fetch_error"] = f"{type(exc).__name__}: {exc}"
    info["inventory_links"] = len(links)
    info["target_links"] = sum(1 for v in target_vins if v in links)
    return links, info


def _carscommerce_links(api_entry: Dict[str, Any], origin: str, target_vins: set) -> Tuple[Dict[str, str], Dict[str, Any]]:
    info: Dict[str, Any] = {"api_url": api_entry.get("url"), "platform": "carscommerce"}
    links: Dict[str, str] = {}
    api_url = api_entry.get("url")
    headers = {str(k): str(v) for k, v in (api_entry.get("headers") or {}).items()}
    try:
        payload = json.loads(api_entry.get("post_data") or "{}")
    except Exception:
        payload = {}
    if not api_url or not isinstance(payload, dict):
        return links, info
    # Normalize only the headers needed for the public search endpoint.
    send_headers = {
        "User-Agent": UA,
        "Accept": "application/json",
        "Content-Type": "application/json",
        "Origin": origin,
        "Referer": origin.rstrip("/") + "/new-vehicles/",
    }
    for key, val in headers.items():
        lk = key.lower()
        if lk in ("x-api-key", "authorization", "x-requested-with"):
            send_headers[key] = val
    info["api_headers"] = {k: v for k, v in send_headers.items() if k.lower() == "x-api-key"}
    ctx = ssl.create_default_context()
    total = None
    for page_no in range(1, 25):
        body = dict(payload)
        body["page"] = page_no
        body["perPage"] = 100
        req = urllib.request.Request(
            api_url, data=json.dumps(body).encode("utf-8"), headers=send_headers, method="POST"
        )
        try:
            with urllib.request.urlopen(req, timeout=20, context=ctx) as resp:
                data = json.loads(resp.read().decode("utf-8", "replace"))
        except Exception as exc:
            info["error"] = f"{type(exc).__name__}: {exc}"
            break
        d = data.get("data") if isinstance(data, dict) else None
        if not isinstance(d, dict):
            break
        if total is None:
            total = d.get("total_vehicle_count")
            info["total"] = total
        listings = d.get("listings") or []
        if not listings:
            break
        for item in listings:
            if not isinstance(item, dict):
                continue
            vin = str(item.get("vin") or "").upper()
            if not _valid_vin(vin):
                continue
            u = _clean_url(item.get("vdp_url") or item.get("url") or item.get("detail_url"), origin)
            if u:
                links[vin] = u
        info["pages"] = page_no
        if total and len(links) >= int(total):
            break
    info["inventory_links"] = len(links)
    info["target_links"] = sum(1 for v in target_vins if v in links)
    info["api_payload"] = payload
    return links, info


def _sitemap_links(page, origin: str, target_vins: set) -> Tuple[Dict[str, str], List[Dict[str, Any]]]:
    links: Dict[str, str] = {}
    attempts: List[Dict[str, Any]] = []
    if not target_vins:
        return links, attempts
    js = r"""
    async ({origin, maxFiles}) => {
      const seen = new Set(); const queue = ['/robots.txt', '/sitemap.xml']; const docs = []; let fetched = 0;
      const abs = (u) => { try { return new URL(u, origin + '/').href; } catch (e) { return null; } };
      while (queue.length && fetched < maxFiles) {
        const raw = queue.shift(); const u = abs(raw); if (!u || seen.has(u)) continue; seen.add(u);
        try {
          const r = await fetch(u, {credentials: 'include'});
          fetched++;
          const t = (await r.text()).slice(0, 3000000);
          docs.push({url: u, status: r.status, text: t});
          if (u.endsWith('robots.txt')) {
            for (const line of t.split(/\r?\n/)) {
              const m = line.match(/^\s*sitemap:\s*(\S+)/i); if (m) queue.push(m[1]);
            }
          } else {
            const locs = Array.from(t.matchAll(/<loc>\s*([^<\s]+)\s*<\/loc>/gi)).map(m => m[1].replace(/&amp;/g, '&'));
            const looksIndex = /<sitemapindex/i.test(t) || locs.some(x => /\.xml(\?|$)/i.test(x));
            for (const loc of locs) {
              if (looksIndex && queue.length + fetched < maxFiles && /\.xml(\?|$)/i.test(loc)) queue.push(loc);
            }
          }
        } catch (e) { docs.push({url: u, status: 0, error: String(e)}); }
      }
      return docs;
    }
    """
    try:
        docs = page.evaluate(js, {"origin": origin, "maxFiles": 10}) or []
    except Exception as exc:
        return links, [{"method": "sitemap", "error": f"{type(exc).__name__}: {exc}"}]
    for doc in docs:
        attempts.append({"method": "sitemap", "url": doc.get("url"), "status": doc.get("status"), "chars": len(doc.get("text") or "")})
        text = doc.get("text") or ""
        upper = text.upper()
        for vin in target_vins:
            if vin in upper:
                m = re.search(r'<loc>\s*([^<\s]*' + re.escape(vin) + r'[^<\s]*)\s*</loc>', text, re.I)
                if m:
                    u = _clean_url(m.group(1).replace("&amp;", "&"), origin)
                    if u:
                        links[vin] = u
    return links, attempts


def _search_template(platform: str, origin: str, inv_url: Optional[str]) -> str:
    base = (origin or "").rstrip("/")
    if platform == "dealer.com":
        return base + "/new-inventory/index.htm?search={vin}"
    if platform == "carscommerce":
        return base + "/new-vehicles/?search={vin}"
    if platform == "carvana":
        return base + "/cars?search={vin}"
    if platform == "dealeron":
        return base + "/searchnew.aspx?search={vin}"
    if inv_url:
        sep = "&" if "?" in inv_url else "?"
        return inv_url + sep + "search={vin}"
    return base + "/new-inventory/index.htm?search={vin}"


GENERIC_VIN_SEGMENTS = {"", "vehicle-", "vehicles-", "vdp-", "detail-", "details-", "car-", "cars-", "new-", "used-", "inventory-"}


def _pattern_from_links(links: Dict[str, str], target_vins: set) -> Optional[Dict[str, str]]:
    """Find a safe generic VIN-in-URL pattern from working links.

    Reject model/trim/year slugs (for example a Jeep Wrangler URL containing a
    VIN) because replacing only the VIN would point at a different car's URL.
    """
    for vin, url in links.items():
        if vin not in target_vins or vin not in url.upper():
            continue
        idx = url.upper().find(vin)
        before = url[:idx]
        after = url[idx + len(vin):]
        if re.search(r"[?&]vin=$", before, re.I):
            return {"template": before + "{vin}" + after, "sample_vin": vin}
        last_seg = re.split(r"[/?&=]", before)[-1]
        if last_seg.rstrip("-_").lower() in GENERIC_VIN_SEGMENTS:
            template = before + "{vin}" + after
            if template.count("{vin}") == 1:
                return {"template": template, "sample_vin": vin}
    return None


def _inventory_link_from_home(page, html: str, origin: str) -> Optional[str]:
    try:
        hrefs = page.eval_on_selector_all("a[href]", "els => els.map(a => a.href)")
    except Exception:
        hrefs = []
    candidates: List[str] = []
    for href in hrefs:
        low = href.lower()
        if any(x in low for x in ("facebook.", "twitter.", "instagram.", "youtube.", "google.")):
            continue
        if re.search(r"/(new-inventory|new-vehicles|searchnew|new-cars|inventory/new|new/)(?:[/?.]|$)", low):
            score = 0
            if "new-inventory/index.htm" in low:
                score += 5
            if "/new-vehicles" in low:
                score += 4
            if "searchnew.aspx" in low:
                score += 4
            if low.rstrip("/").endswith("/new-vehicles"):
                score += 4
            if "promotion" in low or "special" in low or "#" in low:
                score -= 2
            candidates.append((score, href))
    if candidates:
        candidates.sort(key=lambda x: -x[0])
        return candidates[0][1]
    # Regex fallback in HTML.
    m = re.search(r'href=["\']([^"\']*(?:new-inventory/index\.htm|new-vehicles/?|searchnew\.aspx)[^"\']*)["\']', html or "", re.I)
    if m:
        return _clean_url(m.group(1), origin)
    return None


def _search_fallback_works(page, template: str, sample_vin: str, origin: str) -> Optional[str]:
    url = template.format(vin=urllib.parse.quote(sample_vin))
    try:
        resp = page.goto(url, wait_until="domcontentloaded", timeout=15000)
        page.wait_for_timeout(2500)
        status = resp.status if resp else 0
        html = page.content()
        if status < 400 and not _blocked(status, html) and len(html) > 800:
            return url
    except Exception:
        pass
    return None


def resolve_dealer(
    dealer_name: str,
    website: str,
    vehicles: List[Dict[str, Any]],
    *,
    hard_blocked: bool = False,
    pace_seconds: float = 2.5,
    browser=None,
    context=None,
) -> Dict[str, Any]:
    """Resolve exact car pages for one showroom using Playwright Chromium."""
    from playwright.sync_api import sync_playwright

    target_vins = {str(v.get("vin") or "").upper() for v in vehicles if _valid_vin(str(v.get("vin") or ""))}
    started = time.time()
    result: Dict[str, Any] = {
        "dealer_name": dealer_name,
        "website": website,
        "checked_at": _now_iso(),
        "status": "no_link",
        "method": None,
        "platform": None,
        "links": {},
        "fallback_template": None,
        "fallback_checked": False,
        "inventory_url": None,
        "attempts": [],
        "seconds": 0,
    }
    own_playwright = browser is None
    pw_cm = None
    try:
        if own_playwright:
            pw_cm = sync_playwright().start()
            browser = _launch(pw_cm)
            context = _new_context(browser)
        page = context.new_page()
        cap = _capture(page)
        pace = max(0.0, pace_seconds) if hard_blocked else 0.2
        origin = _origin(website) or ("https://" + website.strip("/"))
        working_origin = None
        home_html = ""
        last_status = 0
        for idx, variant in enumerate(_host_variants(website)):
            if idx and pace:
                time.sleep(pace)
            try:
                resp = page.goto(variant, wait_until="domcontentloaded", timeout=15000)
                page.wait_for_timeout(1200 if not hard_blocked else 2200)
                status = resp.status if resp else 0
                html = page.content()
                last_status = status
                blocked = _blocked(status, html)
                result["attempts"].append({
                    "stage": "home", "method": "playwright", "url": variant,
                    "status": status, "chars": len(html), "blocked": blocked,
                })
                if not blocked and len(html) > 800:
                    working_origin = _origin(page.url) or variant.rstrip("/")
                    home_html = html
                    break
            except Exception as exc:
                result["attempts"].append({"stage": "home", "method": "playwright", "url": variant, "error": f"{type(exc).__name__}: {exc}"})
        if not working_origin:
            result["status"] = "blocked"
            result["method"] = "browser_blocked"
            result["fallback_template"] = _search_template("", origin, None)
            result["seconds"] = round(time.time() - started, 1)
            return result
        origin = working_origin
        result["working_origin"] = origin
        low_home = home_html.lower()
        platform = None
        if "carvana" in low_home and (re.search(r'href=["\'][^"\']*/cars(?:["\'?#])', low_home) or "/vehicle/" in low_home):
            platform = "carvana"
        elif "dealerinspire" in low_home or "carscommerce" in low_home or "vdp_url" in low_home:
            platform = "carscommerce"
        elif "dealer.com" in low_home or "cox-digital" in low_home or "/api/ipp/" in low_home or "new-inventory/index.htm" in low_home or "new-inventory/buy.htm" in low_home:
            platform = "dealer.com"
        elif "dealeron" in low_home or "searchnew.aspx" in low_home:
            platform = "dealeron"
        result["platform"] = platform

        # Capture carvana inventory links directly when applicable.
        inv_url = _inventory_link_from_home(page, home_html, origin)
        if platform == "carvana":
            inv_url = origin + "/cars"
        if not inv_url:
            if platform == "dealer.com":
                inv_url = origin + "/new-inventory/index.htm"
            elif platform == "carscommerce":
                inv_url = origin + "/new-vehicles/"
            elif platform == "dealeron":
                inv_url = origin + "/searchnew.aspx"
            else:
                m = re.search(r'https?://[^"\']+/(?:new-inventory/index\.htm|new-vehicles/?|searchnew\.aspx|cars)', home_html, re.I)
                if m:
                    inv_url = _clean_url(m.group(0), origin)
        if inv_url and _origin(inv_url) != origin:
            inv_url = origin + urllib.parse.urlsplit(inv_url).path
        result["inventory_url"] = inv_url

        # Open the inventory page and let client-side code render.
        inv_html = ""
        if inv_url:
            if pace:
                time.sleep(pace)
            try:
                resp = page.goto(inv_url, wait_until="domcontentloaded", timeout=30000)
                page.wait_for_timeout(4500 if not hard_blocked else 4500)
                inv_html = page.content()
                inv_status = resp.status if resp else 0
                result["attempts"].append({
                    "stage": "inventory", "method": "playwright", "url": inv_url,
                    "status": inv_status, "chars": len(inv_html), "blocked": _blocked(inv_status, inv_html),
                })
            except Exception as exc:
                result["attempts"].append({"stage": "inventory", "method": "playwright", "url": inv_url, "error": f"{type(exc).__name__}: {exc}"})
        else:
            inv_html = home_html

        links: Dict[str, str] = {}
        api_info: Dict[str, Any] = {}

        # 1) Cars Commerce / DealerInspire JSON API.
        if cap.get("api"):
            api_entry = cap["api"]
            if pace and hard_blocked:
                time.sleep(pace)
            api_links, api_info = _carscommerce_links(api_entry, origin, target_vins)
            result["api"] = {k: v for k, v in api_info.items() if k in ("api_url", "api_headers", "api_payload", "total", "pages", "inventory_links", "target_links", "error")}
            result["attempts"].append({"stage": "api", "method": "carscommerce_api", "url": api_info.get("api_url"), "target_links": api_info.get("target_links")})
            if api_links:
                links.update(api_links)
                result["platform"] = "carscommerce"
                result["method"] = "carscommerce_api"

        # 2) Dealer.com JSON-LD pagination.
        if (platform == "dealer.com" or ("vehicleIdentificationNumber" in inv_html and "itemOffered" in inv_html)) and inv_url:
            # Prefer the inventory URL that actually rendered items.
            dc_url = page.url if page.url else inv_url
            dc_links, dc_info = _dealercom_links(page, dc_url, origin, target_vins)
            if dc_links:
                links.update(dc_links)
                result["platform"] = "dealer.com"
                result["method"] = "dealercom_jsonld"
                result["inventory_url"] = dc_url
                result["inventory_total_links"] = len(dc_links)
            result["attempts"].append({"stage": "jsonld", "method": "dealercom_jsonld", "url": dc_url, "links": len(dc_links), "pages": dc_info.get("pages_fetched")})

        # 3) Generic network JSON responses.
        if cap.get("json"):
            for entry in cap["json"]:
                body = entry.get("body") or ""
                if VIN_RE.search(body):
                    try:
                        obj = json.loads(body)
                        _links_from_json_obj(obj, origin, links)
                    except Exception:
                        pass
                    # Regex fallback inside JSON text.
                    for m in re.finditer(r'"(?:vin|vehicleIdentificationNumber)"\s*:\s*"([A-HJ-NPR-Z0-9]{17})"', body):
                        vin = m.group(1).upper()
                        if vin in links:
                            continue
                        win = body[max(0, m.start() - 700): m.end() + 1100]
                        um = re.search(r'"(?:vdp_url|vdpUrl|vehicle_url|detail_url|url|link|href|permalink)"\s*:\s*"([^"]+)"', win)
                        if um:
                            u = _clean_url(um.group(1).replace("\\/", "/"), origin)
                            if u:
                                links[vin] = u
            result["attempts"].append({"stage": "json", "method": "network_json", "responses": len(cap["json"]), "links": len(links)})

        # 4) Rendered DOM and HTML JSON-LD/anchors.
        if inv_html:
            html_links = _links_from_html(inv_html, origin)
            dom_links = _dom_links(page, origin)
            for vin, u in html_links.items():
                if _valid_vin(vin) and u:
                    links.setdefault(vin, u)
            for vin, u in dom_links.items():
                if _valid_vin(vin) and u:
                    links.setdefault(vin, u)
            if dom_links or html_links:
                result["attempts"].append({"stage": "dom", "method": "rendered_html", "dom": len(dom_links), "html": len(html_links)})

        # 5) Sitemap if target VINs are still missing.
        if target_vins and any(v not in links for v in target_vins):
            sm_links, sm_attempts = _sitemap_links(page, origin, target_vins - set(links))
            result["attempts"].extend(sm_attempts)
            if sm_links:
                links.update(sm_links)
                result["method"] = "sitemap" if not result["method"] else result["method"]

        # 6) If a found URL has a VIN pattern, apply it to missing target VINs.
        pattern = _pattern_from_links(links, target_vins)
        if pattern:
            for vin in target_vins:
                if vin not in links:
                    links[vin] = pattern["template"].replace("{vin}", urllib.parse.quote(vin))
            result["pattern"] = pattern
            result["attempts"].append({"stage": "pattern", "method": "vin_url_pattern", "template": pattern["template"]})
            if not result["method"]:
                result["method"] = "vin_url_pattern"

        # 7) Fallback search template for any missing VIN.
        plat = result.get("platform") or ""
        fb = _search_template(plat, origin, inv_url)
        result["fallback_template"] = fb
        if target_vins and any(v not in links for v in target_vins):
            sample = next(v for v in sorted(target_vins) if v not in links)
            if pace:
                time.sleep(pace)
            checked = _search_fallback_works(page, fb, sample, origin)
            result["fallback_checked"] = bool(checked)
            result["attempts"].append({"stage": "fallback", "method": "search_query", "url": fb.format(vin=sample), "status": "ok" if checked else "not_confirmed"})
            if not checked:
                # Try common search paths on the working origin.
                alt_templates = []
                if platform == "carscommerce":
                    alt_templates = [origin + "/searchnew.aspx?search={vin}", origin + "/inventory/?search={vin}"]
                else:
                    alt_templates = [origin + "/searchnew.aspx?search={vin}", origin + "/new-vehicles/?search={vin}", origin + "/search/?q={vin}"]
                for alt in alt_templates:
                    if pace:
                        time.sleep(pace)
                    chk = _search_fallback_works(page, alt, sample, origin)
                    result["attempts"].append({"stage": "fallback", "method": "search_query_alt", "url": alt.format(vin=sample), "status": "ok" if chk else "not_confirmed"})
                    if chk:
                        result["fallback_template"] = alt
                        result["fallback_checked"] = True
                        break

        result["links"] = {k: v for k, v in links.items() if _valid_vin(k) and v}
        result["linked_targets"] = sum(1 for v in target_vins if v in result["links"])
        result["missing_targets"] = sorted(target_vins - set(result["links"]))
        if result["linked_targets"] == len(target_vins) and target_vins:
            result["status"] = "ok"
        elif result["linked_targets"] > 0:
            result["status"] = "partial"
        elif result.get("fallback_template"):
            result["status"] = "fallback"
        if not result["method"]:
            result["method"] = "fallback_search" if result.get("fallback_template") else "no_link"
        result["seconds"] = round(time.time() - started, 1)
        try:
            page.close()
        except Exception:
            pass
        return result
    except Exception as exc:
        result["status"] = "error"
        result["error"] = f"{type(exc).__name__}: {exc}"
        result["seconds"] = round(time.time() - started, 1)
        result.setdefault("fallback_template", _search_template("", _origin(website), None))
        return result
    finally:
        if own_playwright:
            try:
                if context:
                    context.close()
            except Exception:
                pass
            try:
                if browser:
                    browser.close()
            except Exception:
                pass
            try:
                if pw_cm:
                    pw_cm.stop()
            except Exception:
                pass
