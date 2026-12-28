"""Shared record shapes for the Car Shopper 94588 collector.

Every source module returns a list of normalized listing dicts.  Extra keys are
allowed, but these keys are the contract consumed by dedupe.py and refresh.py.

Normalized listing
------------------
source            str   "odohunt" | "autosxchange" | "craigslist"
source_name       str   Human-readable source name
source_id         str   Stable id inside the source (VIN preferred)
url               str   Public listing URL on the source / dealer site
vin               str | None  Validated 17-character VIN
year              int | None
make              str | None
model             str | None
trim              str | None
price             int | None  Asking price in whole USD
previous_price    int | None  Source-reported previous price (real, never inferred)
price_note        str | None
mileage           int | None
condition         str | None  "new" | "used" | "cpo"
body_type         str | None
fuel_type         str | None
transmission      str | None
drivetrain        str | None
exterior_color    str | None
interior_color    str | None
dealer_name       str | None
seller_type       str | None  "dealer" | "private"
address           str | None
city              str | None
state             str | None  Two-letter state code, e.g. "CA"
zip               str | None  Five-digit ZIP
dealer_phone      str | None
latitude          float | None
longitude         float | None
distance_miles    float | None  Straight-line miles from Pleasanton, CA 94588
photo_url         str | None
date_listed       str | None  ISO date/time the source says the car was listed
last_seen         str | None  ISO timestamp when the source last checked it
title_status      str | None
market_value      int | None  Source-provided market estimate, if any
deal_label        str | None  Source-provided deal label, if any
description       str | None  Short listing description, if available

Canonical car (built by dedupe.py)
----------------------------------
key               str   "vin:<VIN>" when known, else "fp:<hash>"
vin               str | None
year, make, model, trim, price, mileage, condition, body_type, fuel_type,
transmission, drivetrain, exterior_color, interior_color,
dealer_name, seller_type, address, city, state, zip, distance_miles,
dealer_phone, url, photo_url, date_listed, last_seen, title_status,
market_value, deal_label, source, source_name, price_note
offer_count       int   Number of distinct showroom/seller offers
other_offers      list  Other offers sorted by price (same shape as offers,
                        without the full detail fields)
sources           list  Source ids that listed this car
offer_count_raw   int   Raw listing count before same-dealer collapse
"""
from __future__ import annotations

LISTING_FIELDS = (
    "source",
    "source_name",
    "source_id",
    "url",
    "vin",
    "year",
    "make",
    "model",
    "trim",
    "price",
    "previous_price",
    "price_note",
    "mileage",
    "condition",
    "body_type",
    "fuel_type",
    "transmission",
    "drivetrain",
    "exterior_color",
    "interior_color",
    "dealer_name",
    "seller_type",
    "address",
    "city",
    "state",
    "zip",
    "dealer_phone",
    "latitude",
    "longitude",
    "distance_miles",
    "photo_url",
    "date_listed",
    "last_seen",
    "title_status",
    "market_value",
    "deal_label",
    "description",
)

SOURCE_INFO = {
    "odohunt": {
        "name": "OdoHunt",
        "url": "https://odohunt.com/developers",
    },
    "autosxchange": {
        "name": "AutosXchange",
        "url": "https://autos-xchange.com/developers",
    },
    "dealer_direct": {
        "name": "DealerOn showroom inventory",
        "url": "https://www.dealeron.com/",
    },
    "craigslist": {
        "name": "Craigslist",
        "url": "https://www.craigslist.org/about/help/searching",
    },
}
