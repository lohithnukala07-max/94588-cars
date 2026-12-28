#!/usr/bin/env python3
"""94588 Cars local server.

Serves the static UI and JSON API on http://127.0.0.1:9458, and runs scheduled
and on-demand refreshes in a background thread.  Standard library only.
"""
from __future__ import annotations

import argparse
import copy
import gzip
import json
import logging
import os
import sys
import threading
import time
import traceback
import urllib.parse
import webbrowser
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from collector import store  # noqa: E402
from collector.common import is_new_showroom_vehicle, parse_iso  # noqa: E402
from collector.publish import publish_static  # noqa: E402
from collector.refresh import refresh_timestamp, run_refresh  # noqa: E402

PUBLIC_DIR = ROOT / "public"
REFRESH_INTERVAL_MINUTES = int(os.environ.get("REFRESH_INTERVAL_MINUTES", "300") or 300)
FAILED_RETRY_MINUTES = 15
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = int(os.environ.get("PORT", "9458") or 9458)

_log = logging.getLogger("carserver")

_STATE_LOCK = threading.RLock()
_SCHED_LOCK = threading.RLock()
_STOP_EVENT = threading.Event()
_REFRESH_STATE: Dict[str, Any] = {}
_NEXT_ATTEMPT_AT: Optional[datetime] = None
_JOB_THREAD: Optional[threading.Thread] = None


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(dt: Optional[datetime]) -> Optional[str]:
    if dt is None:
        return None
    return dt.astimezone(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _default_state() -> Dict[str, Any]:
    return {
        "running": False,
        "phase": "idle",
        "message": "No refresh has run yet.",
        "started_at": None,
        "finished_at": None,
        "sources": [],
    }


def _load_initial_state() -> None:
    global _REFRESH_STATE, _NEXT_ATTEMPT_AT
    store.init_db()
    last = store.get_last_refresh()
    if not isinstance(last, dict):
        last = _default_state()
    last["running"] = False
    with _STATE_LOCK:
        _REFRESH_STATE = last
    last_checked = store.get_last_checked()
    next_dt: Optional[datetime] = None
    if last_checked:
        dt = parse_iso(last_checked)
        if dt is not None:
            next_dt = dt + timedelta(minutes=REFRESH_INTERVAL_MINUTES)
    if next_dt is None:
        next_dt = _now()
    with _SCHED_LOCK:
        _NEXT_ATTEMPT_AT = next_dt
    try:
        # Keep public/data/* in step with the local database so the front end
        # uses the same static files locally and on GitHub Pages.
        publish_static()
    except Exception:
        _log.warning("Could not write static data files at startup", exc_info=True)


def _state_snapshot() -> Dict[str, Any]:
    with _STATE_LOCK:
        return copy.deepcopy(_REFRESH_STATE)


def _next_refresh_iso() -> Optional[str]:
    with _SCHED_LOCK:
        return _iso(_NEXT_ATTEMPT_AT)


def get_meta_payload() -> Dict[str, Any]:
    state = _state_snapshot()
    next_iso = _next_refresh_iso()
    meta = store.compute_meta(
        refresh_interval_minutes=REFRESH_INTERVAL_MINUTES,
        next_refresh_at=next_iso,
        live_refresh=state,
    )
    # If there has never been a successful refresh, still show when the
    # scheduler will next try, rather than an empty time.
    if not meta.get("last_updated"):
        meta["next_refresh_at"] = next_iso
    return meta


def _set_next_attempt(dt: Optional[datetime]) -> None:
    global _NEXT_ATTEMPT_AT
    with _SCHED_LOCK:
        _NEXT_ATTEMPT_AT = dt


def _refresh_job() -> None:
    global _JOB_THREAD
    try:
        print(f"[refresh] started at {refresh_timestamp()}", flush=True)

        def on_update(update: Dict[str, Any]) -> None:
            with _STATE_LOCK:
                if update.get("phase"):
                    _REFRESH_STATE["phase"] = update["phase"]
                if update.get("message"):
                    _REFRESH_STATE["message"] = update["message"]
                if isinstance(update.get("sources"), list):
                    _REFRESH_STATE["sources"] = update["sources"]
                _REFRESH_STATE["running"] = True

        result: Dict[str, Any]
        try:
            result = run_refresh(on_update=on_update)
        except Exception as exc:  # keep the server alive on any unexpected error
            _log.exception("Refresh job crashed")
            finished = refresh_timestamp()
            result = {
                "ok": False,
                "refresh": {
                    "running": False,
                    "phase": "error",
                    "message": f"Refresh failed: {type(exc).__name__}: {exc}",
                    "started_at": _state_snapshot().get("started_at") or finished,
                    "finished_at": finished,
                    "sources": _state_snapshot().get("sources") or [],
                },
            }
        refresh_info = result.get("refresh") if isinstance(result.get("refresh"), dict) else None
        finished_at = refresh_timestamp()
        with _STATE_LOCK:
            if refresh_info:
                _REFRESH_STATE.update(copy.deepcopy(refresh_info))
            _REFRESH_STATE["running"] = False
            _REFRESH_STATE["finished_at"] = (_REFRESH_STATE.get("finished_at") or finished_at)
            if _REFRESH_STATE.get("phase") not in ("done", "partial", "error"):
                _REFRESH_STATE["phase"] = "done" if result.get("ok") else "error"
            _REFRESH_STATE["message"] = _REFRESH_STATE.get("message") or (
                "Listings updated." if result.get("ok") else "Refresh failed. Existing cars were kept."
            )
            final_state = copy.deepcopy(_REFRESH_STATE)
        if result.get("ok"):
            finish_dt = parse_iso(final_state.get("finished_at")) or _now()
            _set_next_attempt(finish_dt + timedelta(minutes=REFRESH_INTERVAL_MINUTES))
        else:
            _set_next_attempt(_now() + timedelta(minutes=FAILED_RETRY_MINUTES))
        print(
            f"[refresh] finished ({final_state.get('phase')}): {final_state.get('message')}",
            flush=True,
        )
    finally:
        with _STATE_LOCK:
            _JOB_THREAD = None


def start_refresh_job(reason: str = "manual") -> bool:
    """Start a refresh if one is not running. Returns True if a job started."""
    global _JOB_THREAD
    with _STATE_LOCK:
        if _REFRESH_STATE.get("running"):
            return False
        _REFRESH_STATE.update(
            {
                "running": True,
                "phase": "starting",
                "message": f"Starting {reason} refresh...",
                "started_at": refresh_timestamp(),
                "finished_at": None,
                "sources": [],
            }
        )
        thread = threading.Thread(target=_refresh_job, name="refresh-job", daemon=True)
        _JOB_THREAD = thread
    print(f"[refresh] queued ({reason})", flush=True)
    thread.start()
    return True


def _scheduler_loop() -> None:
    # Give the HTTP server a moment to bind, then check due time every 10s.
    _STOP_EVENT.wait(1.0)
    while not _STOP_EVENT.is_set():
        try:
            with _SCHED_LOCK:
                due = _NEXT_ATTEMPT_AT
            if due is not None and _now() >= due:
                with _STATE_LOCK:
                    running = bool(_REFRESH_STATE.get("running"))
                if not running:
                    start_refresh_job("scheduled")
                    # Wait for the job to finish before checking the schedule
                    # again, so the loop does not spin while a pull is active.
                    while not _STOP_EVENT.is_set():
                        with _STATE_LOCK:
                            if not _REFRESH_STATE.get("running"):
                                break
                        _STOP_EVENT.wait(0.5)
        except Exception:
            _log.exception("Scheduler loop error")
        _STOP_EVENT.wait(10.0)


# ---------------------------------------------------------------------------
# HTTP layer
# ---------------------------------------------------------------------------


class AppHandler(BaseHTTPRequestHandler):
    server_version = "94588Cars/1.0"
    protocol_version = "HTTP/1.1"

    # -- helpers ---------------------------------------------------------

    def log_message(self, fmt: str, *args: Any) -> None:
        if getattr(self.server, "verbose", False):
            super().log_message(fmt, *args)

    def _common_headers(self) -> None:
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "strict-origin-when-cross-origin")

    def _send_json(self, status: int, payload: Any, allow_gzip: bool = True) -> None:
        try:
            body = json.dumps(payload, ensure_ascii=False, separators=(",", ":"), default=str).encode("utf-8")
        except Exception:
            _log.exception("JSON encode failed")
            body = b'{"error":"Could not encode response"}'
            status = 500
        use_gzip = False
        if allow_gzip and len(body) > 1024 and "gzip" in (self.headers.get("Accept-Encoding") or "").lower():
            try:
                body = gzip.compress(body, compresslevel=5)
                use_gzip = True
            except Exception:
                use_gzip = False
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        if use_gzip:
            self.send_header("Content-Encoding", "gzip")
            self.send_header("Vary", "Accept-Encoding")
        self._common_headers()
        self.end_headers()
        if self.command != "HEAD":
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                pass

    def _send_static(self, relpath: str, content_type: Optional[str] = None) -> None:
        try:
            target = (PUBLIC_DIR / relpath).resolve()
            if not str(target).startswith(str(PUBLIC_DIR.resolve()) + os.sep) and target != PUBLIC_DIR.resolve():
                self._send_json(403, {"error": "Forbidden"})
                return
            if not target.is_file():
                self._send_json(404, {"error": "Not found"})
                return
            body = target.read_bytes()
        except Exception:
            _log.exception("Static read failed")
            self._send_json(500, {"error": "Could not read file"})
            return
        ctype = content_type
        if ctype is None:
            ext = target.suffix.lower()
            ctype = {
                ".html": "text/html; charset=utf-8",
                ".css": "text/css; charset=utf-8",
                ".js": "application/javascript; charset=utf-8",
                ".svg": "image/svg+xml",
                ".png": "image/png",
                ".jpg": "image/jpeg",
                ".jpeg": "image/jpeg",
                ".webp": "image/webp",
                ".ico": "image/x-icon",
                ".json": "application/json; charset=utf-8",
                ".txt": "text/plain; charset=utf-8",
            }.get(ext, "application/octet-stream")
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-cache")
        self._common_headers()
        self.end_headers()
        if self.command != "HEAD":
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                pass

    def _read_json_body(self, limit: int = 65536) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except Exception:
            return None, "Invalid Content-Length."
        if length > limit:
            return None, "Request body is too large."
        if length <= 0:
            return {}, None
        try:
            raw = self.rfile.read(length)
            data = json.loads(raw.decode("utf-8"))
        except Exception:
            return None, "Request body must be valid JSON."
        if not isinstance(data, dict):
            return None, "Request body must be a JSON object."
        return data, None

    # -- routing ---------------------------------------------------------

    def do_GET(self) -> None:
        self._handle_get(head_only=False)

    def do_HEAD(self) -> None:
        self._handle_get(head_only=True)

    def _handle_get(self, head_only: bool) -> None:
        try:
            parsed = urllib.parse.urlsplit(self.path)
            path = parsed.path or "/"
            if path.startswith("/api/"):
                self._handle_api_get(path, parsed.query)
                return
            if path in ("/", "/index.html"):
                self._send_static("index.html")
                return
            if path == "/styles.css":
                self._send_static("styles.css")
                return
            if path == "/app.js":
                self._send_static("app.js")
                return
            if path == "/favicon.ico":
                # Small inline fallback so browsers do not log a 404.
                body = (
                    b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64">'
                    b'<rect width="64" height="64" rx="14" fill="#12202a"/>'
                    b'<text x="32" y="41" font-family="Arial,sans-serif" font-size="24" font-weight="700" '
                    b'text-anchor="middle" fill="#c8f560">94</text></svg>'
                )
                self.send_response(200)
                self.send_header("Content-Type", "image/svg+xml")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "max-age=86400")
                self._common_headers()
                self.end_headers()
                if not head_only:
                    self.wfile.write(body)
                return
            rel = urllib.parse.unquote(path.lstrip("/"))
            if rel and "/" not in rel and rel not in ("server.py",):
                self._send_static(rel)
                return
            static_data_files = {"data/cars.json", "data/meta.json", "data/last_checked.json", "data/last_checked.txt"}
            if rel in static_data_files:
                self._send_static(rel)
                return
            self._send_json(404, {"error": "Not found"})
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception:
            _log.error("GET failed:\n%s", traceback.format_exc())
            try:
                self._send_json(500, {"error": "Server error. Check the terminal window for details."})
            except Exception:
                pass

    def _handle_api_get(self, path: str, query: str) -> None:
        if path == "/api/meta":
            self._send_json(200, get_meta_payload())
            return
        if path == "/api/cars":
            meta = get_meta_payload()
            cars = [
                car
                for car in store.get_all_cars(include_inactive=False, dealer_only=True)
                if is_new_showroom_vehicle(car)
            ]
            self._send_json(200, {"meta": meta, "cars": cars})
            return
        if path == "/api/watchlist":
            self._send_json(200, {"items": store.get_watchlist()})
            return
        if path == "/api/refresh/status":
            meta = get_meta_payload()
            self._send_json(
                200,
                {
                    "last_updated": meta.get("last_updated"),
                    "last_checked": meta.get("last_checked"),
                    "refresh_interval_minutes": meta.get("refresh_interval_minutes"),
                    "next_refresh_at": meta.get("next_refresh_at"),
                    "refresh": meta.get("refresh"),
                },
            )
            return
        if path == "/api/health":
            self._send_json(200, {"ok": True, "time": refresh_timestamp()})
            return
        self._send_json(404, {"error": "Unknown API endpoint."})

    def do_POST(self) -> None:
        try:
            parsed = urllib.parse.urlsplit(self.path)
            path = parsed.path or ""
            if path == "/api/refresh":
                # Drain any small body so keep-alive connections stay healthy.
                try:
                    length = int(self.headers.get("Content-Length") or 0)
                    if 0 < length <= 65536:
                        self.rfile.read(length)
                except Exception:
                    pass
                started = start_refresh_job("manual")
                state = _state_snapshot()
                if started:
                    self._send_json(202, {"started": True, "refresh": state})
                else:
                    self._send_json(
                        409,
                        {"started": False, "error": "A refresh is already running.", "refresh": state},
                    )
                return
            if path == "/api/watchlist":
                data, err = self._read_json_body()
                if err:
                    self._send_json(400, {"error": err})
                    return
                key = str((data or {}).get("key") or "").strip()
                if not key:
                    self._send_json(400, {"error": "A car key is required."})
                    return
                try:
                    item, created = store.add_watchlist(key)
                except KeyError:
                    self._send_json(404, {"error": "That car is not in the current listings."})
                    return
                except ValueError as exc:
                    self._send_json(400, {"error": str(exc)})
                    return
                self._send_json(201 if created else 200, {"item": item, "created": created})
                return
            self._send_json(404, {"error": "Unknown API endpoint."})
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception:
            _log.error("POST failed:\n%s", traceback.format_exc())
            try:
                self._send_json(500, {"error": "Server error. Check the terminal window for details."})
            except Exception:
                pass

    def do_DELETE(self) -> None:
        try:
            parsed = urllib.parse.urlsplit(self.path)
            path = parsed.path or ""
            if path == "/api/watchlist":
                params = urllib.parse.parse_qs(parsed.query)
                key = (params.get("key") or [""])[0].strip()
                if not key:
                    self._send_json(400, {"error": "A car key is required."})
                    return
                removed = store.remove_watchlist(key)
                self._send_json(200, {"ok": True, "removed": removed})
                return
            self._send_json(404, {"error": "Unknown API endpoint."})
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception:
            _log.error("DELETE failed:\n%s", traceback.format_exc())
            try:
                self._send_json(500, {"error": "Server error. Check the terminal window for details."})
            except Exception:
                pass


class LocalHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True
    request_queue_size = 64
    verbose = False


def _open_browser_later(url: str) -> None:
    def _open() -> None:
        try:
            webbrowser.open(url)
        except Exception:
            pass

    threading.Timer(0.8, _open).start()


def main(argv: Optional[list] = None) -> int:
    parser = argparse.ArgumentParser(description="Run the 94588 Cars local web app.")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT, help="Port on 127.0.0.1 (default 9458).")
    parser.add_argument("--host", default=DEFAULT_HOST, help="Bind address (default 127.0.0.1 only).")
    parser.add_argument("--open", action="store_true", help="Open the app in the default browser.")
    parser.add_argument("--no-scheduler", action="store_true", help="Do not run automatic refreshes.")
    parser.add_argument("--verbose", action="store_true", help="Log every HTTP request.")
    args = parser.parse_args(argv)

    logging.basicConfig(level=logging.INFO if args.verbose else logging.WARNING, format="%(asctime)s %(levelname)s %(message)s")
    _load_initial_state()

    try:
        httpd = LocalHTTPServer((args.host, int(args.port)), AppHandler)
    except OSError as exc:
        print(f"Could not start on http://{args.host}:{args.port} ({exc}).", flush=True)
        print("Another copy may already be running. Open http://127.0.0.1:%s or set PORT to use another port." % args.port, flush=True)
        return 1
    httpd.verbose = bool(args.verbose)
    port = httpd.server_address[1]
    url = f"http://{args.host}:{port}/"

    scheduler_thread: Optional[threading.Thread] = None
    if not args.no_scheduler:
        scheduler_thread = threading.Thread(target=_scheduler_loop, name="refresh-scheduler", daemon=True)
        scheduler_thread.start()

    print("", flush=True)
    print("  94588 Cars - New cars from showrooms near Pleasanton. One place.", flush=True)
    print(f"  Open: {url}", flush=True)
    print(f"  Data: {ROOT / 'data' / 'cars.db'}", flush=True)
    hours = REFRESH_INTERVAL_MINUTES / 60
    every = f"every {hours:g} hours" if REFRESH_INTERVAL_MINUTES % 60 == 0 else f"every {REFRESH_INTERVAL_MINUTES} minutes"
    print(f"  Auto-refresh: {every} on a background timer; manual Refresh button is in the app.", flush=True)
    print("  Press Ctrl+C in this window to stop the app.", flush=True)
    print("", flush=True)

    if args.open:
        _open_browser_later(url)

    try:
        httpd.serve_forever(poll_interval=0.5)
    except KeyboardInterrupt:
        print("\nStopping 94588 Cars...", flush=True)
    finally:
        _STOP_EVENT.set()
        httpd.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
