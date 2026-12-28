"""Run a full data refresh: collect real sources in parallel, dedupe, persist.

Used by the local server's background refresh job and by the command line:

    python3 -m collector.refresh
    python3 -m collector.refresh --source autosxchange --ax-calls 4
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional

try:
    from . import store
    from .common import RADIUS_MILES, is_new_showroom_vehicle, within_radius
    from .dedupe import dedupe_listings, normalize_dealer_name
    from .enrich import enrich_cars
    from .models import SOURCE_INFO
    from .sources_ax import collect_autosxchange
    from .sources_dealers import collect_dealer_direct
    from .sources_odo import collect_odohunt
except ImportError:  # pragma: no cover
    from collector import store  # type: ignore
    from collector.common import RADIUS_MILES, is_new_showroom_vehicle, within_radius  # type: ignore
    from collector.dedupe import dedupe_listings, normalize_dealer_name  # type: ignore
    from collector.enrich import enrich_cars  # type: ignore
    from collector.models import SOURCE_INFO  # type: ignore
    from collector.sources_ax import collect_autosxchange  # type: ignore
    from collector.sources_dealers import collect_dealer_direct  # type: ignore
    from collector.sources_odo import collect_odohunt  # type: ignore

# Craigslist is not collected: the app now keeps only new cars from showrooms.
SOURCE_ORDER = ("odohunt", "autosxchange", "dealer_direct")
COLLECTORS: Dict[str, Callable[..., List[Dict[str, Any]]]] = {
    "odohunt": collect_odohunt,
    "autosxchange": collect_autosxchange,
    "dealer_direct": collect_dealer_direct,
}

_log = logging.getLogger(__name__)


def refresh_timestamp() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _publish_static_safely(duration_seconds: Optional[float] = None) -> None:
    """Write the static data files after a refresh; never fail the refresh for it."""
    try:
        try:
            from .publish import publish_static
        except ImportError:  # pragma: no cover
            from collector.publish import publish_static  # type: ignore
        publish_static(refresh_seconds=duration_seconds)
    except Exception:
        _log.exception("Could not write the static data files")


def _drop_superseded_third_party(listings: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """For DealerOn showrooms, keep only VINs in the dealer's full new inventory.

    A successful DealerOn inventory pull is authoritative for that showroom, so
    an old aggregator row whose VIN is no longer on the dealer's new-car pages
    is stale (it cannot have an exact dealer-hosted car page).  Matching VINs
    from other sources stay as extra offers alongside the direct listing.
    """
    # Only treat a showroom as authoritative when its inventory pull was
    # complete (or near-complete); a partial pull must not delete valid rows.
    complete_sites: set = set()
    try:
        from .enrich import LINKS_CACHE_PATH  # type: ignore
        cache = json.loads(LINKS_CACHE_PATH.read_text(encoding="utf-8"))
    except Exception:
        cache = {}
    for entry in cache.values() if isinstance(cache, dict) else []:
        if not isinstance(entry, dict) or entry.get("source") != "direct_collector":
            continue
        if entry.get("status") != "ok" or entry.get("platform") != "dealeron":
            continue
        total = entry.get("total")
        fetched = int(entry.get("fetched") or len(entry.get("links") or {}))
        if total:
            try:
                if fetched < 0.95 * float(total):
                    continue
            except Exception:
                continue
        if entry.get("page_failures"):
            continue
        complete_sites.add(normalize_dealer_name(entry.get("dealer_name")) or "")
    direct_vins: Dict[str, set] = {}
    for item in listings:
        if item.get("source") != "dealer_direct" or not item.get("vin"):
            continue
        key = normalize_dealer_name(item.get("dealer_name"))
        if not key:
            continue
        # If we have no completeness metadata for any showroom, fall back to
        # trusting the direct pull; otherwise require a complete showroom.
        if complete_sites and key not in complete_sites:
            continue
        direct_vins.setdefault(key, set()).add(str(item.get("vin")).upper())
    if not direct_vins:
        return listings
    kept: List[Dict[str, Any]] = []
    for item in listings:
        if item.get("source") != "dealer_direct":
            key = normalize_dealer_name(item.get("dealer_name"))
            if key in direct_vins and str(item.get("vin") or "").upper() not in direct_vins[key]:
                continue
        kept.append(item)
    return kept


def _display_name(sid: str) -> str:
    return (SOURCE_INFO.get(sid) or {}).get("name", sid)


def _run_one(
    sid: str,
    progress_cb: Callable[[str], None],
    ax_calls: Optional[int],
) -> Dict[str, Any]:
    collector = COLLECTORS[sid]
    status: Dict[str, Any] = {}
    started = time.monotonic()
    listings: List[Dict[str, Any]] = []
    error: Optional[str] = None
    kwargs: Dict[str, Any] = {"progress": progress_cb, "status": status}
    if sid == "autosxchange" and ax_calls is not None:
        kwargs["max_calls"] = int(ax_calls)
    try:
        listings = collector(**kwargs) or []
    except Exception as exc:  # source failure is isolated
        error = f"{type(exc).__name__}: {exc}"
        _log.warning("%s collector failed: %s", sid, error)
        listings = []

    raw_listings = [item for item in listings if isinstance(item, dict)]
    # Defense in depth: keep only new showroom cars with a price in radius.
    listings = [
        item
        for item in raw_listings
        if item.get("price") and within_radius(item) and is_new_showroom_vehicle(item)
    ]

    msg = str(status.get("message") or "").strip()
    err_text = (error or "").lower()
    msg_low = msg.lower()
    if not listings:
        if status.get("empty_ok") and not error:
            final_status = "partial" if status.get("partial") else "ok"
            msg = msg or f"{_display_name(sid)} returned 0 new showroom cars inside 100 miles."
        elif error:
            if "limit" in err_text or "quota" in err_text or "429" in err_text:
                final_status = "rate_limited"
            else:
                final_status = "error"
            msg = error if not msg or error not in msg else msg
        else:
            final_status = "error"
            msg = msg or f"{_display_name(sid)} returned no new showroom cars inside 100 miles."
    elif error:
        final_status = "partial"
        msg = f"{msg} ({error})" if msg else error
    elif status.get("partial"):
        if "limit" in msg_low or "quota" in msg_low:
            final_status = "rate_limited"
        else:
            final_status = "partial"
    else:
        final_status = "ok"
    if not msg:
        msg = f"{len(listings)} new showroom cars within 100 miles."
    outcome = {
        "status": final_status,
        "listings": len(listings),
        "message": msg,
        "requests": int(status.get("requests") or 0),
        "partial": final_status in ("partial", "rate_limited"),
        "error": error,
        "seconds": round(time.monotonic() - started, 1),
    }
    return outcome, listings


def _source_state(sid: str, outcome: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    base = {
        "id": sid,
        "name": _display_name(sid),
        "status": "queued",
        "listings": 0,
        "message": "Waiting to start.",
        "requests": 0,
    }
    if outcome:
        base.update(
            {
                "status": outcome.get("status", "error"),
                "listings": int(outcome.get("listings") or 0),
                "message": outcome.get("message") or "",
                "requests": int(outcome.get("requests") or 0),
            }
        )
    return base


def run_refresh(
    on_update: Optional[Callable[[Dict[str, Any]], None]] = None,
    sources: Optional[List[str]] = None,
    ax_max_calls: Optional[int] = None,
    db_path: Optional[Any] = None,
) -> Dict[str, Any]:
    """Collect, dedupe and save live listings. Returns a summary dict.

    ``on_update`` receives progress snapshots: ``{phase, message, sources}``.
    The server wraps this to update its refresh state for UI polling.
    """
    selected = [s for s in (sources or list(SOURCE_ORDER)) if s in COLLECTORS]
    if not selected:
        selected = list(SOURCE_ORDER)
    # Make sure meta/source_stats tables exist when run from the command line.
    store.init_db(db_path=db_path)

    started_at = refresh_timestamp()
    status_lock = threading.Lock()
    outcomes: Dict[str, Dict[str, Any]] = {}
    runtime: Dict[str, Dict[str, Any]] = {sid: _source_state(sid) for sid in SOURCE_ORDER}

    def emit(phase: str, message: str) -> None:
        if not callable(on_update):
            return
        with status_lock:
            src_list = [dict(runtime[sid]) for sid in SOURCE_ORDER]
        try:
            on_update({"phase": phase, "message": message, "sources": src_list})
        except Exception:
            _log.debug("progress callback failed", exc_info=True)

    # Decide the AutosXchange call budget: a larger seed pull the first time,
    # then a smaller budget so scheduled refreshes stay under the free daily cap.
    if ax_max_calls is None:
        env_calls = os.environ.get("AX_MAX_CALLS")
        if env_calls:
            try:
                ax_max_calls = int(env_calls)
            except Exception:
                ax_max_calls = None
    if ax_max_calls is None and "autosxchange" in selected:
        stats = store.get_source_stats(db_path=db_path)
        ax_seen = bool((stats.get("autosxchange") or {}).get("last_attempt_at"))
        ax_max_calls = 20 if ax_seen else 28

    emit("collecting", f"Contacting {len(selected)} live source{'s' if len(selected) != 1 else ''} in parallel...")
    t0 = time.monotonic()

    def progress_for(sid: str) -> Callable[[str], None]:
        def cb(message: str) -> None:
            text = str(message or "").strip()
            if not text:
                return
            with status_lock:
                runtime[sid]["message"] = text
                runtime[sid]["status"] = "running"
            emit("collecting", text)
        return cb

    collected: Dict[str, List[Dict[str, Any]]] = {}
    with ThreadPoolExecutor(max_workers=min(3, max(1, len(selected))), thread_name_prefix="collect") as pool:
        future_map = {
            pool.submit(_run_one, sid, progress_for(sid), ax_max_calls if sid == "autosxchange" else None): sid
            for sid in selected
        }
        for fut in as_completed(future_map):
            sid = future_map[fut]
            try:
                outcome, items = fut.result()
            except Exception as exc:  # extremely defensive; _run_one catches
                outcome = {
                    "status": "error",
                    "listings": 0,
                    "message": f"{type(exc).__name__}: {exc}",
                    "requests": 0,
                    "partial": False,
                    "error": str(exc),
                    "seconds": 0.0,
                }
                items = []
            collected[sid] = items
            with status_lock:
                outcomes[sid] = outcome
                runtime[sid].update(_source_state(sid, outcome))
            done_count = len(outcomes)
            emit(
                "collecting",
                f"{_display_name(sid)} finished ({outcome.get('status')}, {int(outcome.get('listings') or 0):,} cars). "
                f"{done_count}/{len(selected)} sources complete.",
            )

    all_raw: List[Dict[str, Any]] = []
    for sid in selected:
        all_raw.extend(collected.get(sid, []))

    with status_lock:
        src_list = [dict(runtime[sid]) for sid in SOURCE_ORDER]

    if not all_raw:
        finished_at = refresh_timestamp()
        duration = round(time.monotonic() - t0, 1)
        error_state = {
            "running": False,
            "phase": "error",
            "message": "Refresh failed. No live source returned usable listings. Existing cars were kept.",
            "started_at": started_at,
            "finished_at": finished_at,
            "duration_seconds": duration,
            "sources": src_list,
        }
        try:
            store.save_refresh_metadata(
                finished_at,
                error_state,
                outcomes,
                mark_updated=False,
                db_path=db_path,
            )
        except Exception:
            _log.exception("Could not persist failed refresh metadata")
        _publish_static_safely(duration)
        emit("error", error_state["message"])
        return {"ok": False, "refresh": error_state, "summary": {}, "fetched": {s: 0 for s in selected}}

    raw_before = len(all_raw)
    all_raw = _drop_superseded_third_party(all_raw)
    dropped_stale = raw_before - len(all_raw)
    emit("deduping", f"Merging {len(all_raw):,} listings from {len(selected)} sources" + (f" ({dropped_stale:,} stale third-party rows at DealerOn showrooms dropped)" if dropped_stale else "") + "...")
    cars = dedupe_listings(all_raw, now=refresh_timestamp())
    # Rounding guard: output stays inside 100 miles and is a new showroom car.
    cars = [c for c in cars if c.get("price") and within_radius(c) and is_new_showroom_vehicle(c)]

    emit("enriching", "Checking public dealer pages for missing addresses, phones and real vehicle photos...")
    try:
        enrich_cars(cars, progress=lambda msg: emit("enriching", msg))
    except Exception:
        _log.exception("Enrichment failed; keeping collected data as-is")

    emit("saving", f"Saving {len(cars):,} cars and price snapshots...")
    refresh_ts = refresh_timestamp()
    summary = store.apply_refresh(cars, outcomes, refresh_ts, db_path=db_path)

    problems = [sid for sid in selected if outcomes[sid].get("status") != "ok"]
    phase = "partial" if problems else "done"
    total_active = int(summary.get("total_active") or len(cars))
    if problems:
        problem_names = ", ".join(_display_name(sid) for sid in problems)
        message = (
            f"Updated {total_active:,} new showroom cars. {len(problems)} source"
            f"{'s' if len(problems) != 1 else ''} ({problem_names}) had a limit or error; "
            "existing new showroom cars from those sources were kept."
        )
    else:
        message = f"Updated {total_active:,} new showroom cars from {len(selected)} source{'s' if len(selected) != 1 else ''}."
    duration = round(time.monotonic() - t0, 1)
    refresh_state = {
        "running": False,
        "phase": phase,
        "message": message,
        "started_at": started_at,
        "finished_at": refresh_ts,
        "duration_seconds": duration,
        "sources": src_list,
    }
    store.save_refresh_metadata(refresh_ts, refresh_state, outcomes, mark_updated=True, db_path=db_path)
    _publish_static_safely(duration)
    emit(phase, message)
    _log.info(
        "Refresh complete in %.1fs: %s raw -> %s cars (+%s new, %s gone, %s price changes, %s watchlist re-keyed)",
        duration,
        len(all_raw),
        total_active,
        summary.get("new_count"),
        summary.get("deactivated_count"),
        summary.get("price_changes"),
        summary.get("watchlist_migrated"),
    )
    return {
        "ok": True,
        "refresh": refresh_state,
        "summary": summary,
        "fetched": {sid: int(outcomes[sid].get("listings") or 0) for sid in selected},
        "seconds": duration,
    }


def _main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Refresh Car Shopper 94588 listings from live public sources.")
    parser.add_argument("--source", action="append", choices=list(SOURCE_ORDER), help="Limit to a source (repeatable).")
    parser.add_argument("--ax-calls", type=int, default=None, help="AutosXchange MCP call budget for this run.")
    parser.add_argument("--quiet", action="store_true", help="Only print the final summary JSON.")
    args = parser.parse_args(argv)

    logging.basicConfig(level=logging.WARNING, format="%(asctime)s %(levelname)s %(message)s")
    last_line = {"text": ""}

    def on_update(state: Dict[str, Any]) -> None:
        if args.quiet:
            return
        text = str(state.get("message") or "").strip()
        if not text or text == last_line["text"]:
            return
        last_line["text"] = text
        print(f"[{state.get('phase', 'working')}] {text}", flush=True)

    result = run_refresh(on_update=on_update, sources=args.source, ax_max_calls=args.ax_calls)
    print(json.dumps(result, indent=2, ensure_ascii=False, default=str), flush=True)
    return 0 if result.get("ok") else 1


if __name__ == "__main__":
    sys.exit(_main())
