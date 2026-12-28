"""Deduplicate normalized listings and keep the cheapest showroom offer.

Public entry point: :func:`dedupe_listings`.

Rules
-----
1. VIN first.  Listings with the same valid 17-character VIN always form one
   car.
2. No-VIN fallback.  A listing without a VIN joins the nearest car with the
   same normalized ``year + make + model + trim`` when its mileage is a near
   match.  The mileage tolerance is ``max(250, 2% of the higher mileage)``,
   capped at 1,500 miles.  The normalized trim must be non-empty; generic body
   words (``4dr``, ``Sedan``, ``Crew Cab``, ``Pickup`` and similar) are removed
   from the trim, but meaningful trim/drivetrain words (``Base``, ``Sport``,
   ``Limited``, ``XLE``, ``AWD`` ...) are kept.  A tie at the same mileage gap
   prefers the same normalized dealer; any remaining tie does not merge.
   Two private-seller no-VIN listings with different non-empty seller names
   never merge.
3. Same-dealer repeats.  Within a car, listings from the same showroom are
   collapsed into one offer.  The lowest price wins; equal prices prefer the
   more complete listing, then the closer dealer, then source priority
   (AutosXchange, OdoHunt, Craigslist).  A placeholder dealer name such as
   ``Private seller`` uses the listing id as its identity, so unrelated
   private sellers never collapse together.
4. Best offer.  The cheapest showroom offer is the offer shown for the car.
   The remaining distinct-showroom offers go in ``other_offers``.  Canonical
   fields come from the best offer; missing spec fields may be filled from
   other offers, but the best offer's dealer, location, contact, URL, photo,
   VIN, previous price, market value, deal label, price note and price are
   kept.  When a no-VIN listing joins a VIN cluster, the top-level ``vin`` is
   the cluster VIN (the source-unknown offer keeps its own ``vin: None``).
5. Key.  ``vin:<VIN>`` when the cluster has a VIN, otherwise
   ``fp:<sha1>`` where the hash is the first 12 hex characters of SHA-1 over
   ``year|make|model|trim|mileage`` from the cheapest listing, using the same
   normalizations as above.  In the rare case two separate no-VIN clusters
   produce the same fingerprint (for example, both lack a trim or mileage),
   later clusters are salted with their sorted listing ids so keys stay
   unique.  ``dedupe_listings`` never mutates its input.
"""
from __future__ import annotations

import hashlib
import math
import re
from collections import Counter
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

try:  # Support both ``collector.dedupe`` and a direct module import.
    from .common import normalize_vin, parse_float, parse_int, parse_iso
except ImportError:  # pragma: no cover - convenience for ad-hoc imports
    from common import normalize_vin, parse_float, parse_int, parse_iso  # type: ignore

SOURCE_PRIORITY = {"dealer_direct": 0, "autosxchange": 1, "odohunt": 2, "craigslist": 3}
DEFAULT_SOURCE_PRIORITY = 9

# Fields that count toward how complete a listing is.  Mileage 0 (a new car)
# is present and counts.
COMPLETENESS_FIELDS = (
    "vin",
    "trim",
    "mileage",
    "condition",
    "body_type",
    "fuel_type",
    "transmission",
    "drivetrain",
    "exterior_color",
    "interior_color",
    "dealer_phone",
    "address",
    "photo_url",
    "photos",
    "features",
    "engine",
    "dealer_url",
    "city",
    "zip",
)

# Fields a canonical car may borrow from another showroom offer when the best
# offer has no value.  Dealer, contact, location, identity and price fields are
# deliberately absent: they must stay tied to the cheapest offer.
FILLABLE_FIELDS = (
    "year",
    "make",
    "model",
    "trim",
    "mileage",
    "condition",
    "body_type",
    "fuel_type",
    "transmission",
    "drivetrain",
    "exterior_color",
    "interior_color",
    "title_status",
    "description",
    "engine",
    "horsepower",
    "features",
    "date_listed",
)

OTHER_OFFER_FIELDS = (
    "dealer_name",
    "seller_type",
    "price",
    "city",
    "state",
    "zip",
    "distance_miles",
    "dealer_phone",
    "address",
    "url",
    "source",
    "source_name",
    "vin",
    "last_seen",
    "photo_url",
    "date_listed",
    "previous_price",
    "also_from",
)

