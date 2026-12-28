"""SQLite persistence for cars, price history, watchlist and refresh metadata.

SQLite is Python's built-in ``sqlite3`` module (WAL mode).  The server opens a
new short-lived connection per request, while refreshes write in a single
transaction.
"""
from __future__ import annotations

import json
import os
import re
import sqlite3
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

try:
    from . import dedupe as _dedupe
    from .common import DATA_DIR, HOME_CITY, HOME_LAT, HOME_LON, HOME_STATE, HOME_ZIP, RADIUS_MILES, is_new_showroom_vehicle, is_showroom_listing, parse_iso
    from .source_catalog import public_catalog
except ImportError:  # pragma: no cover
    from dedupe import (  # type: ignore
        normalize_make,
        normalize_model,
        normalize_text,
        normalize_trim,
    )
    from common import DATA_DIR, HOME_CITY, HOME_LAT, HOME_LON, HOME_STATE, HOME_ZIP, RADIUS_MILES, is_new_showroom_vehicle, is_showroom_listing, parse_iso  # type: ignore
    from source_catalog import public_catalog  # type: ignore

DB_PATH = DATA_DIR / "cars.db"
DEFAULT_REFRESH_INTERVAL_MINUTES = int(os.environ.get("REFRESH_INTERVAL_MINUTES", "300") or 300)
_WRITE_LOCK = threading.RLock()

