"""DealerOn inventory / vehicle-detail-page parser.

DealerOn showrooms publish new inventory at /searchnew.aspx in paginated
`inventorySaveItemsObj` JSON (12 items per page, ?pt=N).  Every item carries
the VIN and its direct VDP link /vehicledetailsvin.aspx?vin=<VIN>.  VDPs carry
schema.org Vehicle JSON-LD plus a Drivetrain line in the description.
"""
from __future__ import annotations

import base64
import json
import re
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urljoin, urlparse

from .common import (
    clean_text,
    normalize_body,
    normalize_drivetrain,
    normalize_fuel,
    normalize_vin,
    parse_float,
    parse_int,
)

VDP_PATH = "/vehicledetailsvin.aspx?vin={vin}"
SEARCH_NEW_PATH = "/searchnew.aspx"
VIN_RE = re.compile(r"^[A-HJ-NPR-Z0-9]{17}$")


def direct_vdp_url(site: str, vin: str) -> Optional[str]:
    vin = normalize_vin(vin)
    if not site or not vin:
        return None
    parsed = urlparse(site if "://" in site else "https://" + site)
    if not parsed.netloc:
        return None
    return f"{parsed.scheme or 'https'}://{parsed.netloc}{VDP_PATH.format(vin=vin)}"


def is_dealeron_html(html: str) -> bool:
    if not html:
        return False
    low = html.lower()
    return (
        "inventorysaveitemsobj" in low
        or "dg-inline-save-inv-" in low
        or ("vehicledetailsvin.aspx" in low and "dealeron" in low)
    )


def _json_objects(html: str) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    for m in re.finditer(r'<script[^>]*application/ld\+json[^>]*>(.*?)</script>', html, re.S | re.I):
        raw = m.group(1).strip()
        try:
            data = json.loads(raw)
        except Exception:
            continue
        if isinstance(data, list):
            out.extend(x for x in data if isinstance(x, dict))
        elif isinstance(data, dict):
            out.append(data)
    return out


def _extract_objects(html: str) -> Dict[str, Any]:
    marker = "inventorySaveItemsObj"
    idx = html.find(marker)
    if idx == -1:
        return {}
    brace = html.find("{", idx)
    if brace == -1:
        return {}
    try:
        data, _ = json.JSONDecoder().raw_decode(html[brace:])
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def parse_inventory_items(html: str, base_url: Optional[str] = None) -> List[Dict[str, Any]]:
    items: List[Dict[str, Any]] = []
    seen = set()
    obj = _extract_objects(html)
    for key, raw in obj.items():
        if not isinstance(raw, dict):
            continue
        if str(key).endswith("-mobile"):
            continue
        vin = normalize_vin(raw.get("vin"))
        if not vin or vin in seen:
            continue
        seen.add(vin)
        item = dict(raw)
        item["vin"] = vin
        href = clean_text(raw.get("vdpHref")) or clean_text(raw.get("vdpUrl"))
        if href:
            item["vdpHref"] = urljoin(base_url or "", href)
        elif base_url:
            item["vdpHref"] = direct_vdp_url(base_url, vin)
        items.append(item)
    if items:
        return items
    # Fallback for pages where only links / inline objects exist.
    if base_url:
        for vin, url in extract_vdp_links(html, base_url).items():
            if vin not in seen:
                seen.add(vin)
                items.append({"vin": vin, "vdpHref": url})
    return items


def parse_total_count(html: str) -> Optional[int]:
    for pattern in (
        r'"itemCount"\s*:\s*"?(\d+)',
        r'"totalCount"\s*:\s*"?(\d+)',
        r'data-total-count="(\d+)"',
        r'(\d[\d,]*)\s+(?:matches|results|vehicles|items)\b',
    ):
        m = re.search(pattern, html, re.I)
        if m:
            value = parse_int(m.group(1))
            if value is not None:
                return value
    return None