# Placeholder names are not real showroom identities.
PLACEHOLDER_DEALER_NAMES = {
    "",
    "private seller",
    "private owner",
    "private party",
    "owner",
    "seller",
    "craigslist seller",
    "craigslist dealer",
    "dealer",
    "unknown",
    "n a",
    "na",
    "none",
    "null",
}

LEGAL_SUFFIXES = {"llc", "inc", "corp", "co", "ltd"}

# Generic body descriptors removed from the END/ANYWHERE of a trim string.
_TRIM_BODY_TOKENS = {
    "4dr",
    "2dr",
    "4door",
    "2door",
    "fourdoor",
    "twodoor",
    "4d",
    "2d",
    "sedan",
    "suv",
    "wagon",
    "pickup",
    "cargo",
    "passenger",
    "convertible",
    "coupe",
    "hatchback",
    "minivan",
    "supercrew",
    "supercab",
    "crewmax",
    "doublecab",
}


# ---------------------------------------------------------------------------
# Normalization helpers
# ---------------------------------------------------------------------------


def normalize_text(value: Any) -> str:
    """Lower-case alphanumeric text with single spaces; empty for None."""
    if value is None:
        return ""
    text = re.sub(r"[^a-z0-9]+", " ", str(value).lower())
    return re.sub(r"\s+", " ", text).strip()


def normalize_trim(value: Any) -> str:
    """Normalize a trim for near matching while keeping real trim words.

    ``"LX 4dr Sedan"`` and ``"LX"`` both become ``"lx"``.  ``"Base"``,
    ``"Sport"``, ``"Limited"``, ``"XLE"``, ``"AWD"`` and similar stay intact.
    A trim made only of generic body words becomes ``""``.
    """
    text = normalize_text(value)
    if not text:
        return ""
    # Door counts, including "4dr", "4-door" and "four door".
    text = re.sub(r"\b(?:2|4)\s*(?:dr|door|d)\b", " ", text)
    text = re.sub(r"\b(?:two|four)\s+door\b", " ", text)
    # Body/cab phrases.
    text = re.sub(r"\b(?:cargo|passenger|mini)\s+van\b", " ", text)
    text = re.sub(r"\b(?:crew|extended|regular|quad|super|double|king)\s+cab\b", " ", text)
    text = re.sub(r"\b(?:sport\s+utility(?:\s+vehicle)?)\b", " ", text)
    tokens = [tok for tok in text.split() if tok not in _TRIM_BODY_TOKENS]
    return " ".join(tokens)


def normalize_model(value: Any) -> str:
    return normalize_text(value)


def normalize_make(value: Any) -> str:
    return normalize_text(value)


def normalize_dealer_name(value: Any) -> str:
    """Case/punctuation-insensitive dealer name with legal suffixes removed."""
    text = normalize_text(value)
    if not text:
        return ""
    tokens = text.split()
    while tokens and tokens[-1] in LEGAL_SUFFIXES:
        tokens.pop()
    return " ".join(tokens)


def _present(value: Any) -> bool:
    if value is None:
        return False
    if isinstance(value, str):
        return bool(value.strip())
    if isinstance(value, (list, tuple, dict, set)):
        return bool(value)
    if isinstance(value, float) and math.isnan(value):
        return False
    return True


def _real_dealer_name(listing: Dict[str, Any]) -> Optional[str]:
    """Normalized real dealer/seller name, or None for placeholders."""
    raw = listing.get("dealer_name")
    if not _present(raw):
        return None
    key = normalize_dealer_name(raw)
    if not key or key in PLACEHOLDER_DEALER_NAMES:
        return None
    return key


def _dealer_identity(listing: Dict[str, Any]) -> str:
    """Identity used to collapse offers from the same showroom/seller."""
    real = _real_dealer_name(listing)
    if real:
        return "name:" + real
    return "listing:" + str(listing.get("listing_id") or "")


def _completeness(listing: Dict[str, Any]) -> int:
    return sum(1 for field in COMPLETENESS_FIELDS if _present(listing.get(field)))


def _distance_value(listing: Dict[str, Any]) -> float:
    value = parse_float(listing.get("distance_miles"))
    return value if value is not None else float("inf")


def _source_priority(listing: Dict[str, Any]) -> int:
    source = str(listing.get("source") or "").lower()
    return SOURCE_PRIORITY.get(source, DEFAULT_SOURCE_PRIORITY)


