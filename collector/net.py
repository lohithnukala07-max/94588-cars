"""HTTP fetch helpers with realistic headers, host alternates, curl and a real browser fallback."""
from __future__ import annotations

import json
import os
import re
import shutil
import signal
import ssl
import subprocess
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
HEADERS = {
    "User-Agent": UA,
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
    "Cache-Control": "no-cache",
    "Pragma": "no-cache",
    "Sec-Fetch-Dest": "document",
    "Sec-Fetch-Mode": "navigate",
    "Sec-Fetch-Site": "none",
    "Sec-Fetch-User": "?1",
    "Upgrade-Insecure-Requests": "1",
}
MAX_BYTES = 1_600_000
DEFAULT_TIMEOUT = 12
BROWSER_SCRIPT = Path(__file__).with_name("browser_fetch.mjs")
_BROWSER_CACHE: Dict[str, Dict[str, Any]] = {}
BROWSER_BLOCKED_HOSTS: set = set()


def _host_alt(url: str) -> Optional[str]:
    try:
        parts = urllib.parse.urlsplit(url)
    except Exception:
        return None
    host = parts.netloc
    if not host or host.startswith("127.") or host == "localhost":
        return None
    if host.startswith("www."):
        alt_host = host[4:]
    else:
        alt_host = "www." + host
    return urllib.parse.urlunsplit((parts.scheme, alt_host, parts.path, parts.query, parts.fragment))


def _looks_blocked(status: int, text: str, error: Optional[str]) -> bool:
    if status in (401, 403, 407, 429, 500, 502, 503, 504) or status == 0:
        return True
    if not text:
        return True
    low = text[:4000].lower()
    if any(
        marker in low
        for marker in (
            "just a moment",
            "attention required",
            "access denied",
            "verify you are human",
            "verifying you are human",
            "oops!",
            "request blocked",
            "bot protection",
            "captcha",
            "cf-chl",
            "challenge-platform",
        )
    ):
        return True
    return False


def fetch_plain(url: str, timeout: int = DEFAULT_TIMEOUT, max_bytes: int = MAX_BYTES) -> Dict[str, Any]:
    req = urllib.request.Request(url, headers=HEADERS)
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=ssl.create_default_context()) as resp:
            status = int(getattr(resp, "status", 200) or 0)
            final = resp.geturl() or url
            raw = resp.read(max_bytes)
            charset = resp.headers.get_content_charset() or "utf-8"
            text = raw.decode(charset, "replace")
            return {"status": status, "final": final, "text": text, "error": None, "method": "plain"}
    except urllib.error.HTTPError as exc:
        try:
            raw = exc.read(max_bytes)
            charset = (exc.headers.get_content_charset() if exc.headers else None) or "utf-8"
            text = raw.decode(charset, "replace")
        except Exception:
            text = ""
        return {"status": int(exc.code or 0), "final": url, "text": text, "error": f"HTTP {exc.code}", "method": "plain"}
    except Exception as exc:
        return {"status": 0, "final": url, "text": "", "error": f"{type(exc).__name__}: {exc}", "method": "plain"}


def fetch_curl(url: str, timeout: int = DEFAULT_TIMEOUT, max_bytes: int = MAX_BYTES) -> Dict[str, Any]:
    curl = shutil.which("curl")
    if not curl:
        return {"status": 0, "final": url, "text": "", "error": "curl unavailable", "method": "curl"}
    tmp_path = None
    try:
        fd, tmp_path = tempfile.mkstemp(prefix="cars-fetch-", suffix=".html")
        os.close(fd)
        cmd = [
            curl, "-sS", "-L", "--compressed", "--http2", "--max-time", str(timeout),
            "-A", UA,
            "-H", "Accept: " + HEADERS["Accept"],
            "-H", "Accept-Language: en-US,en;q=0.9",
            "-H", "Cache-Control: no-cache",
            "-o", tmp_path,
            "-w", "%{http_code}\t%{url_effective}",
            url,
        ]
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout + 4)
        meta = (proc.stdout or "").strip().split("\t")
        status = int(re.sub(r"\D", "", meta[0]) or 0) if meta else 0
        final = meta[1] if len(meta) > 1 else url
        text = ""
        if tmp_path and os.path.exists(tmp_path):
            with open(tmp_path, "rb") as fh:
                raw = fh.read(max_bytes)
            text = raw.decode("utf-8", "replace")
        err = None if 200 <= status < 400 and text else (proc.stderr.strip()[:200] or f"HTTP {status}")
        return {"status": status, "final": final, "text": text, "error": err, "method": "curl"}
    except Exception as exc:
        return {"status": 0, "final": url, "text": "", "error": f"{type(exc).__name__}: {exc}", "method": "curl"}
    finally:
        if tmp_path:
            try:
                os.unlink(tmp_path)
            except Exception:
                pass