def extract_vdp_links(html: str, base_url: Optional[str] = None) -> Dict[str, str]:
    links: Dict[str, str] = {}
    for m in re.finditer(r'(?:https?://[^\s"\'<>]+)?/vehicledetailsvin\.aspx\?vin=([A-HJ-NPR-Z0-9]{17})', html, re.I):
        vin = normalize_vin(m.group(1))
        if not vin:
            continue
        raw = m.group(0)
        if raw.startswith("http"):
            url = raw
        elif base_url:
            url = urljoin(base_url, raw if raw.startswith("/") else "/" + raw.lstrip("/"))
        else:
            continue
        links.setdefault(vin, url.split("&")[0])
    return links


def parse_inventory_page(html: str, page_url: Optional[str] = None) -> Dict[str, Any]:
    items = parse_inventory_items(html, page_url)
    return {
        "items": items,
        "total": parse_total_count(html),
        "links": extract_vdp_links(html, page_url),
        "is_dealeron": is_dealeron_html(html),
    }


def _drivetrain_from_text(text: str) -> Optional[str]:
    m = re.search(r"Drivetrain\s*[:\-]\s*([^<\n|]{2,90})", text, re.I)
    if not m:
        return None
    raw = m.group(1)
    value = normalize_drivetrain(raw)
    if value:
        return value
    low = raw.lower()
    if re.search(r"\bawd\b|all[- ]wheel|xdrive|quattro|4matic|all4|aim\b", low):
        return "AWD"
    if re.search(r"\b4wd\b|four[- ]wheel|4x4", low):
        return "4WD"
    if re.search(r"\bfwd\b|front[- ]wheel", low):
        return "FWD"
    if re.search(r"\brwd\b|rear[- ]wheel", low):
        return "RWD"
    return None


def parse_vdp(html: str, vin: Optional[str] = None) -> Dict[str, Any]:
    """Parse one DealerOn VDP.  Only fields present on the page are returned."""
    vins = {normalize_vin(vin)} if vin else set()
    vehicles = _json_objects(html)
    vehicle: Dict[str, Any] = {}
    product: Dict[str, Any] = {}
    for entry in vehicles:
        typ = entry.get("@type")
        if isinstance(typ, list):
            types = typ
        else:
            types = [typ]
        if "Vehicle" in types and not vehicle:
            vehicle = entry
        if ("Product" in types or "Car" in types) and not product:
            product = entry
    v_vin = normalize_vin(vehicle.get("vehicleIdentificationNumber")) or normalize_vin(product.get("vehicleIdentificationNumber"))
    if v_vin:
        vins.add(v_vin)
    if not vins:
        for m in re.finditer(r"\b([A-HJ-NPR-Z0-9]{17})\b", html):
            cand = normalize_vin(m.group(1))
            if cand:
                vins.add(cand)
                break
    out: Dict[str, Any] = {}
    if vins:
        out["vin"] = next(iter(v for v in vins if v))
    name = clean_text(vehicle.get("name") or product.get("name"))
    if name:
        out["name"] = name
        m = re.match(r"^(20\d{2})\s+([^\s]+)\s+(.+)$", name)
        if m:
            out.setdefault("year", parse_int(m.group(1)))
            out.setdefault("make", m.group(2))
            rest = m.group(3).strip()
            out.setdefault("model", rest)
    year = parse_int(vehicle.get("vehicleModelDate") or product.get("vehicleModelDate"))
    if year:
        out["year"] = year
    make = vehicle.get("manufacturer")
    if isinstance(make, dict):
        make = make.get("name")
    if not make and isinstance(vehicle.get("brand"), dict):
        make = vehicle["brand"].get("name")
    if make:
        out["make"] = clean_text(make)
    model = clean_text(vehicle.get("model"))
    if model:
        out["model"] = model
    engine = vehicle.get("vehicleEngine") or {}
    if isinstance(engine, dict):
        eng_name = clean_text(engine.get("name"))
        if eng_name:
            out["engine"] = eng_name
        eng_fuel = normalize_fuel(engine.get("fuelType"))
        if eng_fuel:
            out["fuel_type"] = eng_fuel
    fuel = normalize_fuel(vehicle.get("fuelType") or product.get("fuelType"))
    if fuel:
        out["fuel_type"] = fuel
    body = normalize_body(vehicle.get("bodyType") or product.get("bodyType"))
    if body:
        out["body_type"] = body
    desc = vehicle.get("description") or product.get("description") or ""
    if isinstance(desc, list):
        desc = " ".join(str(x) for x in desc)
    drivetrain = _drivetrain_from_text(desc) or _drivetrain_from_text(html)
    if drivetrain:
        out["drivetrain"] = drivetrain
    # Price / mileage / stock from JSON-LD offers or page markup.
    offers = vehicle.get("offers") or product.get("offers")
    if isinstance(offers, list) and offers:
        offers = offers[0]
    if isinstance(offers, dict):
        price = parse_float(offers.get("price") or offers.get("lowPrice"))
        if price and price > 500:
            out["price"] = int(round(price))
    for key, pattern in (
        ("stock_number", r'"stockNumber"\s*:\s*"([^"]+)"'),
        ("mileage", r'"mileage"\s*:\s*"?(\d[\d,]*)'),
        ("exterior_color", r'"exteriorColor"\s*:\s*"([^"]+)"'),
        ("interior_color", r'"interiorColor"\s*:\s*"([^"]+)"'),
    ):
        m = re.search(pattern, html, re.I)
        if m:
            val = clean_text(m.group(1))
            if val:
                out[key] = parse_int(val) if key == "mileage" else val
    if "price" not in out:
        m = re.search(r'"advertisedPrice"\s*:\s*([\d.]+)', html)
        if m:
            val = parse_float(m.group(1))
            if val and val > 500:
                out["price"] = int(round(val))
    # Stock number in visible text as a last resort.
    if "stock_number" not in out:
        m = re.search(r'Stock\s*(?:#|Number)?\s*[:\-]?\s*([A-Z0-9\-]{3,20})', html, re.I)
        if m:
            out["stock_number"] = m.group(1)
    return out