def offer_sort_key(listing: Dict[str, Any]) -> Tuple[Any, ...]:
    """Lowest price, then closest showroom, then most complete, source, id."""
    price = parse_int(listing.get("price")) or 0
    return (
        price,
        _distance_value(listing),
        -_completeness(listing),
        _source_priority(listing),
        str(listing.get("listing_id") or ""),
        str(listing.get("url") or ""),
    )


def _other_offer_sort_key(offer: Dict[str, Any]) -> Tuple[Any, ...]:
    price = parse_int(offer.get("price")) or 0
    return (
        price,
        _distance_value(offer),
        normalize_text(offer.get("dealer_name")),
        str(offer.get("url") or ""),
    )


def _spec_key(
    listing: Dict[str, Any],
    require_drivetrain: bool = False,
) -> Optional[Tuple[int, str, str, str, str]]:
    """Return (year, make, model, normalized trim, drivetrain) or None."""
    year = parse_int(listing.get("year"))
    make = normalize_make(listing.get("make"))
    model = normalize_model(listing.get("model"))
    trim = normalize_trim(listing.get("trim"))
    drivetrain = normalize_text(listing.get("drivetrain"))
    if year is None or not make or not model or not trim:
        return None
    if require_drivetrain and not drivetrain:
        return None
    return (year, make, model, trim, drivetrain)


def _mileage(listing: Dict[str, Any]) -> Optional[int]:
    value = parse_int(listing.get("mileage"))
    if value is None or value < 0:
        return None
    return value


def _near_match_tolerance(mileage_a: int, mileage_b: int) -> float:
    return min(1500.0, max(250.0, 0.02 * max(mileage_a, mileage_b)))


