"""Honest catalog of listing sources shown on the app's Data sources page.

Only ``status == "live"`` entries provide cars to the app.  Everything else is
listed so the user can see which sites were checked and why they are absent.
Blocked means a public page refused automated access or needed a login/key; we
never bypass those controls.
"""
from __future__ import annotations

from typing import Any, Dict, List

LIVE_SOURCES: List[Dict[str, Any]] = [
    {
        "id": "odohunt",
        "name": "OdoHunt",
        "url": "https://odohunt.com/developers",
        "used": True,
        "status": "live",
        "status_label": "Included",
        "coverage": "New vehicles only, from 15 US makes' franchise dealer inventory feeds. Used and certified pre-owned listings are dropped.",
        "note": "Public JSON feed, no key. The app uses the source's new-only filter and a strict check: delivery miles only, model year 2024 or newer, and a named showroom. Photos, features, engine data, and dealer phone come from the feed when present. Some listings have only city/state/ZIP, not a street address. Links go to the dealer or maker inventory page supplied by the feed.",
    },
    {
        "id": "autosxchange",
        "name": "AutosXchange",
        "url": "https://autos-xchange.com/developers",
        "used": True,
        "status": "live",
        "status_label": "Included",
        "coverage": "New inventory from franchise showrooms for makes that OdoHunt does not cover, sampled across price bands. Private sellers and used cars are dropped.",
        "note": "Public read-only MCP feed, no key. It uses the source's new-only filter. The feed omits the condition field, so a car is kept only when it is clearly new: a 2026 or 2027 model with 500 miles or fewer at a franchise showroom. The free tier limits calls (about 10 rows per call and 100 calls per day), so a pull covers a sample. Showroom website, address, and phone come from public dealer agent cards when present; photos, colors, engine, and features are often missing.",
    },
    {
        "id": "dealer_direct",
        "name": "DealerOn showroom inventory",
        "url": "https://www.dealeron.com/",
        "used": True,
        "status": "live",
        "status_label": "Included",
        "coverage": "Complete new inventory read directly from every DealerOn showroom: all /searchnew.aspx pages, with the exact dealer-hosted car page for each VIN.",
        "note": "Direct dealer sites, no key. Each DealerOn showroom publishes paginated new inventory and a direct /vehicledetailsvin.aspx?vin=<VIN> page. Toyota hybrid SUV specs (fuel, drivetrain, body) are verified from the dealer's own VDP. Blocked showrooms are recorded in the link audit and retried with alternate hosts, curl, and a real browser.",
    },
]

# Every line below matches a live check made while building the app
# (HTTP status or page result observed on 2026-12-27).
OTHER_SOURCES: List[Dict[str, Any]] = [
    {
        "id": "craigslist",
        "name": "Craigslist (SF Bay)",
        "url": "https://www.craigslist.org/about/help/searching",
        "used": False,
        "status": "not_used",
        "status_label": "Not used",
        "coverage": "Local classifieds with many private sellers.",
        "note": "Removed. The app now keeps only new cars from named showrooms, and most Craigslist posts are private sellers or used cars.",
    },
    {
        "id": "cars_com",
        "name": "Cars.com",
        "url": "https://www.cars.com/",
        "used": False,
        "status": "blocked",
        "status_label": "Blocked",
        "coverage": "National dealer listing site.",
        "note": "Public search returned HTTP 403 (bot protection) and no keyless public listings feed was found. Left out; not bypassed.",
    },
    {
        "id": "cargurus",
        "name": "CarGurus",
        "url": "https://www.cargurus.com/",
        "used": False,
        "status": "blocked",
        "status_label": "Blocked",
        "coverage": "National dealer listing site with local inventory.",
        "note": "Direct requests returned HTTP 406 or 403 (bot protection). Left out; not bypassed.",
    },
    {
        "id": "edmunds",
        "name": "Edmunds",
        "url": "https://www.edmunds.com/",
        "used": False,
        "status": "blocked",
        "status_label": "Blocked",
        "coverage": "National dealer listing and research site.",
        "note": "Direct requests returned HTTP 403. Left out; not bypassed.",
    },
    {
        "id": "autotrader",
        "name": "Autotrader",
        "url": "https://www.autotrader.com/",
        "used": False,
        "status": "blocked",
        "status_label": "Blocked",
        "coverage": "National dealer listing site.",
        "note": "The local search URL returned an Autotrader 'page unavailable' placeholder and no public listings endpoint was verified. Left out.",
    },
    {
        "id": "carvana",
        "name": "Carvana",
        "url": "https://www.carvana.com/",
        "used": False,
        "status": "blocked",
        "status_label": "Blocked",
        "coverage": "Online used-car retailer with local delivery.",
        "note": "Direct requests hit an HTTP 403 browser challenge. Left out; not bypassed.",
    },
    {
        "id": "carmax",
        "name": "CarMax",
        "url": "https://www.carmax.com/",
        "used": False,
        "status": "blocked",
        "status_label": "Blocked",
        "coverage": "Used-car superstore chain.",
        "note": "Direct requests returned HTTP 403 Access Denied. Left out; not bypassed.",
    },
    {
        "id": "carfax",
        "name": "CARFAX Used Car Listings",
        "url": "https://www.carfax.com/",
        "used": False,
        "status": "blocked",
        "status_label": "Blocked",
        "coverage": "Used-car listing marketplace.",
        "note": "The local used-car search returned HTTP 403 and no public listings feed was verified. Left out.",
    },
    {
        "id": "truecar",
        "name": "TrueCar",
        "url": "https://www.truecar.com/",
        "used": False,
        "status": "blocked",
        "status_label": "Blocked",
        "coverage": "Dealer-priced new and used listings.",
        "note": "The local search page returned HTTP 403 Access Denied. Left out; not bypassed.",
    },
    {
        "id": "ebay_motors",
        "name": "eBay Motors",
        "url": "https://www.ebay.com/motors",
        "used": False,
        "status": "blocked",
        "status_label": "Blocked",
        "coverage": "Online vehicle marketplace.",
        "note": "Search requests returned HTTP 403. Left out; not bypassed.",
    },
    {
        "id": "facebook_marketplace",
        "name": "Facebook Marketplace",
        "url": "https://www.facebook.com/marketplace/",
        "used": False,
        "status": "blocked",
        "status_label": "Blocked",
        "coverage": "Local classifieds for vehicles.",
        "note": "Vehicle search requires a logged-in Facebook session (plain requests returned HTTP 400 / login wall). Never bypassed.",
    },
    {
        "id": "offerup",
        "name": "OfferUp",
        "url": "https://offerup.com/",
        "used": False,
        "status": "not_used",
        "status_label": "Not used",
        "coverage": "Local classifieds app.",
        "note": "The public search page loaded, but its results rarely list VIN, mileage, or trim, so it is left out rather than mix sparse records into comparisons.",
    },
    {
        "id": "carhandshake",
        "name": "Car Handshake",
        "url": "https://carhandshake.com/api",
        "used": False,
        "status": "not_used",
        "status_label": "Not used",
        "coverage": "Public vehicle search API with ZIP + radius.",
        "note": "The API answered, but returned zero listings within 100 miles of 94588 at check time, so it contributes nothing to the app.",
    },
]


def public_catalog() -> List[Dict[str, Any]]:
    """Return fresh copies of the full source list, live sources first."""
    out: List[Dict[str, Any]] = []
    for item in LIVE_SOURCES + OTHER_SOURCES:
        row = dict(item)
        row.setdefault("last_success_at", None)
        row.setdefault("listing_count", 0)
        out.append(row)
    return out