def split_marketing_name(marketing_name: Any, brand: Any = None) -> Tuple[Optional[str], Optional[str]]:
    """Return (model, trim) from DealerOn's marketingName/marketingSeries."""
    text = clean_text(marketing_name)
    if not text:
        return None, None
    brand_s = clean_text(brand)
    tokens = text.split()
    if brand_s and tokens and tokens[0].lower() == brand_s.lower():
        tokens = tokens[1:]
    if not tokens:
        return text, None
    # Keep multi-word model names together.
    multi = {
        "grand highlander", "corolla cross", "santa fe", "santa cruz",
        "land cruiser", "range rover", "range rover sport", "range rover velar",
        "range rover evoque", "grand cherokee", "grand wagoneer", "crown signia",
        "c-hr", "cr-v", "hr-v", "mx-5", "cx-5", "cx-30", "cx-50", "cx-70",
        "cx-90", "f-150", "f-250", "f-350", "e-tron", "id.4", "id. buzz",
        "corolla hatchback", "corolla cross", "grand highlander",
        "4 series", "5 series", "3 series", "2 series", "7 series", "8 series",
        "glc", "gle", "gls", "gla", "glb",
    }
    low = " ".join(t.lower() for t in tokens)
    for m in sorted(multi, key=len, reverse=True):
        if low.startswith(m + " ") or low == m:
            n = len(m.split())
            model = " ".join(tokens[:n])
            trim = " ".join(tokens[n:]) or None
            return model, trim
    # Single-word model, except two-word trims that are part of the model.
    model = tokens[0]
    trim = " ".join(tokens[1:]) or None
    return model, trim


# ---------------------------------------------------------------------------
# DealerOn Cosmos ("Wasabi") showroom template
# ---------------------------------------------------------------------------

