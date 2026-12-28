"""Write the static data files served by GitHub Pages and the local server.

The front end never needs a rebuild when listings change.  It fetches:

    data/cars.json           all active new showroom cars
    data/meta.json           counts, sources, next refresh time
    data/last_checked.json   the "last checked" timestamp and run summary
    data/last_checked.txt    the bare timestamp (small file committed to main)

Run manually with:

    python3 -m collector.publish
    python3 -m collector.publish --mode cloud --refresh-seconds 900
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from collector import store  # noqa: E402
from collector.common import is_new_showroom_vehicle, parse_iso  # noqa: E402

PUBLIC_DATA_DIR = ROOT / "public" / "data"
REFRESH_INTERVAL_MINUTES = 300  # GitHub Actions cron: "0 */5 * * *"


def _iso(dt: Optional[datetime]) -> Optional[str]:
    if dt is None:
        return None
    return dt.astimezone(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _now() -> datetime:
    return datetime.now(timezone.utc)


def next_cron_run(now: Optional[datetime] = None) -> datetime:
    """Return the next UTC time for cron ``0 */5 * * *`` strictly after ``now``."""
    now = (now or _now()).astimezone(timezone.utc)
    candidate = now.replace(minute=0, second=0, microsecond=0)
    if candidate <= now:
        candidate += timedelta(hours=1)
    while candidate.hour % 5 != 0:
        candidate += timedelta(hours=1)
    return candidate


def _resolve_mode(mode: str) -> str:
    if mode == "auto":
        return "cloud" if os.environ.get("GITHUB_ACTIONS", "").lower() == "true" else "local"
    return mode if mode in ("cloud", "local") else "local"


def _refresh_duration(refresh_state: Dict[str, Any]) -> Optional[float]:
    for key in ("duration_seconds", "seconds"):
        value = refresh_state.get(key)
        if value is not None:
            try:
                return round(float(value), 1)
            except (TypeError, ValueError):
                pass
    started = parse_iso(refresh_state.get("started_at")) if refresh_state.get("started_at") else None
    finished = parse_iso(refresh_state.get("finished_at")) if refresh_state.get("finished_at") else None
    if started and finished:
        delta = (finished - started).total_seconds()
        if delta > 0:
            return round(delta, 1)
    return None


def _write_atomic(path: Path, body: str) -> int:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(body, encoding="utf-8")
    os.replace(tmp, path)
    return len(body.encode("utf-8"))


def build_static_payloads(
    *,
    mode: str = "auto",
    refresh_seconds: Optional[float] = None,
    checked_at: Optional[str] = None,
    now: Optional[datetime] = None,
    db_path: Optional[Path] = None,
) -> Tuple[Dict[str, Any], Dict[str, Any], str, Dict[str, Any]]:
    """Build the cars, meta and timestamp payloads without writing them."""
    resolved_mode = _resolve_mode(mode)
    now_dt = (now or _now()).astimezone(timezone.utc)

    cars = [
        car
        for car in store.get_all_cars(include_inactive=False, dealer_only=True, db_path=db_path)
        if is_new_showroom_vehicle(car)
    ]

    last_checked = checked_at or store.get_last_checked(db_path=db_path)
    if resolved_mode == "cloud":
        next_dt = next_cron_run(now_dt)
    else:
        checked_dt = parse_iso(last_checked) if last_checked else None
        next_dt = checked_dt + timedelta(minutes=REFRESH_INTERVAL_MINUTES) if checked_dt is not None else next_cron_run(now_dt)
    next_iso = _iso(next_dt)

    meta = store.compute_meta(
        refresh_interval_minutes=REFRESH_INTERVAL_MINUTES,
        next_refresh_at=next_iso,
        live_refresh=None,
        db_path=db_path,
    )
    if last_checked:
        meta["last_checked"] = last_checked
    meta["next_refresh_at"] = next_iso
    meta["refresh_interval_minutes"] = REFRESH_INTERVAL_MINUTES
    duration = refresh_seconds
    if duration is None:
        duration = _refresh_duration(store.get_last_refresh(db_path=db_path) or {})
    if duration is not None:
        try:
            duration = round(float(duration), 1)
        except (TypeError, ValueError):
            duration = None
    if duration is not None:
        meta["refresh_duration_seconds"] = duration
    meta["static_mode"] = resolved_mode

    cars_payload = {"cars": cars}
    checked_payload: Dict[str, Any] = {
        "last_checked": last_checked,
        "last_updated": meta.get("last_updated"),
        "next_refresh_at": next_iso,
        "refresh_interval_minutes": REFRESH_INTERVAL_MINUTES,
        "refresh_duration_seconds": duration,
        "car_count": meta.get("car_count"),
        "dealer_count": meta.get("dealer_count"),
        "generated_at": _iso(now_dt),
        "mode": resolved_mode,
    }
    timestamp_text = (str(last_checked) if last_checked else "") + "\n"
    return cars_payload, meta, timestamp_text, checked_payload


def publish_static(
    *,
    mode: str = "auto",
    refresh_seconds: Optional[float] = None,
    checked_at: Optional[str] = None,
    now: Optional[datetime] = None,
    data_dir: Optional[Path] = None,
    db_path: Optional[Path] = None,
) -> Dict[str, Any]:
    """Write ``cars.json``, ``meta.json``, ``last_checked.json`` and ``last_checked.txt``."""
    target_dir = Path(data_dir) if data_dir is not None else PUBLIC_DATA_DIR
    cars_payload, meta, timestamp_text, checked_payload = build_static_payloads(
        mode=mode,
        refresh_seconds=refresh_seconds,
        checked_at=checked_at,
        now=now,
        db_path=db_path,
    )

    sizes: Dict[str, int] = {}
    sizes["cars.json"] = _write_atomic(
        target_dir / "cars.json",
        json.dumps(cars_payload, ensure_ascii=False, separators=(",", ":"), default=str),
    )
    sizes["meta.json"] = _write_atomic(
        target_dir / "meta.json",
        json.dumps(meta, ensure_ascii=False, separators=(",", ":"), default=str),
    )
    sizes["last_checked.json"] = _write_atomic(
        target_dir / "last_checked.json",
        json.dumps(checked_payload, ensure_ascii=False, separators=(",", ":"), default=str),
    )
    sizes["last_checked.txt"] = _write_atomic(target_dir / "last_checked.txt", timestamp_text)

    return {
        "ok": True,
        "mode": checked_payload["mode"],
        "data_dir": str(target_dir),
        "last_checked": checked_payload["last_checked"],
        "next_refresh_at": checked_payload["next_refresh_at"],
        "car_count": checked_payload["car_count"],
        "dealer_count": checked_payload["dealer_count"],
        "refresh_duration_seconds": checked_payload["refresh_duration_seconds"],
        "sizes": sizes,
    }


def _main(argv: Optional[list] = None) -> int:
    parser = argparse.ArgumentParser(description="Write static 94588 Cars data files.")
    parser.add_argument("--mode", choices=("auto", "cloud", "local"), default="auto", help="Timestamp schedule mode (default: auto).")
    parser.add_argument("--refresh-seconds", type=float, default=None, help="Measured refresh duration in seconds.")
    parser.add_argument("--checked-at", default=None, help="Override the last-checked timestamp (used if a cloud run crashes).")
    parser.add_argument("--data-dir", default=None, help="Output folder (default: public/data).")
    args = parser.parse_args(argv)
    result = publish_static(
        mode=args.mode,
        refresh_seconds=args.refresh_seconds,
        checked_at=args.checked_at,
        data_dir=Path(args.data_dir) if args.data_dir else None,
    )
    print(json.dumps(result, indent=2, ensure_ascii=False), flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(_main())
