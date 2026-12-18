"""Sanitized debug logging. Nothing secret ever reaches the log file.

Turned on with --debug. Writes to logs/debug_YYYYMMDD_HHMMSS.log next to this file.
"""
from __future__ import annotations

import json
import logging
from logging.handlers import RotatingFileHandler
import re
import time
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

BASE_DIR = Path(__file__).resolve().parent
LOG_DIR = BASE_DIR / "logs"

log = logging.getLogger("clip_puller")
log.addHandler(logging.NullHandler())
log.setLevel(logging.DEBUG)
log.propagate = False

# Keys whose values are always hidden (case-insensitive).
SECRET_EXACT = {
    "npsso", "code", "cid", "authorization", "cookie", "set-cookie", "password",
    "client_secret", "signature", "policy", "key-pair-id", "x-psn-correlation-id",
    "access_token", "refresh_token", "id_token", "token", "location",
}
SECRET_PARTS = ("cloudfront", "secret", "password", "npsso", "cookie")
# Long opaque strings (JWTs, base64 blobs) get masked even under harmless keys.
_LONG_OPAQUE = re.compile(r"[A-Za-z0-9_\-~+=]{40,}")
_JWT = re.compile(r"eyJ[A-Za-z0-9_\-]+\.[A-Za-z0-9_\-]+\.[A-Za-z0-9_\-]*")

_enabled = False


def enable(debug: bool) -> Path | None:
    """Attach a file handler when debug is on. Returns the log path."""
    global _enabled
    if not debug:
        return None
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    path = LOG_DIR / time.strftime("debug_%Y%m%d_%H%M%S.log")
    fh = logging.FileHandler(path, encoding="utf-8")
    fh.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    log.addHandler(fh)
    _enabled = True
    return path


_app_log = logging.getLogger("clippa.app")
_app_log.addHandler(logging.NullHandler())
_app_log.setLevel(logging.DEBUG)
_app_log.propagate = False
_app_log_ready = False


def init_app_log(log_dir: Path | None = None, max_bytes: int = 512 * 1024, backup_count: int = 2) -> Path | None:
    """Attach a bounded rotating file handler for logs/app.log. Safe to call repeatedly."""
    global _app_log_ready
    d = log_dir or LOG_DIR
    path = d / "app.log"
    if _app_log_ready and log_dir is None:
        return path
    try:
        d.mkdir(parents=True, exist_ok=True)
        for h in list(_app_log.handlers):
            if isinstance(h, RotatingFileHandler):
                _app_log.removeHandler(h)
                h.close()
        fh = RotatingFileHandler(path, maxBytes=max_bytes, backupCount=backup_count, encoding="utf-8")
        fh.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
        _app_log.addHandler(fh)
        _app_log_ready = True
        return path
    except OSError:
        return None


def _app_emit(level: int, msg: str, *args) -> None:
    try:
        text = (msg % args) if args else str(msg)
    except Exception:
        text = str(msg)
    _app_log.log(level, "%s", redact_text(text))


def app_debug(msg: str, *args) -> None:
    _app_emit(logging.DEBUG, msg, *args)


def app_info(msg: str, *args) -> None:
    _app_emit(logging.INFO, msg, *args)


def app_warn(msg: str, *args) -> None:
    _app_emit(logging.WARNING, msg, *args)


def app_error(msg: str, *args) -> None:
    _app_emit(logging.ERROR, msg, *args)


def _is_secret_key(key: str) -> bool:
    k = str(key).lower()
    if k in SECRET_EXACT or any(p in k for p in SECRET_PARTS):
        return True
    return k.endswith(("_token", "-token")) and "expires" not in k


def redact_text(text: str) -> str:
    text = _JWT.sub("<jwt>", str(text))
    return _LONG_OPAQUE.sub(lambda m: f"<redacted:{len(m.group(0))}ch>", text)


def redact_url(url: str) -> str:
    """Keep host and path, hide every query value that could be secret."""
    try:
        parts = urlsplit(url)
    except ValueError:
        return "<bad url>"
    q = []
    for k, v in parse_qsl(parts.query, keep_blank_values=True):
        q.append((k, "<redacted>" if _is_secret_key(k) or len(v) > 40 else v))
    path = redact_text(parts.path)
    return urlunsplit((parts.scheme, parts.netloc, path, urlencode(q), ""))


def redact(obj, depth: int = 0):
    """Deep-copy obj with secret values masked. Long lists are trimmed."""
    if depth > 12:
        return "<deep>"
    if isinstance(obj, dict):
        out = {}
        for k, v in obj.items():
            if _is_secret_key(k) and not isinstance(v, (dict, list)):
                out[k] = "<redacted>" if v not in (None, "") else v
            elif isinstance(v, str) and str(k).lower().endswith("url"):
                out[k] = redact_url(v)
            else:
                out[k] = redact(v, depth + 1)
        return out
    if isinstance(obj, list):
        items = [redact(v, depth + 1) for v in obj[:5]]
        if len(obj) > 5:
            items.append(f"<+{len(obj) - 5} more>")
        return items
    if isinstance(obj, str):
        if obj.startswith("http"):
            return redact_url(obj)
        return redact_text(obj)
    return obj


def headers_safe(headers) -> dict:
    out = {}
    for k, v in dict(headers or {}).items():
        if k.lower() == "location":
            out[k] = redact_url(v)
        else:
            out[k] = "<redacted>" if _is_secret_key(k) else redact_text(v)
    return out


def log_response(label: str, resp) -> None:
    """Log status, safe headers and a sanitized body preview."""
    if not _enabled:
        return
    try:
        req = resp.request
        log.debug("%s -> %s %s %s", label, req.method, redact_url(req.url), resp.status_code)
        log.debug("  response headers: %s", json.dumps(headers_safe(resp.headers)))
        ctype = resp.headers.get("Content-Type", "")
        if "json" in ctype:
            try:
                body = redact(resp.json())
                log.debug("  body: %s", json.dumps(body, ensure_ascii=False)[:6000])
                return
            except ValueError:
                pass
        if ctype.startswith(("video/", "image/", "application/octet")):
            log.debug("  body: <binary %s>", ctype)
        else:
            log.debug("  body: %s", redact_text(resp.text[:1500]) if resp.text is not None else "")
    except Exception as e:  # logging must never break the tool
        log.debug("  (could not log response: %s)", e)


def debug(msg: str, *args) -> None:
    if _enabled:
        log.debug(redact_text(msg % args if args else msg))