def fetch_browser(url: str, timeout: int = 18, max_bytes: int = MAX_BYTES) -> Dict[str, Any]:
    """Use a real headless Chrome via the Bun CDP helper, with a simple dump-dom fallback."""
    try:
        host = urllib.parse.urlsplit(url).netloc.lower()
    except Exception:
        host = ""
    if host in BROWSER_BLOCKED_HOSTS:
        return {"status": 0, "final": url, "text": "", "error": "browser cache: blocked", "method": "browser"}
    if host in _BROWSER_CACHE:
        return dict(_BROWSER_CACHE[host])
    bun = shutil.which("bun") or os.environ.get("FREEBUFF_BUN") or "/Applications/Freebuff.app/Contents/Resources/bun/bun"
    result: Dict[str, Any] = {"status": 0, "final": url, "text": "", "error": "browser failed", "method": "browser"}
    try:
        if BROWSER_SCRIPT.exists() and (os.path.exists(bun) or shutil.which("bun")):
            # The helper waits up to ~2.5 seconds for a normal page after navigation.
            proc = subprocess.Popen(
                [bun, str(BROWSER_SCRIPT), url, "2500"],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                start_new_session=True,
            )
            try:
                stdout, _stderr = proc.communicate(timeout=min(timeout + 3, 10))
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except Exception:
                    pass
                try:
                    stdout, _stderr = proc.communicate(timeout=2)
                except Exception:
                    stdout = ""
            finally:
                # Always reap any Chrome helpers left in this helper's group.
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except Exception:
                    pass
            payload = None
            for line in reversed((stdout or "").splitlines()):
                line = line.strip()
                if line.startswith("{") and line.endswith("}"):
                    try:
                        payload = json.loads(line)
                        break
                    except Exception:
                        continue
            if isinstance(payload, dict) and not payload.get("error"):
                html = str(payload.get("html") or "")
                title = str(payload.get("title") or "")
                blocked = _looks_blocked(200, title + " " + html[:3000], None)
                result = {
                    "status": 403 if blocked else 200,
                    "final": str(payload.get("url") or url),
                    "text": html[:max_bytes],
                    "error": "browser challenge/block" if blocked else None,
                    "method": "browser",
                }
                if blocked:
                    BROWSER_BLOCKED_HOSTS.add(host)
                else:
                    _BROWSER_CACHE[host] = dict(result)
                return result
        chrome = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
        if os.path.exists(chrome):
            prof = tempfile.mkdtemp(prefix="cars-chrome-")
            try:
                proc = subprocess.run(
                    [
                        chrome, "--headless=new", "--disable-gpu", "--no-sandbox",
                        "--disable-dev-shm-usage", "--disable-blink-features=AutomationControlled",
                        "--no-first-run", "--disable-extensions", "--mute-audio",
                        "--user-agent=" + UA, "--lang=en-US,en",
                        "--virtual-time-budget=7000", "--dump-dom", url,
                    ],
                    capture_output=True, text=True, timeout=timeout + 12,
                )
                html = proc.stdout or ""
                blocked = _looks_blocked(200, html[:3000], None)
                result = {
                    "status": 403 if blocked else 200,
                    "final": url,
                    "text": html[:max_bytes],
                    "error": "browser challenge/block" if blocked else None,
                    "method": "browser",
                }
                if blocked:
                    BROWSER_BLOCKED_HOSTS.add(host)
                else:
                    _BROWSER_CACHE[host] = dict(result)
                return result
            finally:
                shutil.rmtree(prof, ignore_errors=True)
    except Exception as exc:
        result["error"] = f"browser: {type(exc).__name__}: {exc}"
        if host:
            BROWSER_BLOCKED_HOSTS.add(host)
    return result


def fetch(
    url: str,
    *,
    timeout: int = DEFAULT_TIMEOUT,
    allow_browser: bool = True,
    allow_curl: bool = True,
    alternate: bool = True,
    max_bytes: int = MAX_BYTES,
) -> Dict[str, Any]:
    """Fetch a page, trying normal headers, alternate host, curl, then a real browser.

    Returns the best successful response, or the last attempt with an attempts
    list that records exactly what was tried.  The result always has
    status/final/text/error/method/attempts.
    """
    attempts: List[Dict[str, Any]] = []
    candidates: List[Tuple[str, str]] = [(url, "plain")]
    alt = _host_alt(url) if alternate else None
    if alt and alt != url:
        candidates.append((alt, "plain-alt"))

    last: Optional[Dict[str, Any]] = None
    for target, method in candidates:
        res = fetch_plain(target, timeout=timeout, max_bytes=max_bytes)
        res["method"] = "plain" if method == "plain" else "plain-alt"
        attempts.append({
            "url": target, "method": res["method"], "status": res["status"],
            "chars": len(res.get("text") or ""), "error": res.get("error"),
        })
        last = res
        if not _looks_blocked(res["status"], res.get("text") or "", res.get("error")):
            res["attempts"] = attempts
            return res

    if allow_curl:
        for target, tag in [(url, "curl")] + ([(alt, "curl-alt")] if alt and alt != url else []):
            res = fetch_curl(target, timeout=timeout, max_bytes=max_bytes)
            res["method"] = tag
            attempts.append({
                "url": target, "method": tag, "status": res["status"],
                "chars": len(res.get("text") or ""), "error": res.get("error"),
            })
            last = res
            if not _looks_blocked(res["status"], res.get("text") or "", res.get("error")):
                res["attempts"] = attempts
                return res

    if allow_browser:
        for target, tag in [(url, "browser")] + ([(alt, "browser-alt")] if alt and alt != url else []):
            res = fetch_browser(target, timeout=timeout, max_bytes=max_bytes)
            res["method"] = tag
            attempts.append({
                "url": target, "method": tag, "status": res["status"],
                "chars": len(res.get("text") or ""), "error": res.get("error"),
            })
            last = res
            if not _looks_blocked(res["status"], res.get("text") or "", res.get("error")):
                res["attempts"] = attempts
                return res

    out = dict(last or {"status": 0, "final": url, "text": "", "error": "no attempt", "method": "none"})
    out["attempts"] = attempts
    return out