PLACEHOLDER_SELLERS = {
    "",
    "private seller",
    "craigslist seller",
    "craigslist dealer",
    "seller",
    "unknown",
}


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(dt: Optional[datetime]) -> Optional[str]:
    if dt is None:
        return None
    return dt.astimezone(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _connect(db_path: Optional[Path] = None) -> sqlite3.Connection:
    path = Path(db_path or DB_PATH)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=30, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA busy_timeout=15000")
    return conn


SCHEMA = """
CREATE TABLE IF NOT EXISTS cars (
    key TEXT PRIMARY KEY,
    active INTEGER NOT NULL DEFAULT 1,
    vin TEXT,
    year INTEGER,
    make TEXT,
    model TEXT,
    trim TEXT,
    price INTEGER,
    previous_price INTEGER,
    mileage INTEGER,
    condition TEXT,
    body_type TEXT,
    fuel_type TEXT,
    transmission TEXT,
    drivetrain TEXT,
    exterior_color TEXT,
    interior_color TEXT,
    dealer_name TEXT,
    seller_type TEXT,
    address TEXT,
    city TEXT,
    state TEXT,
    zip TEXT,
    distance_miles REAL,
    dealer_phone TEXT,
    url TEXT,
    photo_url TEXT,
    date_listed TEXT,
    last_seen TEXT,
    title_status TEXT,
    market_value INTEGER,
    deal_label TEXT,
    price_note TEXT,
    source TEXT,
    source_name TEXT,
    offer_count INTEGER NOT NULL DEFAULT 1,
    offer_count_raw INTEGER NOT NULL DEFAULT 1,
    other_offers_json TEXT NOT NULL DEFAULT '[]',
    sources_json TEXT NOT NULL DEFAULT '[]',
    price_change_json TEXT,
    price_change_source INTEGER NOT NULL DEFAULT 0,
    car_json TEXT NOT NULL,
    first_seen_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_cars_active_price ON cars(active, price);
CREATE INDEX IF NOT EXISTS idx_cars_vin ON cars(vin);

CREATE TABLE IF NOT EXISTS price_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    car_key TEXT NOT NULL,
    observed_at TEXT NOT NULL,
    price INTEGER NOT NULL,
    dealer_name TEXT,
    source TEXT,
    offer_count INTEGER,
    basis TEXT NOT NULL DEFAULT 'snapshot',
    UNIQUE(car_key, observed_at, basis)
);
CREATE INDEX IF NOT EXISTS idx_history_key_time ON price_history(car_key, observed_at);

CREATE TABLE IF NOT EXISTS watchlist (
    car_key TEXT PRIMARY KEY,
    added_at TEXT NOT NULL,
    added_price INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""


def init_db(db_path: Optional[Path] = None) -> None:
    with _WRITE_LOCK:
        conn = _connect(db_path)
        try:
            conn.executescript(SCHEMA)
        finally:
            conn.close()


def _db_path(db_path: Optional[Path] = None) -> Path:
    return Path(db_path or DB_PATH)


def get_meta_value(key: str, default: Any = None, db_path: Optional[Path] = None) -> Any:
    conn = _connect(db_path)
    try:
        row = conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        if not row:
            return default
        try:
            return json.loads(row["value"])
        except Exception:
            return row["value"]
    finally:
        conn.close()


def set_meta_value(key: str, value: Any, db_path: Optional[Path] = None) -> None:
    with _WRITE_LOCK:
        conn = _connect(db_path)
        try:
            conn.execute(
                "INSERT INTO meta(key, value) VALUES(?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, json.dumps(value, ensure_ascii=False)),
            )
        finally:
            conn.close()


def _parse_json(value: Any, default: Any) -> Any:
    if value is None or value == "":
        return default
    if isinstance(value, (dict, list)):
        return value
    try:
        return json.loads(value)
    except Exception:
        return default


def _serialize_row(row: sqlite3.Row) -> Dict[str, Any]:
    car = _parse_json(row["car_json"], {})
    if not isinstance(car, dict):
        car = {}
    car["key"] = row["key"]
    car["active"] = bool(row["active"])
    car["first_seen_at"] = row["first_seen_at"]
    car["price_change"] = _parse_json(row["price_change_json"], None)
    car["price_change_source"] = bool(row["price_change_source"])
    return car


def get_all_cars(
    include_inactive: bool = False,
    condition: Optional[str] = None,
    dealer_only: bool = False,
    db_path: Optional[Path] = None,
) -> List[Dict[str, Any]]:
    conn = _connect(db_path)
    try:
        sql = "SELECT * FROM cars"
        if not include_inactive:
            sql += " WHERE active = 1"
        sql += " ORDER BY price ASC, distance_miles ASC, key ASC"
        rows = conn.execute(sql).fetchall()
        cars = [_serialize_row(row) for row in rows]
        if condition:
            cars = [car for car in cars if car.get("condition") == condition]
        if dealer_only:
            cars = [car for car in cars if is_showroom_listing(car)]
        return cars
    finally:
        conn.close()


def get_car(key: str, include_inactive: bool = True, db_path: Optional[Path] = None) -> Optional[Dict[str, Any]]:
    conn = _connect(db_path)
    try:
        sql = "SELECT * FROM cars WHERE key = ?"
        if not include_inactive:
            sql += " AND active = 1"
        row = conn.execute(sql, (key,)).fetchone()
        return _serialize_row(row) if row else None
    finally:
        conn.close()


def get_history(key: str, db_path: Optional[Path] = None) -> List[Dict[str, Any]]:
    conn = _connect(db_path)
    try:
        rows = conn.execute(
            "SELECT observed_at, price, dealer_name, source, offer_count, basis "
            "FROM price_history WHERE car_key = ? ORDER BY observed_at ASC, id ASC",
            (key,),
        ).fetchall()
        return [
            {
                "observed_at": row["observed_at"],
                "price": int(row["price"]),
                "dealer_name": row["dealer_name"],
                "source": row["source"],
                "offer_count": row["offer_count"],
                "basis": row["basis"] or "snapshot",
            }
            for row in rows
        ]
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Watchlist
# ---------------------------------------------------------------------------


def _watchlist_item_from_conn(conn: sqlite3.Connection, wrow: sqlite3.Row) -> Dict[str, Any]:
    key = wrow["car_key"]
    crow = conn.execute("SELECT * FROM cars WHERE key = ?", (key,)).fetchone()
    car = _serialize_row(crow) if crow else None
    added_price = int(wrow["added_price"])
    current_price = int(car["price"]) if car and car.get("price") is not None else None
    change = None
    pct = None
    if current_price is not None and added_price:
        change = current_price - added_price
        pct = round((change / added_price) * 100.0, 1) if added_price else None
    hrows = conn.execute(
        "SELECT observed_at, price, dealer_name, source, offer_count, basis "
        "FROM price_history WHERE car_key = ? ORDER BY observed_at ASC, id ASC",
        (key,),
    ).fetchall()
    history = [
        {
            "observed_at": h["observed_at"],
            "price": int(h["price"]),
            "dealer_name": h["dealer_name"],
            "source": h["source"],
            "offer_count": h["offer_count"],
            "basis": h["basis"] or "snapshot",
        }
        for h in hrows
    ]
    return {
        "key": key,
        "car": car,
        "added_at": wrow["added_at"],
        "added_price": added_price,
        "current_price": current_price,
        "change_since_added": change,
        "change_pct_since_added": pct,
        "last_change": car.get("price_change") if car else None,
        "history": history,
    }


def get_watchlist(db_path: Optional[Path] = None) -> List[Dict[str, Any]]:
    init_db(db_path)
    conn = _connect(db_path)
    try:
        rows = conn.execute("SELECT car_key, added_at, added_price FROM watchlist ORDER BY added_at ASC").fetchall()
        items: List[Dict[str, Any]] = []
        for row in rows:
            item = _watchlist_item_from_conn(conn, row)
            car = item.get("car")
            # The app shows only active new cars from showrooms.
            if not isinstance(car, dict) or not car.get("active") or not is_new_showroom_vehicle(car):
                continue
            items.append(item)
        return items
    finally:
        conn.close()


def add_watchlist(key: str, db_path: Optional[Path] = None) -> Tuple[Dict[str, Any], bool]:
    """Add a car key to the watchlist. Returns (item, created)."""
    init_db(db_path)
    if not key or not isinstance(key, str):
        raise ValueError("A car key is required.")
    with _WRITE_LOCK:
        conn = _connect(db_path)
        try:
            crow = conn.execute("SELECT * FROM cars WHERE key = ?", (key,)).fetchone()
            if not crow:
                raise KeyError(key)
            car_obj = _serialize_row(crow)
            if not int(crow["active"] or 0) or not is_new_showroom_vehicle(car_obj):
                raise ValueError("Only active new cars from showrooms can be watched.")
            existing = conn.execute("SELECT car_key FROM watchlist WHERE car_key = ?", (key,)).fetchone()
            created = existing is None
            if created:
                conn.execute(
                    "INSERT INTO watchlist(car_key, added_at, added_price) VALUES(?, ?, ?)",
                    (key, _iso(_now()), int(crow["price"] or 0)),
                )
            wrow = conn.execute(
                "SELECT car_key, added_at, added_price FROM watchlist WHERE car_key = ?", (key,)
            ).fetchone()
            return _watchlist_item_from_conn(conn, wrow), created
        finally:
            conn.close()


def remove_watchlist(key: str, db_path: Optional[Path] = None) -> bool:
    init_db(db_path)
    if not key:
        return False
    with _WRITE_LOCK:
        conn = _connect(db_path)
        try:
            cur = conn.execute("DELETE FROM watchlist WHERE car_key = ?", (key,))
            return cur.rowcount > 0
        finally:
            conn.close()


# ---------------------------------------------------------------------------
# Refresh application
# ---------------------------------------------------------------------------


def _spec_values(car: Dict[str, Any]) -> Tuple[Any, str, str, str, Optional[int]]:
    year = car.get("year")
    try:
        year = int(year) if year is not None else None
    except Exception:
        year = None
    make = _dedupe.normalize_make(car.get("make"))
    model = _dedupe.normalize_model(car.get("model"))
    trim = _dedupe.normalize_trim(car.get("trim"))
    mileage = car.get("mileage")
    try:
        mileage = int(mileage) if mileage is not None else None
    except Exception:
        mileage = None
    return year, make, model, trim, mileage


def _car_vins(car: Dict[str, Any]) -> set:
    vins = set()
    if car.get("vin"):
        vins.add(car.get("vin"))
    for offer in car.get("other_offers") or []:
        if isinstance(offer, dict) and offer.get("vin"):
            vins.add(offer.get("vin"))
    return vins


def _find_rekeyed_car(old_car: Dict[str, Any], new_cars: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """Find a new-key version of an old watched car (e.g., a VIN was learned)."""
    old_vin = old_car.get("vin")
    if old_vin:
        # Follow that exact VIN even when it moved into another showroom offer
        # or into a spec-merged card whose top-level VIN differs.
        same_vin = [c for c in new_cars if old_vin in _car_vins(c)]
        return same_vin[0] if same_vin else None
    o_year, o_make, o_model, o_trim, o_miles = _spec_values(old_car)
    if not (o_year and o_make and o_model and o_trim) or o_miles is None:
        return None
    scored: List[Tuple[int, Dict[str, Any]]] = []
    for cand in new_cars:
        c_year, c_make, c_model, c_trim, c_miles = _spec_values(cand)
        if (c_year, c_make, c_model, c_trim) != (o_year, o_make, o_model, o_trim):
            continue
        if c_miles is None:
            continue
        gap = abs(c_miles - o_miles)
        tol = min(1500, max(250, 0.02 * max(c_miles, o_miles)))
        if gap <= tol:
            scored.append((gap, cand))
    if not scored:
        return None
    scored.sort(key=lambda item: item[0])
    if len(scored) > 1 and scored[0][0] == scored[1][0]:
        # Ambiguous unless both share the same VIN; refuse to guess.
        return None
    return scored[0][1]


def apply_refresh(
    cars: List[Dict[str, Any]],
    source_outcomes: Dict[str, Dict[str, Any]],
    refresh_ts: str,
    db_path: Optional[Path] = None,
) -> Dict[str, Any]:
    """Upsert canonical cars, save snapshots, reconcile watchlist, deactivate gone cars.

    Cars from a source whose refresh was partial or failed are never deactivated
    just because that source did not return them this time.
    """
    init_db(db_path)
    full_ok_sources = {
        sid
        for sid, outcome in (source_outcomes or {}).items()
        if isinstance(outcome, dict) and outcome.get("status") == "ok"
    }
    eligible_cars = [
        car
        for car in cars
        if isinstance(car, dict) and car.get("key") and is_new_showroom_vehicle(car)
    ]
    new_by_key = {car["key"]: car for car in eligible_cars}
    summary: Dict[str, Any] = {
        "new_count": 0,
        "updated_count": 0,
        "deactivated_count": 0,
        "kept_stale_count": 0,
        "watchlist_migrated": 0,
        "price_changes": 0,
    }
    with _WRITE_LOCK:
        conn = _connect(db_path)
        try:
            conn.execute("BEGIN IMMEDIATE")
            existing_rows = conn.execute("SELECT * FROM cars").fetchall()
            existing = {row["key"]: row for row in existing_rows}

            # 1) Reconcile watched cars whose key changed (no-VIN -> VIN etc.).
            wrows = conn.execute("SELECT car_key, added_at, added_price FROM watchlist ORDER BY added_at ASC").fetchall()
            for wrow in wrows:
                old_key = wrow["car_key"]
                if old_key in new_by_key:
                    continue
                old_row = existing.get(old_key)
                if not old_row:
                    continue
                old_car = _parse_json(old_row["car_json"], {})
                candidate = _find_rekeyed_car(old_car, eligible_cars)
                if not candidate:
                    continue
                new_key = candidate["key"]
                if new_key == old_key:
                    continue
                other_watch = conn.execute(
                    "SELECT car_key FROM watchlist WHERE car_key = ?", (new_key,)
                ).fetchone()
                if other_watch:
                    conn.execute("DELETE FROM watchlist WHERE car_key = ?", (old_key,))
                else:
                    conn.execute("UPDATE watchlist SET car_key = ? WHERE car_key = ?", (new_key, old_key))
                # Move saved snapshots to the new key where they do not collide.
                conn.execute("UPDATE OR IGNORE price_history SET car_key = ? WHERE car_key = ?", (new_key, old_key))
                conn.execute("DELETE FROM price_history WHERE car_key = ?", (old_key,))
                summary["watchlist_migrated"] += 1

            # 2) Upsert new cars and write a snapshot for each seen car.
            for key, car in new_by_key.items():
                old = existing.get(key)
                stored = dict(car)
                first_seen_at = old["first_seen_at"] if old is not None else refresh_ts
                old_price = int(old["price"]) if old is not None and old["price"] is not None else None
                new_price = int(car["price"])
                price_change: Optional[Dict[str, Any]] = None
                if old is not None:
                    if old_price is not None and old_price != new_price:
                        price_change = {
                            "direction": "down" if new_price < old_price else "up",
                            "amount": abs(new_price - old_price),
                            "previous_price": old_price,
                            "changed_at": refresh_ts,
                        }
                        summary["price_changes"] += 1
                    else:
                        price_change = _parse_json(old["price_change_json"], None)
                prev_price = car.get("previous_price")
                price_change_source = bool(prev_price is not None and prev_price != new_price)
                stored["first_seen_at"] = first_seen_at
                stored["price_change"] = price_change
                stored["price_change_source"] = price_change_source
                stored["active"] = True

                other_offers = car.get("other_offers") or []
                sources = car.get("sources") or []
                conn.execute(
                    """
                    INSERT INTO cars (
                        key, active, vin, year, make, model, trim, price, previous_price,
                        mileage, condition, body_type, fuel_type, transmission, drivetrain,
                        exterior_color, interior_color, dealer_name, seller_type, address,
                        city, state, zip, distance_miles, dealer_phone, url, photo_url,
                        date_listed, last_seen, title_status, market_value, deal_label,
                        price_note, source, source_name, offer_count, offer_count_raw,
                        other_offers_json, sources_json, price_change_json,
                        price_change_source, car_json, first_seen_at, updated_at
                    ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                    ON CONFLICT(key) DO UPDATE SET
                        active=1, vin=excluded.vin, year=excluded.year, make=excluded.make,
                        model=excluded.model, trim=excluded.trim, price=excluded.price,
                        previous_price=excluded.previous_price, mileage=excluded.mileage,
                        condition=excluded.condition, body_type=excluded.body_type,
                        fuel_type=excluded.fuel_type, transmission=excluded.transmission,
                        drivetrain=excluded.drivetrain, exterior_color=excluded.exterior_color,
                        interior_color=excluded.interior_color, dealer_name=excluded.dealer_name,
                        seller_type=excluded.seller_type, address=excluded.address, city=excluded.city,
                        state=excluded.state, zip=excluded.zip, distance_miles=excluded.distance_miles,
                        dealer_phone=excluded.dealer_phone, url=excluded.url, photo_url=excluded.photo_url,
                        date_listed=excluded.date_listed, last_seen=excluded.last_seen,
                        title_status=excluded.title_status, market_value=excluded.market_value,
                        deal_label=excluded.deal_label, price_note=excluded.price_note,
                        source=excluded.source, source_name=excluded.source_name,
                        offer_count=excluded.offer_count, offer_count_raw=excluded.offer_count_raw,
                        other_offers_json=excluded.other_offers_json, sources_json=excluded.sources_json,
                        price_change_json=excluded.price_change_json,
                        price_change_source=excluded.price_change_source,
                        car_json=excluded.car_json, first_seen_at=excluded.first_seen_at,
                        updated_at=excluded.updated_at
                    """,
                    (
                        key,
                        1,
                        stored.get("vin"),
                        stored.get("year"),
                        stored.get("make"),
                        stored.get("model"),
                        stored.get("trim"),
                        new_price,
                        stored.get("previous_price"),
                        stored.get("mileage"),
                        stored.get("condition"),
                        stored.get("body_type"),
                        stored.get("fuel_type"),
                        stored.get("transmission"),
                        stored.get("drivetrain"),
                        stored.get("exterior_color"),
                        stored.get("interior_color"),
                        stored.get("dealer_name"),
                        stored.get("seller_type"),
                        stored.get("address"),
                        stored.get("city"),
                        stored.get("state"),
                        stored.get("zip"),
                        stored.get("distance_miles"),
                        stored.get("dealer_phone"),
                        stored.get("url"),
                        stored.get("photo_url"),
                        stored.get("date_listed"),
                        stored.get("last_seen"),
                        stored.get("title_status"),
                        stored.get("market_value"),
                        stored.get("deal_label"),
                        stored.get("price_note"),
                        stored.get("source"),
                        stored.get("source_name"),
                        int(stored.get("offer_count") or 1),
                        int(stored.get("offer_count_raw") or 1),
                        json.dumps(other_offers, ensure_ascii=False),
                        json.dumps(sources, ensure_ascii=False),
                        json.dumps(price_change, ensure_ascii=False) if price_change else None,
                        1 if price_change_source else 0,
                        json.dumps(stored, ensure_ascii=False),
                        first_seen_at,
                        refresh_ts,
                    ),
                )
                conn.execute(
                    "INSERT OR IGNORE INTO price_history(car_key, observed_at, price, dealer_name, source, offer_count, basis) "
                    "VALUES (?, ?, ?, ?, ?, ?, 'snapshot')",
                    (
                        key,
                        refresh_ts,
                        new_price,
                        stored.get("dealer_name"),
                        stored.get("source"),
                        int(stored.get("offer_count") or 1),
                    ),
                )
                if old is None:
                    summary["new_count"] += 1
                else:
                    summary["updated_count"] += 1

            # 3) Deactivate cars that disappeared, but only when every source
            #    that listed them completed a full, OK pull this time.
            for key, old in existing.items():
                if key in new_by_key or int(old["active"] or 0) == 0:
                    continue
                old_sources = set(_parse_json(old["sources_json"], []) or [])
                if not old_sources:
                    summary["kept_stale_count"] += 1
                    continue
                if old_sources.issubset(full_ok_sources):
                    conn.execute("UPDATE cars SET active = 0, updated_at = ? WHERE key = ?", (refresh_ts, key))
                    summary["deactivated_count"] += 1
                else:
                    summary["kept_stale_count"] += 1

            # 4) Final gate: deactivate any active used, CPO, private-seller,
            #    Craigslist, or unnamed-showroom row, even from a partial source.
            cleanup_rows = conn.execute("SELECT key, car_json FROM cars WHERE active = 1").fetchall()
            for row in cleanup_rows:
                car_obj = _parse_json(row["car_json"], {})
                if not isinstance(car_obj, dict) or not is_new_showroom_vehicle(car_obj):
                    conn.execute(
                        "UPDATE cars SET active = 0, updated_at = ? WHERE key = ?",
                        (refresh_ts, row["key"]),
                    )
                    summary["deactivated_count"] += 1

            conn.execute("COMMIT")
            # AX omits the condition field for its clearly-new cars, so every
            # row still active after the final gate is eligible.  Count those.
            active_rows = conn.execute("SELECT car_json FROM cars WHERE active = 1").fetchall()
            summary["total_active"] = sum(
                1
                for row in active_rows
                if isinstance(_parse_json(row["car_json"], {}), dict)
                and is_new_showroom_vehicle(_parse_json(row["car_json"], {}))
            )
            return summary
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except Exception:
                pass
            raise
        finally:
            conn.close()


# ---------------------------------------------------------------------------
# Meta / summary
# ---------------------------------------------------------------------------


def _default_refresh_state() -> Dict[str, Any]:
    return {
        "running": False,
        "phase": "idle",
        "message": "No refresh has run yet.",
        "started_at": None,
        "finished_at": None,
        "sources": [],
    }


def get_last_refresh(db_path: Optional[Path] = None) -> Dict[str, Any]:
    state = get_meta_value("last_refresh", None, db_path=db_path)
    if isinstance(state, dict):
        out = _default_refresh_state()
        out.update(state)
        out["running"] = False
        return out
    return _default_refresh_state()


def get_last_updated(db_path: Optional[Path] = None) -> Optional[str]:
    value = get_meta_value("last_updated", None, db_path=db_path)
    return value if isinstance(value, str) and value else None


def get_last_checked(db_path: Optional[Path] = None) -> Optional[str]:
    value = get_meta_value("last_checked", None, db_path=db_path)
    if isinstance(value, str) and value:
        return value
    return get_last_updated(db_path=db_path)


def compute_meta(
    refresh_interval_minutes: int = DEFAULT_REFRESH_INTERVAL_MINUTES,
    next_refresh_at: Optional[str] = None,
    live_refresh: Optional[Dict[str, Any]] = None,
    db_path: Optional[Path] = None,
) -> Dict[str, Any]:
    init_db(db_path)
    conn = _connect(db_path)
    try:
        raw_rows = conn.execute("SELECT * FROM cars WHERE active = 1").fetchall()
        rows: List[Tuple[sqlite3.Row, Dict[str, Any]]] = []
        for row in raw_rows:
            car_obj = _parse_json(row["car_json"], {})
            if isinstance(car_obj, dict) and is_new_showroom_vehicle(car_obj):
                rows.append((row, car_obj))
        car_count = len(rows)
        listing_count = 0
        multi_offer_count = 0
        price_drop_count = 0
        dealers = set()
        source_counts: Dict[str, int] = {}
        for row, car in rows:
            offer_count = int(car.get("offer_count") or 1)
            listing_count += offer_count
            if offer_count > 1:
                multi_offer_count += 1
            offer_rows = [{"dealer_name": car.get("dealer_name"), "seller_type": car.get("seller_type")}]
            offer_rows.extend(
                {"dealer_name": o.get("dealer_name"), "seller_type": o.get("seller_type")}
                for o in (car.get("other_offers") or [])
                if isinstance(o, dict)
            )
            for offer_row in offer_rows:
                dealer = str(offer_row.get("dealer_name") or "").strip()
                seller_type = str(offer_row.get("seller_type") or "").strip().lower()
                if dealer and dealer.lower() not in PLACEHOLDER_SELLERS and seller_type != "private":
                    dealers.add(dealer.lower())
            change = _parse_json(row["price_change_json"], None)
            direction_down = isinstance(change, dict) and change.get("direction") == "down"
            prev = car.get("previous_price")
            price = car.get("price")
            source_prev_down = prev is not None and price is not None and int(prev) > int(price)
            if direction_down or source_prev_down:
                price_drop_count += 1
            for sid in car.get("sources") or []:
                source_counts[str(sid)] = source_counts.get(str(sid), 0) + 1

        last_updated = get_meta_value("last_updated", None, db_path=db_path)
        last_checked = get_last_checked(db_path=db_path)
        source_stats = get_meta_value("source_stats", {}, db_path=db_path)
        if not isinstance(source_stats, dict):
            source_stats = {}
        last_refresh = get_last_refresh(db_path=db_path)
        if live_refresh:
            last_refresh = live_refresh

        sources = public_catalog()
        for src in sources:
            sid = src["id"]
            if src.get("status") == "live":
                stats = source_stats.get(sid) if isinstance(source_stats.get(sid), dict) else {}
                src["listing_count"] = int(source_counts.get(sid, 0))
                src["last_success_at"] = stats.get("last_success_at")
                if stats.get("last_message"):
                    src["last_message"] = stats.get("last_message")
                src["coverage"] = src.get("coverage", "")

        if not next_refresh_at and isinstance(last_checked, str):
            dt = parse_iso(last_checked)
            if dt is not None:
                next_refresh_at = _iso(dt + timedelta(minutes=int(refresh_interval_minutes)))

        return {
            "last_updated": last_updated,
            "last_checked": last_checked,
            "refresh_interval_minutes": int(refresh_interval_minutes),
            "next_refresh_at": next_refresh_at,
            "car_count": car_count,
            "listing_count": listing_count,
            "dealer_count": len(dealers),
            "multi_offer_count": multi_offer_count,
            "price_drop_count": price_drop_count,
            "refresh": last_refresh,
            "sources": sources,
            "location": {
                "zip": HOME_ZIP,
                "city": HOME_CITY,
                "state": HOME_STATE,
                "latitude": HOME_LAT,
                "longitude": HOME_LON,
                "radius_miles": RADIUS_MILES,
            },
        }
    finally:
        conn.close()


def get_source_stats(db_path: Optional[Path] = None) -> Dict[str, Any]:
    stats = get_meta_value("source_stats", {}, db_path=db_path)
    return stats if isinstance(stats, dict) else {}


def save_refresh_metadata(
    refresh_ts: str,
    refresh_state: Dict[str, Any],
    source_outcomes: Dict[str, Dict[str, Any]],
    mark_updated: bool = True,
    db_path: Optional[Path] = None,
) -> None:
    """Persist last_refresh and per-source stats; optionally advance last_updated."""
    with _WRITE_LOCK:
        conn = _connect(db_path)
        try:
            conn.execute("BEGIN IMMEDIATE")
            stats = _parse_json(
                (conn.execute("SELECT value FROM meta WHERE key = 'source_stats'").fetchone() or {"value": "{}"})["value"],
                {},
            )
            if not isinstance(stats, dict):
                stats = {}
            for sid, outcome in (source_outcomes or {}).items():
                if not isinstance(outcome, dict):
                    continue
                st = outcome.get("status") or "error"
                prev = stats.get(sid) if isinstance(stats.get(sid), dict) else {}
                entry = dict(prev)
                entry["last_attempt_at"] = refresh_ts
                entry["last_status"] = st
                entry["last_message"] = outcome.get("message") or ""
                entry["last_fetched"] = int(outcome.get("listings") or 0)
                if st in ("ok", "partial", "rate_limited") and int(outcome.get("listings") or 0) > 0:
                    entry["last_success_at"] = refresh_ts
                stats[sid] = entry
            rows = {
                "last_refresh": refresh_state,
                "source_stats": stats,
                # The last run time is stored for every attempt, including a
                # failed one.  last_updated only moves when a refresh succeeds.
                "last_checked": refresh_ts,
            }
            if mark_updated:
                rows["last_updated"] = refresh_ts
                rows["last_snapshot_at"] = refresh_ts
            for key, value in rows.items():
                conn.execute(
                    "INSERT INTO meta(key, value) VALUES(?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                    (key, json.dumps(value, ensure_ascii=False)),
                )
            conn.execute("COMMIT")
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except Exception:
                pass
            raise
        finally:
            conn.close()