def parse_cosmos_config(html: str) -> Optional[Dict[str, Any]]:
    """Find DealerId/PageId for DealerOn's client-rendered Cosmos SRP."""
    if not html:
        return None
    m = re.search(r'<script[^>]*id="dealeron_tagging_data"[^>]*>(.*?)</script>', html, re.S | re.I)
    data: Dict[str, Any] = {}
    if m:
        try:
            parsed = json.loads(m.group(1).strip())
            if isinstance(parsed, dict):
                data = parsed
        except Exception:
            data = {}
    dealer_id = data.get("dealerId") or data.get("DealerId")
    page_id = data.get("pageId") or data.get("PageId")
    if not dealer_id:
        m2 = re.search(r'/api/vhcliaa/config/get-all-toggles/(\d+)', html)
        if m2:
            dealer_id = m2.group(1)
    if not page_id:
        m2 = re.search(r'"PageId"\s*:\s*"?(\d+)', html)
        if m2:
            page_id = m2.group(1)
    is_cosmos = bool(dealer_id and page_id) and (
        "cosmos/srp" in html.lower()
        or "searchresultspagewasabibundle" in html.lower()
        or "dlron-srp-model" in html.lower()
        or "pageIsSrp" in html
        or "srp-inventory" in html.lower()
    )
    if not is_cosmos:
        return None
    return {
        "dealer_id": str(dealer_id),
        "page_id": str(page_id),
        "item_count": parse_int(data.get("itemCount")),
        "vins": [normalize_vin(v) for v in (data.get("items") or []) if normalize_vin(v)],
    }


def _decode_price_library(encoded: Any) -> Dict[str, float]:
    out: Dict[str, float] = {}
    if not isinstance(encoded, str) or not encoded:
        return out
    try:
        text = base64.b64decode(encoded).decode("utf-8", "replace")
    except Exception:
        return out
    for part in text.split(";"):
        if ":" not in part:
            continue
        key, raw = part.split(":", 1)
        val = parse_float(raw)
        if val is not None and val > 0:
            out[key.strip()] = val
    return out


def _cosmos_price(vc: Dict[str, Any]) -> Optional[int]:
    prices = _decode_price_library(vc.get("VehiclePriceLibrary"))
    for key in ("Internet Price", "Selling Price", "calc_INTERNET PRICE", "calc_FINAL PRICE", "MSRP"):
        if prices.get(key):
            return int(round(prices[key]))
    for key in ("VehicleInternetPrice", "TaggingPrice", "VehicleMsrp"):
        val = parse_float(vc.get(key))
        if val and val > 500:
            return int(round(val))
    return None


def _cosmos_drivetrain(vc: Dict[str, Any]) -> Optional[str]:
    raw = vc.get("VehicleDriveTrain")
    value = normalize_drivetrain(raw)
    if value:
        return value
    text = " ".join(
        str(vc.get(k) or "") for k in ("VehicleComments", "VehicleCommentsEncoded", "VehicleName")
    )
    m = re.search(r"\b(AWD|FWD|RWD|4WD|4x4|2WD)\b", text, re.I)
    if m:
        return normalize_drivetrain(m.group(1))
    if re.search(r"\bawd\b|all[- ]wheel", text, re.I):
        return "AWD"
    return None