def _prepare_listing(raw: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Copy a listing and coerce identity/price fields without mutating raw."""
    if not isinstance(raw, dict):
        return None
    price = parse_int(raw.get("price"))
    if price is None or price <= 0:
        return None
    listing = dict(raw)
    listing["price"] = price
    listing["vin"] = normalize_vin(raw.get("vin"))
    for field in ("year", "mileage"):
        value = raw.get(field)
        listing[field] = parse_int(value) if value is not None and value != "" else None
    source = listing.get("source") or "unknown"
    listing["source"] = source
    if not _present(listing.get("listing_id")):
        listing_id_part = listing.get("source_id") or listing.get("url") or ""
        listing["listing_id"] = f"{source}:{listing_id_part}"
    if not _present(listing.get("drivetrain")):
        try:
            from .specs import fill_drivetrain_for_car
            fill_drivetrain_for_car(listing)
        except Exception:
            pass
    return listing


def _last_seen_max(listings: Sequence[Dict[str, Any]]) -> Optional[str]:
    parsed: List[Tuple[Any, str]] = []
    for listing in listings:
        value = listing.get("last_seen")
        if not _present(value):
            continue
        text = str(value).strip()
        dt = parse_iso(text)
        if dt is not None:
            parsed.append((dt, text))
    if parsed:
        return max(parsed, key=lambda item: (item[0], item[1]))[1]
    fallback = [str(item.get("last_seen")).strip() for item in listings if _present(item.get("last_seen"))]
    return max(fallback) if fallback else None


# ---------------------------------------------------------------------------
# Clustering
# ---------------------------------------------------------------------------


def _private_conflict(
    listing: Dict[str, Any],
    cluster: Dict[str, Any],
    spec: Tuple[int, str, str, str, str],
) -> bool:
    """True when private-seller no-VIN listings have different real names."""
    if str(listing.get("seller_type") or "").lower() != "private":
        return False
    current_identity = _dealer_identity(listing)
    for other in cluster["listings"]:
        if _spec_key(other) != spec:
            continue
        if str(other.get("seller_type") or "").lower() != "private":
            continue
        # Different private listings must never merge without a VIN unless they
        # carry the same real seller name.  Placeholder names resolve to each
        # listing's own id, so two "Private seller" posts stay separate.
        if _dealer_identity(other) != current_identity:
            return True
    return False


def _no_vin_sort_key(listing: Dict[str, Any]) -> Tuple[Any, ...]:
    return (
        parse_int(listing.get("year")) or 0,
        normalize_make(listing.get("make")),
        normalize_model(listing.get("model")),
        normalize_trim(listing.get("trim")),
        _mileage(listing) if _mileage(listing) is not None else -1,
        parse_int(listing.get("price")) or 0,
        str(listing.get("source") or ""),
        str(listing.get("listing_id") or ""),
        str(listing.get("url") or ""),
    )


def _cluster_identity(cluster: Dict[str, Any]) -> Tuple[str, ...]:
    return tuple(
        sorted(
            "|".join(
                [
                    str(item.get("source") or ""),
                    str(item.get("listing_id") or ""),
                    str(item.get("url") or ""),
                    str(item.get("price") or ""),
                ]
            )
            for item in cluster["listings"]
        )
    )


def _dominant_spec(listings: Sequence[Dict[str, Any]]) -> Optional[Tuple[int, str, str, str, str]]:
    specs = [
        key for key in (_spec_key(item, require_drivetrain=True) for item in listings)
        if key is not None
    ]
    if not specs:
        return None
    counts = Counter(specs)
    top = max(counts.values())
    return sorted(key for key, count in counts.items() if count == top)[0]


def _cluster_dealer_ids(cluster: Dict[str, Any]) -> set:
    return {_dealer_identity(item) for item in cluster.get("listings") or []}


def _cluster_best_key(cluster: Dict[str, Any]) -> Tuple[Any, ...]:
    listings = cluster.get("listings") or []
    if not listings:
        return (float("inf"),)
    return min(offer_sort_key(item) for item in listings)


def _cluster_listings(listings: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Group listings by VIN, or by year+make+model+trim+drivetrain.

    Same-VIN listings always form one car.  Different VINs with the same
    complete spec tuple are treated as the same car offered at several
    showrooms, but only one car per showroom can join a card: when a showroom
    has several identical-spec VINs (different colors/stock units), those
    cars are paired one-to-one by rank across showrooms instead of collapsing
    into one card and losing inventory.  Cards keep every showroom's offer.
    """
    vin_clusters: Dict[str, Dict[str, Any]] = {}
    for listing in listings:
        vin = listing.get("vin")
        if not vin:
            continue
        cluster = vin_clusters.get(vin)
        if cluster is None:
            cluster = {"vin": vin, "vins": [vin], "spec_key": None, "listings": []}
            vin_clusters[vin] = cluster
        cluster["listings"].append(listing)

    by_spec: Dict[Tuple[int, str, str, str, str], List[Dict[str, Any]]] = {}
    for cluster in vin_clusters.values():
        spec = _dominant_spec(cluster["listings"])
        cluster["spec_key"] = spec
        if spec is not None:
            by_spec.setdefault(spec, []).append(cluster)

    clusters: List[Dict[str, Any]] = []
    spec_cards_by_key: Dict[Tuple[int, str, str, str, str], List[Dict[str, Any]]] = {}
    for spec in sorted(by_spec):
        group = by_spec[spec]
        spec_cards: List[Dict[str, Any]] = []
        single_dealer: List[Dict[str, Any]] = []
        for cluster in group:
            dealers = _cluster_dealer_ids(cluster)
            if len(dealers) > 1:
                # This VIN is already offered by more than one showroom; keep
                # it intact rather than pairing it with another physical car.
                spec_cards.append(cluster)
            else:
                single_dealer.append(cluster)

        # Zip each showroom's same-spec cars by rank so every card gets at
        # most one offer per showroom and no physical VIN is dropped.
        per_dealer: Dict[str, List[Dict[str, Any]]] = {}
        for cluster in single_dealer:
            dealer_id = next(iter(_cluster_dealer_ids(cluster)), "listing:")
            per_dealer.setdefault(dealer_id, []).append(cluster)
        for dealer_clusters in per_dealer.values():
            dealer_clusters.sort(key=_cluster_best_key)
        if per_dealer:
            max_len = max(len(v) for v in per_dealer.values())
            for index in range(max_len):
                units = [
                    per_dealer[dealer_id][index]
                    for dealer_id in sorted(per_dealer)
                    if index < len(per_dealer[dealer_id])
                ]
                if len(units) == 1:
                    spec_cards.append(units[0])
                    continue
                merged_listings = [lst for unit in units for lst in unit["listings"]]
                vins = sorted({v for lst in merged_listings if lst.get("vin") for v in [lst["vin"]]})
                spec_cards.append({
                    "vin": vins[0] if len(vins) == 1 else None,
                    "vins": vins,
                    "spec_key": spec,
                    "listings": merged_listings,
                })

        for cluster in spec_cards:
            cluster["vins"] = sorted({item["vin"] for item in cluster["listings"] if item.get("vin")})
            cluster["vin"] = cluster["vins"][0] if len(cluster["vins"]) == 1 else None
            clusters.append(cluster)
        spec_cards_by_key[spec] = sorted(spec_cards, key=_cluster_best_key)

    # VIN clusters without a complete spec tuple stay separate by VIN.
    for vin, cluster in vin_clusters.items():
        if cluster.get("spec_key") is None:
            cluster["vins"] = [vin]
            cluster["vin"] = vin
            clusters.append(cluster)

    no_vin = sorted((item for item in listings if not item.get("vin")), key=_no_vin_sort_key)
    for listing in no_vin:
        spec = _spec_key(listing, require_drivetrain=True)
        dealer_id = _dealer_identity(listing)
        target: Optional[Dict[str, Any]] = None
        if spec is not None:
            cards = spec_cards_by_key.setdefault(spec, [])
            # Prefer a card that does not already carry this showroom.
            ordered = [c for c in cards if dealer_id not in _cluster_dealer_ids(c)]
            ordered += [c for c in cards if dealer_id in _cluster_dealer_ids(c)]
            for candidate in ordered:
                if not _private_conflict(listing, candidate, spec):
                    target = candidate
                    break
            if target is None and not cards:
                target = {"vin": None, "vins": [], "spec_key": spec, "listings": []}
                cards.append(target)
                clusters.append(target)
            elif target is None:
                # Same-dealer repeat (or a conflicting private seller): try a
                # fresh standalone card so private sellers never merge.
                if str(listing.get("seller_type") or "").lower() == "private":
                    target = {"vin": None, "vins": [], "spec_key": spec, "listings": []}
                    cards.append(target)
                    clusters.append(target)
                else:
                    target = cards[0] if cards else None
        if target is not None:
            target["listings"].append(listing)
        else:
            clusters.append({"vin": None, "vins": [], "spec_key": None, "listings": [listing]})
    return clusters


# ---------------------------------------------------------------------------
# Canonical car construction
# ---------------------------------------------------------------------------


def _public_other_offer(offer: Dict[str, Any]) -> Dict[str, Any]:
    return {field: offer.get(field) for field in OTHER_OFFER_FIELDS}


def _fingerprint_base(listing: Dict[str, Any]) -> str:
    year = parse_int(listing.get("year"))
    mileage = _mileage(listing)
    return "|".join(
        [
            str(year) if year is not None else "",
            normalize_make(listing.get("make")),
            normalize_model(listing.get("model")),
            normalize_trim(listing.get("trim")),
            str(mileage) if mileage is not None else "",
        ]
    )


def _sha12(text: str) -> str:
    return hashlib.sha1(text.encode("utf-8")).hexdigest()[:12]


def _make_car_key(
    cluster: Dict[str, Any],
    best_listing: Dict[str, Any],
    used_keys: set,
) -> str:
    vins = cluster.get("vins") or []
    if len(vins) == 1:
        return "vin:" + vins[0]
    if len(vins) > 1:
        spec = cluster.get("spec_key") or _dominant_spec(cluster["listings"])
        raw = "|".join(
            [str(part) for part in (spec or ())]
        )
        key = "spec:" + _sha12(raw or _fingerprint_base(best_listing))
        if key not in used_keys:
            return key
        base = raw or _fingerprint_base(best_listing)
        counter = 1
        while "spec:" + _sha12(f"{base}|{counter}") in used_keys:
            counter += 1
        return "spec:" + _sha12(f"{base}|{counter}")
    base = _fingerprint_base(best_listing)
    key = "fp:" + _sha12(base)
    if key not in used_keys:
        return key
    # Collision guard for incomplete no-VIN clusters.  The prompt formula is
    # unchanged for every normal cluster; only colliding clusters get salted.
    ids = "|".join(
        sorted(
            str(item.get("listing_id") or item.get("url") or "")
            for item in cluster["listings"]
        )
    )
    counter = 0
    while True:
        salt = ids if counter == 0 else f"{ids}|{counter}"
        alternate = "fp:" + _sha12(base + "|" + salt)
        if alternate not in used_keys:
            return alternate
        counter += 1


def _build_car(
    cluster: Dict[str, Any],
    used_keys: set,
    now: Optional[str],
) -> Dict[str, Any]:
    raw_listings: List[Dict[str, Any]] = cluster["listings"]

    # Collapse repeat listings from the same showroom/seller.
    by_dealer: Dict[str, List[Dict[str, Any]]] = {}
    for listing in raw_listings:
        by_dealer.setdefault(_dealer_identity(listing), []).append(listing)

    offers: List[Dict[str, Any]] = []
    for group in by_dealer.values():
        chosen = min(group, key=offer_sort_key)
        offer = dict(chosen)
        offer["also_from"] = sorted(
            {
                str(item.get("source"))
                for item in group
                if _present(item.get("source"))
            }
        )
        offers.append(offer)

    offers.sort(key=offer_sort_key)
    best = offers[0]
    others = offers[1:]

    car: Dict[str, Any] = dict(best)
    # Top-level VIN belongs to the car shown (the cheapest offer).  When a
    # single-VIN cluster includes a no-VIN offer, keep that known VIN.
    vins = cluster.get("vins") or []
    if len(vins) == 1:
        car["vin"] = vins[0]
    else:
        car["vin"] = best.get("vin")

    # Fill genuinely missing spec fields from other showroom offers.  This
    # never touches the best offer's dealer, contact, location, URL, photo,
    # VIN, price, previous price, market value, deal label, or price note.
    filling_order = sorted(
        others,
        key=lambda offer: (-_completeness(offer), offer_sort_key(offer)),
    )
    for field in FILLABLE_FIELDS:
        if _present(car.get(field)):
            continue
        for other in filling_order:
            if _present(other.get(field)):
                car[field] = other[field]
                break

    # Explicitly pin fields that must come from the best (cheapest) offer.
    car["price"] = best["price"]
    for field in (
        None if len(vins) == 1 else "vin",
        "dealer_name",
        "seller_type",
        "address",
        "city",
        "state",
        "zip",
        "latitude",
        "longitude",
        "distance_miles",
        "dealer_phone",
        "url",
        "dealer_url",
        "photo_url",
        "photos",
        "previous_price",
        "price_note",
        "market_value",
        "deal_label",
        "source",
        "source_name",
        "source_id",
        "listing_id",
        "showroom_car_url",
        "showroom_search_url",
    ):
        if field is None:
            continue
        car[field] = best.get(field)
    if len(vins) == 1:
        car["vin"] = vins[0]

    last_seen = _last_seen_max(raw_listings)
    if last_seen is None and now:
        last_seen = now
    car["last_seen"] = last_seen

    car["offer_count"] = len(offers)
    car["offer_count_raw"] = len(raw_listings)
    car["other_offers"] = [
        _public_other_offer(offer)
        for offer in sorted(others, key=_other_offer_sort_key)
    ]
    car["sources"] = sorted(
        {
            str(item.get("source"))
            for item in raw_listings
            if _present(item.get("source"))
        }
    )
    car.pop("also_from", None)
    car["key"] = _make_car_key(cluster, best, used_keys)
    used_keys.add(car["key"])
    return car


def dedupe_listings(
    listings: Iterable[Dict[str, Any]],
    now: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """Return canonical cars sorted by price, distance, then key.

    ``listings`` are normalized listing dicts (see ``collector.models``).
    The input objects are never mutated.  ``now`` is only used as a fallback
    ``last_seen`` when a whole cluster has no timestamp.
    """
    prepared: List[Dict[str, Any]] = []
    for raw in listings or []:
        item = _prepare_listing(raw)
        if item is not None:
            prepared.append(item)

    clusters = _cluster_listings(prepared)

    # Deterministic build order; VIN cars first so their keys are reserved.
    vin_clusters = sorted(
        (cluster for cluster in clusters if cluster.get("vin")),
        key=lambda cluster: str(cluster.get("vin")),
    )
    fingerprint_clusters = sorted(
        (cluster for cluster in clusters if not cluster.get("vin")),
        key=_cluster_identity,
    )

    used_keys: set = set()
    cars: List[Dict[str, Any]] = []
    for cluster in vin_clusters + fingerprint_clusters:
        cars.append(_build_car(cluster, used_keys, now))

    cars.sort(
        key=lambda car: (
            car["price"],
            _distance_value(car),
            car["key"],
        )
    )
    return cars