def parse_cosmos_card(vc: Dict[str, Any], base_url: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """Convert one Cosmos VehicleCard into the same item shape as old DealerOn."""
    if not isinstance(vc, dict):
        return None
    vin = normalize_vin(vc.get("VehicleVin"))
    if not vin:
        return None
    condition = str(vc.get("VehicleType") or vc.get("TaggingItemCondition") or "new").lower()
    year = parse_int(vc.get("VehicleYear") or vc.get("VehicleRuleAdjustedYear"))
    make = clean_text(vc.get("VehicleMake"))
    model = clean_text(vc.get("VehicleModel"))
    trim = clean_text(vc.get("VehicleTrim") or vc.get("VehicleRuleAdjustedTrim") or vc.get("TaggingItemType"))
    if not (year and make and model):
        name = clean_text(vc.get("VehicleName"))
        if name:
            m = re.match(r"^(20\d{2})\s+([^\s]+)\s+(.+)$", name)
            if m:
                year = year or parse_int(m.group(1))
                make = make or m.group(2)
                rest = m.group(3).strip()
                if not model:
                    model = rest.split()[0]
                    trim = trim or " ".join(rest.split()[1:]) or None
    price = _cosmos_price(vc)
    if not price:
        return None
    vdp = clean_text(vc.get("VehicleDetailUrl"))
    if vdp and base_url:
        vdp = urljoin(base_url.rstrip("/") + "/", vdp)
    if not vdp:
        vdp = None
    vimg = vc.get("VehicleImageModel") or {}
    image = clean_text(vimg.get("VehiclePhotoSrc"))
    carousel = vimg.get("VehicleImageCarouselModel") or {}
    photo_list = []
    for p in carousel.get("PhotoList") or []:
        if isinstance(p, str):
            photo_list.append(urljoin(base_url.rstrip("/") + "/", p) if base_url else p)
    if base_url:
        if image:
            image = urljoin(base_url.rstrip("/") + "/", image)
        elif photo_list:
            image = photo_list[0]
    body = clean_text(vc.get("VehicleBodyType") or vc.get("VehicleBodyStyle"))
    fuel_raw = clean_text(vc.get("VehicleFuelType"))
    fuel = normalize_fuel(fuel_raw)
    if not fuel and fuel_raw and "hybrid" in fuel_raw.lower():
        fuel = "Plug-in Hybrid" if "plug" in fuel_raw.lower() else "Hybrid"
    features = vc.get("Features")
    if not isinstance(features, list):
        highlights = vc.get("VehicleHighlightsModel") or {}
        features = highlights.get("Highlights") if isinstance(highlights, dict) else []
    features = [clean_text(x) for x in (features or []) if clean_text(x)]
    return {
        "vin": vin,
        "year": year,
        "brand": make,
        "model": model,
        "trim": trim,
        "marketingSeries": model,
        "marketingName": f"{model} {trim}" if trim else model,
        "price": price,
        "advertisedPrice": price,
        "vdpHref": vdp,
        "imageHref": image,
        "salesClass": condition,
        "vehicleType": condition,
        "fuelType": fuel,
        "bodyType": body,
        "drivetrain": _cosmos_drivetrain(vc),
        "engine": clean_text(vc.get("VehicleEngine")),
        "transmission": clean_text(vc.get("VehicleTransmission")),
        "exteriorColor": clean_text(vc.get("ExteriorColorLabel") or vc.get("VehicleGenericColor")),
        "interiorColor": clean_text(vc.get("InteriorColorLabel")),
        "stockNumber": clean_text(vc.get("VehicleStockNumber")),
        "features": features,
        "photos": photo_list[:12],
        "source_method": "dealeron_cosmos_api",
    }


def parse_cosmos_response(data: Any, base_url: Optional[str] = None) -> Dict[str, Any]:
    """Parse the JSON returned by /api/vhcliaa/vehicle-pages/cosmos/srp/vehicles/..."""
    items: List[Dict[str, Any]] = []
    seen = set()
    paging: Dict[str, Any] = {}
    if not isinstance(data, dict):
        return {"items": items, "total": None, "total_pages": None, "paging": paging}
    paging = data.get("Paging") or {}
    pdm = paging.get("PaginationDataModel") if isinstance(paging, dict) else {}
    if isinstance(pdm, dict):
        total = parse_int(pdm.get("TotalCount"))
        total_pages = parse_int(pdm.get("TotalPages"))
        page_size = parse_int(pdm.get("PageSize"))
    else:
        total = total_pages = page_size = None
    for card in data.get("DisplayCards") or []:
        if not isinstance(card, dict):
            continue
        vc = card.get("VehicleCard")
        if not isinstance(vc, dict):
            continue
        item = parse_cosmos_card(vc, base_url)
        if item and item["vin"] not in seen:
            seen.add(item["vin"])
            items.append(item)
    return {
        "items": items,
        "total": total,
        "total_pages": total_pages,
        "page_size": page_size,
        "paging": paging,
    }
