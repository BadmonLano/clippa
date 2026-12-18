"""CLIPPA desktop app (v1.5.0): a local app window instead of the terminal menu.

Starts a tiny web server on 127.0.0.1 only, then opens Microsoft Edge or Google
Chrome in app-window mode (no tabs, no address bar). Everything runs on this PC.
The existing command line (python clip_puller.py ...) is unchanged.

Usage:
  python app_ui.py                 start the app and open the app window
  python app_ui.py --no-browser    start the server only (for testing)
  python app_ui.py --port 9000     use a specific port (default: 8765, else any free port)
"""
from __future__ import annotations

import argparse
import ctypes
import hmac
import http.client
import json
import mimetypes
import os
import re
import secrets
import shutil
import signal
import subprocess
import sys
import threading
import time
import urllib.parse
import webbrowser
from collections import deque
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

VERSION = "1.5.0"
BASE_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(BASE_DIR))

import debuglog  # noqa: E402


def _show_startup_error(msg: str) -> None:
    debuglog.init_app_log(BASE_DIR / "logs")
    debuglog.app_error("startup error: %s", msg)
    try:
        sys.stderr.write(msg + "\n")
    except Exception:
        pass
    if sys.platform == "win32":
        headless = (sys.stderr is None) or (not getattr(sys.stderr, "isatty", lambda: False)())
        if headless:
            try:
                ctypes.windll.user32.MessageBoxW(0, msg, "CLIPPA", 0x10)
            except Exception as e:
                debuglog.app_debug("MessageBoxW skipped: %s", type(e).__name__)


for _s in (sys.stdout, sys.stderr):
    try:
        if _s is not None:
            _s.reconfigure(errors="replace")
    except Exception as e:
        debuglog.app_debug("stream reconfigure skipped: %s", type(e).__name__)

try:
    import requests  # noqa: F401
except ImportError:
    _show_startup_error("The 'requests' package is missing. Run:  python -m pip install -r requirements.txt")
    sys.exit(2)

import clip_puller  # noqa: E402
import messages  # noqa: E402
import psn_api  # noqa: E402
import shorts  # noqa: E402
import token_store  # noqa: E402
from psn_api import PSNClient, Tokens  # noqa: E402

UI_DIR = BASE_DIR / "ui"
LOG_DIR = BASE_DIR / "logs"
DEFAULT_PORT = 8765
VIDEO_EXT = {".mp4", ".webm", ".mov", ".m4v"}
IMAGE_EXT = {".jpg", ".jpeg", ".png", ".webp", ".gif"}
NO_WINDOW = 0x08000000 if sys.platform == "win32" else 0  # CREATE_NO_WINDOW: no console flash

mimetypes.add_type("video/mp4", ".mp4")
mimetypes.add_type("video/webm", ".webm")
mimetypes.add_type("image/jpeg", ".jpg")


def downloads_dir() -> Path:
    return clip_puller.DOWNLOAD_DIR


def shorts_dir() -> Path:
    return shorts.SHORTS_DIR


# ------------------------------------------------------------------ activity
class Activity:
    """Ring buffer of log lines shown in the app's activity panel."""

    def __init__(self, maxlen: int = 3000):
        self._lines: deque = deque(maxlen=maxlen)
        self._seq = 0
        self._lock = threading.Lock()

    def add(self, text: str, source: str = "app") -> None:
        text = str(text).rstrip("\r\n")
        if not text.strip():
            return
        with self._lock:
            self._seq += 1
            self._lines.append({"n": self._seq, "t": time.strftime("%H:%M:%S"),
                                "src": source, "text": text})

    def since(self, n: int) -> dict:
        with self._lock:
            return {"lines": [x for x in self._lines if x["n"] > n], "last": self._seq}


# --------------------------------------------------------------- job runners
class _LineSink:
    """Collects a subprocess's output (it uses \\r for progress) into lines."""

    def __init__(self, activity: Activity, source: str):
        self.activity = activity
        self.source = source
        self.buf = ""

    def feed(self, chunk: str) -> None:
        self.buf += chunk
        parts = re.split(r"[\r\n]", self.buf)
        self.buf = parts.pop()
        for p in parts:
            self.activity.add(p, self.source)

    def flush(self) -> None:
        if self.buf:
            self.activity.add(self.buf, self.source)
            self.buf = ""


def cli_command(*args: str) -> list[str]:
    """Command that runs the existing CLI with the same Python interpreter."""
    return [sys.executable, "-u", str(BASE_DIR / "clip_puller.py"), *args]


class Jobs:
    """Background work: pulls and watch mode run the existing CLI as a child
    process (so behaviour and output match the terminal exactly); Shorts run
    shorts.make_short in a thread."""

    def __init__(self, activity: Activity):
        self.activity = activity
        self.lock = threading.RLock()
        self.pull_proc: subprocess.Popen | None = None
        self.pull_info: dict = {"running": False}
        self.watch_proc: subprocess.Popen | None = None
        self.short_proc: subprocess.Popen | None = None
        self.watch_info: dict = {"running": False}
        self.short_info: dict = {"running": False}

    # ---- helpers
    @staticmethod
    def _alive(p: subprocess.Popen | None) -> bool:
        return p is not None and p.poll() is None

    def _spawn(self, cmd: list[str]) -> subprocess.Popen:
        env = dict(os.environ, PYTHONIOENCODING="utf-8", PYTHONUTF8="1", PYTHONUNBUFFERED="1")
        return subprocess.Popen(cmd, cwd=str(BASE_DIR), stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                                env=env, creationflags=NO_WINDOW)

    def _pump(self, proc: subprocess.Popen, source: str, on_done) -> None:
        sink = _LineSink(self.activity, source)
        try:
            while True:
                chunk = proc.stdout.read1(4096) if hasattr(proc.stdout, "read1") else proc.stdout.read(4096)
                if not chunk:
                    break
                sink.feed(chunk.decode("utf-8", "replace"))
        except Exception as e:
            debuglog.app_warn("subprocess output pump error (%s): %s", source, type(e).__name__)
        finally:
            try:
                proc.stdout.close()
            except Exception as e:
                debuglog.app_debug("subprocess stdout close skipped: %s", type(e).__name__)
        code = proc.wait()
        sink.flush()
        on_done(code)

    # ---- pull
    def start_pull(self, debug: bool = False) -> tuple[bool, str]:
        with self.lock:
            if self._alive(self.pull_proc):
                return False, "A pull is already running."
            if self._alive(self.watch_proc):
                return False, "Watch mode is running and pulls by itself. Stop Watch first to pull by hand."
            cmd = cli_command("pull") + (["--debug"] if debug else [])
            try:
                proc = self._spawn(cmd)
            except OSError as e:
                return False, f"Couldn't start the pull ({type(e).__name__})."
            self.pull_proc = proc
            self.pull_info = {"running": True, "debug": bool(debug), "started_at": time.time(),
                              "finished_at": None, "exit_code": None}
            self.activity.add("Pull started" + (" (with debug log)" if debug else "") + ".", "pull")
            threading.Thread(target=self._pump, args=(proc, "pull", self._pull_done), daemon=True).start()
            return True, "Pull started."

    def _pull_done(self, code: int) -> None:
        with self.lock:
            self.pull_info.update(running=False, finished_at=time.time(), exit_code=code)
        self.activity.add(_exit_text("Pull", code), "pull")

    # ---- watch
    def start_watch(self, every: float = 15.0, short: bool = False) -> tuple[bool, str]:
        with self.lock:
            if self._alive(self.watch_proc):
                return False, "Watch mode is already running."
            if self._alive(self.pull_proc):
                return False, "A pull is running right now. Wait for it to finish, then start Watch."
            every = max(5.0, float(every))
            cmd = cli_command("watch", "--every", f"{every:g}") + (["--short"] if short else [])
            try:
                proc = self._spawn(cmd)
            except OSError as e:
                return False, f"Couldn't start Watch ({type(e).__name__})."
            self.watch_proc = proc
            self.watch_info = {"running": True, "every": every, "short": bool(short),
                               "started_at": time.time(), "exit_code": None, "stopped_by_user": False}

            def done(code: int) -> None:
                with self.lock:
                    stopped = self.watch_info.get("stopped_by_user")
                    self.watch_info.update(running=False, exit_code=code)
                if stopped:
                    self.activity.add("Watch stopped.", "watch")
                else:
                    self.activity.add(_exit_text("Watch", code), "watch")
            threading.Thread(target=self._pump, args=(proc, "watch", done), daemon=True).start()
            return True, f"Watch started (every {every:g} min)."

    def stop_watch(self) -> tuple[bool, str]:
        with self.lock:
            if not self._alive(self.watch_proc):
                self.watch_info["running"] = False
                return False, "Watch mode isn't running."
            self.watch_info["stopped_by_user"] = True
            _stop_proc(self.watch_proc)
            self.watch_info["running"] = False
            return True, "Watch stopped."

    # ---- shorts
    def start_short(self, src: Path, start: float | None, length: float | None) -> tuple[bool, str]:
        with self.lock:
            if self.short_info.get("running"):
                return False, "A Short is already rendering. Wait for it to finish."
            if not shorts.find_ffmpeg():
                return False, ("ffmpeg wasn't found, so Shorts can't be made. Pulling clips still works. "
                               "Install it with: winget install Gyan.FFmpeg")
            self.short_info = {"running": True, "source": src.name, "started_at": time.time(),
                               "finished_at": None, "output": None, "error": None, "progress": 0.0}
        self.activity.add(f"Rendering 9:16 Short from {src.name} ...", "short")

        def _on_prog(pct: float) -> None:
            with self.lock:
                self.short_info["progress"] = round(float(pct), 1)

        def _on_proc(proc) -> None:
            with self.lock:
                self.short_proc = proc

        def work() -> None:
            try:
                out = shorts.make_short(src, start=start or None, length=length or None,
                                        progress=_on_prog, on_proc=_on_proc)
                with self.lock:
                    self.short_info.update(running=False, finished_at=time.time(), output=out.name, progress=100.0)
                self.activity.add(f"Short done: shorts\\{out.name}", "short")
            except Exception as e:  # FFmpegMissing, RuntimeError, FileNotFoundError
                msg = str(e).strip() or type(e).__name__
                debuglog.app_warn("Short render failed for %s: %s", src.name, msg.splitlines()[0])
                with self.lock:
                    self.short_info.update(running=False, finished_at=time.time(), error=msg)
                self.activity.add(f"Short failed: {msg.splitlines()[0]}", "short")
        threading.Thread(target=work, daemon=True).start()
        return True, "Rendering started."

    def snapshot(self) -> dict:
        with self.lock:
            pull = dict(self.pull_info, running=self._alive(self.pull_proc))
            watch = dict(self.watch_info, running=self._alive(self.watch_proc))
            return {"pull": pull, "watch": watch, "short": dict(self.short_info)}

    def busy(self) -> bool:
        with self.lock:
            return self._alive(self.pull_proc) or self._alive(self.watch_proc)

    def shutdown(self) -> None:
        with self.lock:
            for p in (self.pull_proc, self.watch_proc, self.short_proc):
                if self._alive(p):
                    _stop_proc(p)


def _stop_proc(p: subprocess.Popen) -> None:
    try:
        p.terminate()
        try:
            p.wait(timeout=5)
        except subprocess.TimeoutExpired:
            p.kill()
    except Exception as e:
        debuglog.app_debug("stop_proc skipped: %s", type(e).__name__)


def _exit_text(what: str, code: int) -> str:
    meaning = {0: "finished OK", 1: "finished with a problem (see above)", 3: "ffmpeg wasn't found",
               4: "sign-in needed (go to Account & Settings)", 5: "Sony is rate-limiting, wait ~15 min",
               6: "Sony changed something, send the newest log from logs\\",
               130: "stopped"}.get(code)
    if code is not None and code < 0:
        meaning = "stopped"
    return f"{what} {meaning or f'exited with code {code}'}."


# ------------------------------------------------------------------ messages
def _friendly_error(e: Exception) -> tuple[int, str]:
    if isinstance(e, psn_api.ClientRejected):
        return 502, "SIGN-IN PROBLEM: " + str(e)
    if isinstance(e, (psn_api.ReauthNeeded, psn_api.BadNPSSO)):
        return 401, "SIGN-IN NEEDED: " + str(e)
    if isinstance(e, psn_api.RateLimited):
        return 429, "SLOW DOWN: " + str(e)
    if isinstance(e, psn_api.EndpointChanged):
        return 502, "SONY CHANGED SOMETHING: " + str(e)
    if isinstance(e, shorts.FFmpegMissing):
        return 409, str(e)
    if isinstance(e, (psn_api.PSNError, token_store.TokenStoreError)):
        return 502, "ERROR: " + str(e)
    return 500, f"Unexpected problem ({type(e).__name__})."


class MessagesHub:
    """Lazily created messages client plus the background 'Pull All Clips' job."""

    def __init__(self, activity: "Activity"):
        self.activity = activity
        self.lock = threading.RLock()
        self._client: "messages.MessagesClient | None" = None
        self._thumb_cache: dict = {}
        self.pull_job: dict = {"running": False}
        self.save_lock = threading.Lock()
        self.stop_event = threading.Event()
        self.save_progress: dict = {}

    def client(self) -> "messages.MessagesClient":
        with self.lock:
            if self._client is None:
                self._client = messages.MessagesClient()
            return self._client

    def reset(self) -> None:
        with self.lock:
            self._client = None
            self._thumb_cache.clear()

    def shutdown(self) -> None:
        self.stop_event.set()

    def thumb(self, group_id: str, ugc_id: str | None, resource_id: str | None, full: bool = False):
        key = (group_id, ugc_id, resource_id, full)
        with self.lock:
            hit = self._thumb_cache.get(key)
        if hit:
            return hit
        mc = self.client()
        data = mc.image_full(group_id, ugc_id, resource_id) if full else mc.thumbnail(group_id, ugc_id, resource_id)
        with self.lock:
            if len(self._thumb_cache) > 300:
                self._thumb_cache.clear()
            self._thumb_cache[key] = data
        return data

    def start_pull_all(self, group_id: str, thread_id: str | None) -> tuple[bool, str]:
        with self.lock:
            if self.pull_job.get("running"):
                return False, "Pull All Clips is already running."
            self.stop_event.clear()
            self.pull_job = {"running": True, "group_id": group_id, "found": 0, "saved": 0, "skipped": 0,
                             "failed": 0, "scanned": 0, "error": None, "started_at": time.time(),
                             "finished_at": None, "saved_names": [], "seg_done": 0, "seg_total": 0}
        self.activity.add("Pull All Clips started for a conversation.", "messages")

        def work():
            job = self.pull_job
            try:
                mc = self.client()
                before = None
                todo = []
                for _ in range(messages.MAX_PULL_PAGES):
                    if self.stop_event.is_set():
                        break
                    page = mc.get_messages(group_id, thread_id, before=before, limit=50)
                    for m in page["messages"]:
                        job["scanned"] += 1
                        for a in m["attachments"]:
                            todo.append((a, m.get("sender") or "", m.get("time")))
                    if not page["more"]:
                        break
                    before = page["before"]
                job["found"] = len(todo)
                saved = messages.saved_index()
                seen = set()
                for a, sender, when in todo:
                    if self.stop_event.is_set():
                        break
                    if a["key"] in seen:
                        continue
                    seen.add(a["key"])
                    if a["key"] in saved:
                        job["skipped"] += 1
                        continue
                    try:
                        def _seg(done, total, j=job):
                            j["seg_done"], j["seg_total"] = done, total
                        job["seg_done"], job["seg_total"] = 0, 0
                        with self.save_lock:
                            p = messages.save_attachment(mc, group_id, a, sender, when, progress=_seg)
                        job["saved"] += 1
                        job["saved_names"].append(p.name)
                        self.activity.add(f"Saved {p.name} from messages.", "messages")
                    except Exception as e:
                        job["failed"] += 1
                        self.activity.add("Couldn't save a shared clip: " + _friendly_error(e)[1], "messages")
                self.activity.add(f"Pull All Clips done: {job['saved']} saved, {job['skipped']} already saved, "
                                  f"{job['failed']} failed.", "messages")
            except Exception as e:
                job["error"] = _friendly_error(e)[1]
                self.activity.add("Pull All Clips failed: " + job["error"], "messages")
            finally:
                job["running"] = False
                job["finished_at"] = time.time()
        threading.Thread(target=work, daemon=True).start()
        return True, "Pull All Clips started."


def _att_from_body(body: dict) -> dict:
    kind = "video" if body.get("kind") == "video" else "image"
    att = {"kind": kind}
    if body.get("ugc_id"):
        att["ugc_id"] = str(body["ugc_id"])
    elif body.get("resource_id"):
        att["resource_id"] = str(body["resource_id"])
    else:
        raise psn_api.PSNError("No clip or image selected.")
    att["key"] = messages.attachment_key(str(body.get("group_id") or ""), att)
    return att


# ------------------------------------------------------------------- library
def _parse_iso(s):
    if not s:
        return None
    try:
        d = datetime.fromisoformat(str(s).replace("Z", "+00:00"))
        return d if d.tzinfo else d.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def _state_index() -> tuple[dict, dict]:
    """Map resolved lower-case file path -> state entry. Read-only: unlike the
    CLI's load_state this never moves a damaged state file aside."""
    out: dict = {}
    sf = clip_puller.STATE_FILE
    try:
        st = json.loads(sf.read_text(encoding="utf-8")) if sf.exists() else {}
    except (OSError, ValueError):
        st = {}
    if not isinstance(st, dict):
        st = {}
    for cid, e in (st.get("downloaded") or {}).items():
        p = e.get("path") if isinstance(e, dict) else None
        if p:
            try:
                out[str(Path(p).resolve()).lower()] = dict(e, id=cid)
            except OSError as e:
                debuglog.app_debug("state path resolve skipped: %s", type(e).__name__)
    return out, st


def _media_kind(p: Path) -> str | None:
    s = p.suffix.lower()
    if s in VIDEO_EXT:
        return "video"
    if s in IMAGE_EXT:
        return "image"
    return None


def _game_from_name(name: str) -> str:
    m = re.match(r"^(.*?)_\d{4}-\d{2}-\d{2}_\d{2}-\d{2}-\d{2}_", name)
    return (m.group(1).replace("_", " ") if m else "")


def list_library() -> list[dict]:
    root = downloads_dir()
    idx, _ = _state_index()
    items = []
    if root.exists():
        for p in root.rglob("*"):
            if not p.is_file() or p.name.endswith((".part", ".tmp")):
                continue
            kind = _media_kind(p)
            if not kind:
                continue
            rel = p.relative_to(root).as_posix()
            stt = p.stat()
            e = idx.get(str(p.resolve()).lower(), {})
            uploaded = _parse_iso(e.get("uploaded"))
            expires = _parse_iso(e.get("expires"))
            days_left = None
            if expires:
                days_left = round((expires - datetime.now(timezone.utc)).total_seconds() / 86400, 1)
            items.append({
                "name": rel,
                "file": p.name,
                "kind": kind,
                "type": "video" if kind == "video" else "screenshot",
                "size": stt.st_size,
                "mtime": stt.st_mtime,
                "game": e.get("game") or _game_from_name(p.name),
                "uploaded": uploaded.astimezone().isoformat() if uploaded else None,
                "uploaded_ts": uploaded.timestamp() if uploaded else stt.st_mtime,
                "days_left": days_left,
                "in_subfolder": "/" in rel,
                "url": "/media/downloads/" + urllib.parse.quote(rel),
            })
    items.sort(key=lambda x: x["uploaded_ts"], reverse=True)
    return items


def list_shorts() -> list[dict]:
    root = shorts_dir()
    items = []
    if root.exists():
        for p in root.iterdir():
            if p.is_file() and p.suffix.lower() in VIDEO_EXT:
                stt = p.stat()
                items.append({"name": p.name, "size": stt.st_size, "mtime": stt.st_mtime,
                              "url": "/media/shorts/" + urllib.parse.quote(p.name)})
    items.sort(key=lambda x: x["mtime"], reverse=True)
    return items


def safe_media_path(area: str, rel: str) -> Path | None:
    """Resolve a media path and refuse anything outside downloads\\ or shorts\\."""
    roots = {"downloads": downloads_dir(), "shorts": shorts_dir()}
    root = roots.get(area)
    if root is None or not rel or "\x00" in rel:
        return None
    rel = rel.replace("\\", "/")
    if rel.startswith("/") or re.match(r"^[A-Za-z]:", rel):
        return None
    parts = rel.split("/")
    if any(part in ("", ".", "..") or ":" in part for part in parts):
        return None
    try:
        root_r = root.resolve()
        target = (root_r / Path(*parts)).resolve()
    except (OSError, ValueError):
        return None
    if target == root_r or root_r not in target.parents:
        return None
    if not target.is_file() or not _media_kind(target):
        return None
    return target


def resolve_clip(name: str) -> Path | None:
    """A Library/Shorts Studio clip name (relative to downloads\\)."""
    p = safe_media_path("downloads", name or "")
    if p is None or p.suffix.lower() not in VIDEO_EXT:
        return None
    return p


# -------------------------------------------------------------------- status
def account_status() -> dict:
    try:
        raw = token_store.load()
    except token_store.TokenStoreError as e:
        return {"signed_in": False, "problem": str(e), "days_left": None}
    if not raw:
        return {"signed_in": False, "problem": None, "days_left": None}
    t = Tokens.from_dict(raw)
    days = None
    if t.refresh_expires_at:
        days = max(0.0, (t.refresh_expires_at - time.time()) / 86400)
    expired = not t.refresh_valid()
    return {"signed_in": not expired, "expired": expired, "problem": None,
            "days_left": round(days, 1) if days is not None else None,
            "encrypted": bool(token_store.ENCRYPTED)}


def full_status(jobs: Jobs) -> dict:
    _, st = _state_index()
    lib = list_library()
    videos = sum(1 for x in lib if x["kind"] == "video")
    lp_d = _parse_iso(st.get("last_pull"))
    ff = shorts.find_ffmpeg()
    return {
        "version": VERSION,
        "account": account_status(),
        "downloads": {"total": len(lib), "videos": videos, "screenshots": len(lib) - videos,
                      "tracked": len(st.get("downloaded") or {})},
        "shorts_count": len(list_shorts()),
        "last_pull": lp_d.astimezone().isoformat() if lp_d else None,
        "ffmpeg": {"found": bool(ff), "path": ff},
        "jobs": jobs.snapshot(),
        "folders": {"app": str(BASE_DIR), "downloads": str(downloads_dir()),
                    "shorts": str(shorts_dir()), "logs": str(LOG_DIR)},
    }


# ------------------------------------------------------------------- sign-in
def do_signin(raw_code: str) -> tuple[int, dict]:
    """Same steps as CLI `setup`. The NPSSO code is never echoed or logged."""
    npsso = psn_api.npsso_from_input(raw_code or "")
    if not npsso:
        return 400, {"ok": False, "message": "Paste your NPSSO code first (the 64-character value, or the whole line)."}
    if not re.fullmatch(r"[A-Za-z0-9]{16,256}", npsso):
        return 400, {"ok": False, "message": ("That doesn't look like an NPSSO code. Copy only the value "
                                            "inside the quotes after \"npsso\": (or the whole line) and try again.")}
    try:
        client = PSNClient()
        tokens = client.exchange_npsso(npsso)
    except psn_api.BadNPSSO as e:
        return 400, {"ok": False, "message": "SIGN-IN NEEDED: " + str(e)}
    except psn_api.ClientRejected as e:
        return 502, {"ok": False, "message": "SIGN-IN PROBLEM: " + str(e)}
    except psn_api.RateLimited as e:
        return 429, {"ok": False, "message": "SLOW DOWN: " + str(e)}
    except psn_api.EndpointChanged as e:
        return 502, {"ok": False, "message": "SONY CHANGED SOMETHING: " + str(e)}
    except psn_api.PSNError as e:
        return 502, {"ok": False, "message": "ERROR: " + str(e)}
    except Exception as e:
        return 500, {"ok": False, "message": f"Unexpected problem while signing in ({type(e).__name__})."}
    finally:
        npsso = ""
        raw_code = ""
    try:
        token_store.save(tokens.to_dict())
    except token_store.TokenStoreError as e:
        return 500, {"ok": False, "message": f"Signed in, but the sign-in couldn't be saved: {e}"}
    where = "encrypted with Windows" if token_store.ENCRYPTED else "saved (not encrypted on this system)"
    days = (tokens.refresh_expires_at - time.time()) / 86400 if tokens.refresh_expires_at else None
    msg = f"Signed in. Your sign-in is {where}."
    if days:
        msg += f" It should keep working for about {days:.0f} days."
    gallery = None
    try:
        sess = clip_puller.Session(client)
        g = sess.call(client.list_gallery)
        v = sum(1 for c in g.captures if c.is_video)
        gallery = {"videos": v, "screenshots": len(g.captures) - v}
        msg += f" Your cloud has {v} video(s) and {len(g.captures) - v} screenshot(s) right now."
        if not g.captures:
            msg += (" If that seems wrong, check that Auto-Upload is on in the PS5 settings, then make a "
                    "new clip of 3 minutes or less.")
    except Exception as e:
        msg += f" (Couldn't check your cloud captures yet: {e})"
    return 200, {"ok": True, "message": msg, "gallery": gallery}


def open_folder(which: str) -> tuple[bool, str]:
    targets = {"downloads": downloads_dir(), "shorts": shorts_dir(), "logs": LOG_DIR, "app": BASE_DIR}
    p = targets.get(which)
    if p is None:
        return False, "Unknown folder."
    p.mkdir(parents=True, exist_ok=True)
    try:
        if sys.platform == "win32":
            os.startfile(str(p))  # type: ignore[attr-defined]
        elif sys.platform == "darwin":
            subprocess.Popen(["open", str(p)])
        else:
            subprocess.Popen(["xdg-open", str(p)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return True, f"Opened {p}"
    except Exception as e:
        return False, f"Couldn't open the folder ({type(e).__name__}): {p}"


# -------------------------------------------------------------------- server
class AppServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = sys.platform != "win32"

    def __init__(self, addr, handler, token: str):
        super().__init__(addr, handler)
        self.token = token
        self.activity = Activity()
        self.jobs = Jobs(self.activity)
        self.msgs = MessagesHub(self.activity)
        self.quit_event = threading.Event()
        self.auto_quit = False
        self.client_seen = False
        self.last_ping = time.monotonic()
        self.bye_at: float | None = None

    def handle_error(self, request, client_address):
        # Browsers drop video connections while seeking; that is normal, not an error.
        exc = sys.exc_info()[1]
        if isinstance(exc, (ConnectionResetError, ConnectionAbortedError, BrokenPipeError, TimeoutError)):
            return
        super().handle_error(request, client_address)


class Handler(BaseHTTPRequestHandler):
    server_version = "CLIPPA/" + VERSION
    sys_version = ""
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):  # keep the console quiet
        pass

    # ---- plumbing
    def _host_ok(self) -> bool:
        host = (self.headers.get("Host") or "").strip().lower()
        port = self.server.server_address[1]
        return host in (f"127.0.0.1:{port}", f"localhost:{port}", "127.0.0.1", "localhost")

    def _send(self, code: int, body: bytes, ctype: str, extra: dict | None = None) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _json(self, code: int, obj) -> None:
        self._send(code, json.dumps(obj, ensure_ascii=False).encode("utf-8"),
                   "application/json; charset=utf-8")

    def _body_json(self) -> dict | None:
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            return None
        if n < 0 or n > 64 * 1024:
            return None
        raw = self.rfile.read(n) if n else b"{}"
        try:
            d = json.loads(raw.decode("utf-8") or "{}")
        except ValueError:
            return None
        return d if isinstance(d, dict) else None

    def _token_ok(self) -> bool:
        got = self.headers.get("X-App-Token") or ""
        return hmac.compare_digest(got.encode("utf-8"), self.server.token.encode("utf-8"))

    # ---- routes
    def do_HEAD(self):
        self.do_GET()

    def do_GET(self):
        try:
            if not self._host_ok():
                return self._json(403, {"ok": False, "message": "Forbidden host."})
            url = urllib.parse.urlsplit(self.path)
            path = url.path
            q = urllib.parse.parse_qs(url.query)
            if path in ("/", "/index.html"):
                return self._serve_index()
            if path.startswith("/ui/"):
                return self._serve_static(path[4:])
            if path == "/api/health":
                return self._json(200, {"ok": True, "app": "CLIPPA", "version": VERSION})
            if path == "/api/status":
                return self._json(200, full_status(self.server.jobs))
            if path == "/api/library":
                return self._json(200, {"items": list_library()})
            if path == "/api/shorts":
                return self._json(200, {"items": list_shorts(), "job": self.server.jobs.snapshot()["short"]})
            if path == "/api/activity":
                try:
                    since = int((q.get("since") or ["0"])[0])
                except ValueError:
                    since = 0
                d = self.server.activity.since(since)
                d["jobs"] = self.server.jobs.snapshot()
                return self._json(200, d)
            if path == "/api/messages/groups":
                return self._messages_call(lambda: {"groups": self.server.msgs.client().list_groups()})
            if path == "/api/messages/thread":
                gid = (q.get("group") or [""])[0]
                tid = (q.get("thread") or [""])[0] or None
                before = (q.get("before") or [""])[0] or None
                return self._messages_call(lambda: self.server.msgs.client().get_messages(gid, tid, before))
            if path == "/api/messages/pull-all":
                return self._json(200, {"job": dict(self.server.msgs.pull_job),
                                        "saving": dict(self.server.msgs.save_progress)})
            if path in ("/api/messages/thumb", "/api/messages/image"):
                gid = (q.get("g") or [""])[0]
                uid = (q.get("u") or [""])[0] or None
                rid = (q.get("r") or [""])[0] or None
                try:
                    data, mime = self.server.msgs.thumb(gid, uid, rid, full=path.endswith("/image"))
                except Exception as e:
                    code, msg = _friendly_error(e)
                    return self._json(code, {"ok": False, "message": msg})
                return self._send(200, data, mime, {"Cache-Control": "private, max-age=3600"})
            if path.startswith("/media/msgcache/"):
                name = urllib.parse.unquote(path[len("/media/msgcache/"):])
                if not re.fullmatch(r"[0-9a-f]{20}\.mp4", name):
                    return self._json(404, {"ok": False, "message": "Not found."})
                return self._serve_file(messages.cache_dir() / name)
            if path.startswith("/media/"):
                rest = urllib.parse.unquote(path[len("/media/"):])
                area, _, rel = rest.partition("/")
                return self._serve_media(area, rel)
            if path == "/favicon.ico":
                return self._send(204, b"", "image/x-icon")
            return self._json(404, {"ok": False, "message": "Not found."})
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            return None
        except Exception as e:
            debuglog.app_error("GET handler error on %s: %s", self.path, type(e).__name__)
            try:
                return self._json(500, {"ok": False, "message": f"Server error ({type(e).__name__})."})
            except Exception:
                return None

    def do_POST(self):
        try:
            if not self._host_ok():
                return self._json(403, {"ok": False, "message": "Forbidden host."})
            # Always drain the body first so the connection stays usable.
            body = self._body_json()
            url = urllib.parse.urlsplit(self.path)
            path = url.path
            q = urllib.parse.parse_qs(url.query)
            beacon_ok = (path == "/api/client/bye" and
                         hmac.compare_digest((q.get("t") or [""])[0].encode("utf-8"),
                                             self.server.token.encode("utf-8")))
            if not self._token_ok() and not beacon_ok:
                return self._json(403, {"ok": False, "message": "Missing or wrong app token. Reopen the app window."})
            origin = self.headers.get("Origin")
            if origin:
                o = urllib.parse.urlsplit(origin)
                port = self.server.server_address[1]
                if o.hostname not in ("127.0.0.1", "localhost") or o.port != port:
                    return self._json(403, {"ok": False, "message": "Forbidden origin."})
            if body is None and path != "/api/client/bye":
                return self._json(400, {"ok": False, "message": "Bad request body."})
            body = body or {}
            jobs = self.server.jobs
            act = self.server.activity

            if path == "/api/client/ping":
                self.server.client_seen = True
                self.server.last_ping = time.monotonic()
                self.server.bye_at = None
                return self._json(200, {"ok": True})

            if path == "/api/client/bye":
                if self.server.client_seen:
                    self.server.bye_at = time.monotonic()
                return self._json(200, {"ok": True})

            if path == "/api/pull":
                ok, msg = jobs.start_pull(bool(body.get("debug")))
                return self._json(200 if ok else 409, {"ok": ok, "message": msg})

            if path == "/api/watch/start":
                try:
                    every = float(body.get("every", 15))
                except (TypeError, ValueError):
                    return self._json(400, {"ok": False, "message": "Interval must be a number of minutes."})
                if every < 5 or every > 1440:
                    return self._json(400, {"ok": False, "message": "Interval must be between 5 and 1440 minutes."})
                ok, msg = jobs.start_watch(every, bool(body.get("short")))
                if ok:
                    act.add(msg, "watch")
                return self._json(200 if ok else 409, {"ok": ok, "message": msg})

            if path == "/api/watch/stop":
                ok, msg = jobs.stop_watch()
                return self._json(200 if ok else 409, {"ok": ok, "message": msg})

            if path == "/api/short":
                src = resolve_clip(str(body.get("name") or ""))
                if src is None:
                    return self._json(400, {"ok": False, "message": "Pick a video from your downloads first."})
                vals = {}
                for key in ("start", "length"):
                    v = body.get(key)
                    if v in (None, ""):
                        vals[key] = None
                        continue
                    try:
                        f = float(v)
                    except (TypeError, ValueError):
                        return self._json(400, {"ok": False, "message": f"{key.capitalize()} must be a number of seconds."})
                    if f < 0 or f != f:
                        return self._json(400, {"ok": False, "message": f"{key.capitalize()} can't be negative."})
                    vals[key] = f
                if vals["length"] is not None and vals["length"] == 0:
                    vals["length"] = None
                ok, msg = jobs.start_short(src, vals["start"], vals["length"])
                return self._json(200 if ok else 409, {"ok": ok, "message": msg})

            if path == "/api/signin":
                if jobs.busy():
                    return self._json(409, {"ok": False, "message": "A pull or Watch is running. Stop it before signing in again."})
                code, res = do_signin(str(body.get("npsso") or ""))
                act.add("Sign-in: " + ("connected." if res.get("ok") else "failed."), "account")
                self.server.msgs.reset()
                return self._json(code, res)

            if path == "/api/signout":
                if jobs.busy():
                    return self._json(409, {"ok": False, "message": "A pull or Watch is running. Stop it before signing out."})
                had = token_store.clear()
                self.server.msgs.reset()
                act.add("Signed out." if had else "No saved sign-in to remove.", "account")
                return self._json(200, {"ok": True, "message": (
                    "Saved sign-in deleted. To fully revoke it, also sign out of playstation.com in your browser."
                    if had else "No saved sign-in.")})

            if path == "/api/open-folder":
                ok, msg = open_folder(str(body.get("which") or ""))
                return self._json(200 if ok else 400, {"ok": ok, "message": msg})

            if path == "/api/messages/save":
                try:
                    gid = str(body.get("group_id") or "")
                    att = _att_from_body(body)
                    preview = bool(body.get("preview")) and att["kind"] == "video"
                    hub = self.server.msgs
                    mc = hub.client()
                    key = att["key"]
                    def _prog(done, total, k=key):
                        hub.save_progress[k] = {"done": done, "total": total}
                    try:
                        with hub.save_lock:
                            p = messages.save_attachment(mc, gid, att, str(body.get("sender") or ""),
                                                         body.get("time") or None, preview_only=preview,
                                                         progress=_prog)
                    finally:
                        hub.save_progress.pop(key, None)
                except Exception as e:
                    code, msg = _friendly_error(e)
                    return self._json(code, {"ok": False, "message": msg})
                if preview:
                    return self._json(200, {"ok": True, "preview_url": "/media/msgcache/" + p.name})
                act.add(f"Saved {p.name} from messages.", "messages")
                try:
                    rel = p.relative_to(downloads_dir()).as_posix()
                except ValueError:
                    rel = p.name
                return self._json(200, {"ok": True, "message": f"Saved to downloads\\{p.name}", "name": rel,
                                        "kind": att["kind"]})

            if path == "/api/messages/send":
                gid = str(body.get("group_id") or "")
                tid = str(body.get("thread_id") or "") or None
                if not gid:
                    return self._json(400, {"ok": False, "message": "Pick a conversation first."})
                try:
                    text = messages.clean_body(body.get("body"))
                except psn_api.PSNError as e:
                    return self._json(400, {"ok": False, "message": str(e)})
                try:
                    sent = messages.send_with_session(self.server.msgs.client(), gid, tid, text)
                except Exception as e:
                    code, msg = _friendly_error(e)
                    return self._json(code, {"ok": False, "message": msg,
                                             "uncertain": isinstance(e, messages.SendUncertain)})
                act.add("Sent a message in a conversation.", "messages")
                return self._json(200, {"ok": True, "message": "Sent.", "sent": sent})

            if path == "/api/messages/pull-all":
                gid = str(body.get("group_id") or "")
                if not gid:
                    return self._json(400, {"ok": False, "message": "Pick a conversation first."})
                ok, msg = self.server.msgs.start_pull_all(gid, str(body.get("thread_id") or "") or None)
                return self._json(200 if ok else 409, {"ok": ok, "message": msg})

            if path == "/api/quit":
                act.add("Quit requested.", "app")
                self.server.quit_event.set()
                return self._json(200, {"ok": True, "message": "CLIPPA is closing."})

            return self._json(404, {"ok": False, "message": "Not found."})
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            return None
        except Exception as e:
            debuglog.app_error("GET handler error on %s: %s", self.path, type(e).__name__)
            try:
                return self._json(500, {"ok": False, "message": f"Server error ({type(e).__name__})."})
            except Exception:
                return None

    def _messages_call(self, fn):
        try:
            d = fn()
        except Exception as e:
            code, msg = _friendly_error(e)
            return self._json(code, {"ok": False, "message": msg})
        d["ok"] = True
        return self._json(200, d)

    # ---- files
    def _serve_index(self):
        p = UI_DIR / "index.html"
        if not p.is_file():
            return self._send(500, b"ui/index.html is missing.", "text/plain; charset=utf-8")
        html = p.read_text(encoding="utf-8").replace("__APP_TOKEN__", self.server.token)
        self._send(200, html.encode("utf-8"), "text/html; charset=utf-8", {
            "Content-Security-Policy": "default-src 'self'; img-src 'self' data:; media-src 'self'; "
                                       "style-src 'self' 'unsafe-inline'; script-src 'self' 'unsafe-inline'; "
                                       "frame-ancestors 'none'"})

    def _serve_static(self, rel: str):
        rel = urllib.parse.unquote(rel)
        if not re.fullmatch(r"[A-Za-z0-9_\-./]+", rel) or ".." in rel.split("/"):
            return self._json(404, {"ok": False, "message": "Not found."})
        p = (UI_DIR / rel).resolve()
        if UI_DIR.resolve() not in p.parents or not p.is_file():
            return self._json(404, {"ok": False, "message": "Not found."})
        ctype = mimetypes.guess_type(p.name)[0] or "application/octet-stream"
        return self._send(200, p.read_bytes(), ctype)

    def _serve_media(self, area: str, rel: str):
        p = safe_media_path(area, rel)
        if p is None:
            return self._json(404, {"ok": False, "message": "File not found."})
        return self._serve_file(p)

    def _serve_file(self, p: Path):
        if not p.is_file():
            return self._json(404, {"ok": False, "message": "File not found."})
        size = p.stat().st_size
        ctype = mimetypes.guess_type(p.name)[0] or "application/octet-stream"
        start, end = 0, size - 1
        status = 200
        rng = self.headers.get("Range")
        if rng and size > 0:
            m = re.fullmatch(r"\s*bytes=(\d*)-(\d*)\s*", rng)
            if m and (m.group(1) or m.group(2)):
                if m.group(1):
                    start = int(m.group(1))
                    end = int(m.group(2)) if m.group(2) else size - 1
                    end = min(end, size - 1)
                else:  # suffix range: last N bytes
                    n = int(m.group(2))
                    start = max(0, size - n)
                    end = size - 1
                if start >= size or start > end:
                    self.send_response(416)
                    self.send_header("Content-Range", f"bytes */{size}")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return None
                status = 206
        length = max(0, end - start + 1)
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(length))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Cache-Control", "no-cache")
        if status == 206:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.end_headers()
        if self.command == "HEAD":
            return None
        with open(p, "rb") as f:
            f.seek(start)
            left = length
            while left > 0:
                chunk = f.read(min(256 * 1024, left))
                if not chunk:
                    break
                self.wfile.write(chunk)
                left -= len(chunk)
        return None


# -------------------------------------------------------------------- launch
def make_server(port: int | None = None, token: str | None = None) -> AppServer:
    token = token or secrets.token_urlsafe(32)
    if port is None:
        try:
            return AppServer(("127.0.0.1", DEFAULT_PORT), Handler, token)
        except OSError:
            return AppServer(("127.0.0.1", 0), Handler, token)
    return AppServer(("127.0.0.1", port), Handler, token)


def find_app_browser() -> str | None:
    """Microsoft Edge first, then Google Chrome (Windows install paths, then PATH)."""
    cands: list[str] = []
    if sys.platform == "win32":
        for env in ("ProgramFiles(x86)", "ProgramFiles", "LOCALAPPDATA"):
            base = os.environ.get(env)
            if base:
                cands.append(os.path.join(base, "Microsoft", "Edge", "Application", "msedge.exe"))
        for env in ("ProgramFiles", "ProgramFiles(x86)", "LOCALAPPDATA"):
            base = os.environ.get(env)
            if base:
                cands.append(os.path.join(base, "Google", "Chrome", "Application", "chrome.exe"))
    for c in cands:
        if Path(c).is_file():
            return c
    names = (["msedge", "msedge.exe", "chrome", "chrome.exe"] if sys.platform == "win32"
             else ["microsoft-edge", "google-chrome", "google-chrome-stable", "chromium", "chromium-browser"])
    for n in names:
        w = shutil.which(n)
        if w:
            return w
    return None


def lock_file() -> Path:
    return clip_puller.DATA_DIR / "app.lock"


def probe_existing_instance(lp: Path | None = None) -> str | None:
    """If another CLIPPA instance is alive on its locked port, return its URL."""
    lp = lp or lock_file()
    if not lp.is_file():
        return None
    try:
        info = json.loads(lp.read_text(encoding="utf-8"))
        port = int(info.get("port") or 0)
    except (OSError, ValueError, TypeError):
        lp.unlink(missing_ok=True)
        return None
    if port <= 0 or port > 65535:
        lp.unlink(missing_ok=True)
        return None
    conn = None
    try:
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=1.5)
        conn.request("GET", "/api/health")
        resp = conn.getresponse()
        body = json.loads(resp.read().decode("utf-8", "replace"))
        if resp.status == 200 and body.get("ok") and body.get("app") == "CLIPPA":
            return f"http://127.0.0.1:{port}/"
    except Exception as e:
        debuglog.app_debug("stale app.lock probe failed (port %s): %s", port, type(e).__name__)
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass
    try:
        lp.unlink(missing_ok=True)
    except OSError as e:
        debuglog.app_debug("couldn't remove stale app.lock: %s", type(e).__name__)
    return None


def write_app_lock(port: int, lp: Path | None = None) -> None:
    lp = lp or lock_file()
    try:
        lp.parent.mkdir(parents=True, exist_ok=True)
        lp.write_text(json.dumps({"pid": os.getpid(), "port": int(port), "started": time.time()}),
                      encoding="utf-8")
    except OSError as e:
        debuglog.app_warn("couldn't write app.lock: %s", type(e).__name__)


def clear_app_lock(lp: Path | None = None) -> None:
    lp = lp or lock_file()
    try:
        if lp.is_file():
            info = json.loads(lp.read_text(encoding="utf-8"))
            if info.get("pid") == os.getpid():
                lp.unlink(missing_ok=True)
    except (OSError, ValueError) as e:
        debuglog.app_debug("couldn't clear app.lock: %s", type(e).__name__)


def open_app_window(url: str) -> str:
    exe = find_app_browser()
    if exe:
        profile = Path(os.environ.get("LOCALAPPDATA") or Path.home()) / "CLIPPA" / "browser"
        try:
            profile.mkdir(parents=True, exist_ok=True)
            subprocess.Popen([exe, f"--app={url}", "--window-size=1180,780",
                              f"--user-data-dir={profile}", "--no-first-run",
                              "--no-default-browser-check"],
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            return exe
        except OSError as e:
            debuglog.app_warn("app browser launch failed, falling back: %s", type(e).__name__)
    webbrowser.open(url)
    return "default browser"


BYE_GRACE_S = 5.5
HEARTBEAT_TIMEOUT_S = 18.0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="app_ui", description="CLIPPA desktop app")
    ap.add_argument("--no-browser", action="store_true", help="start the server without opening a window")
    ap.add_argument("--port", type=int, default=None, help="port on 127.0.0.1 (default 8765, else any free port)")
    ap.add_argument("--version", action="version", version=f"CLIPPA {VERSION}")
    args = ap.parse_args(argv)

    debuglog.init_app_log(LOG_DIR)

    if args.port is None:
        existing = probe_existing_instance()
        if existing:
            debuglog.app_info("CLIPPA already running at %s; reusing window", existing)
            print(f"CLIPPA is already running at {existing}", flush=True)
            if not args.no_browser:
                open_app_window(existing)
            return 0

    try:
        server = make_server(args.port)
    except OSError as e:
        _show_startup_error(f"Couldn't start CLIPPA on 127.0.0.1 ({e}).")
        return 1
    port = server.server_address[1]
    url = f"http://127.0.0.1:{port}/"
    if args.port is None:
        write_app_lock(port)
    server.auto_quit = not args.no_browser
    debuglog.app_info("CLIPPA %s started on 127.0.0.1:%d (auto_quit=%s)", VERSION, port, server.auto_quit)

    t = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.3}, daemon=True)
    t.start()
    print(f"CLIPPA {VERSION} app running at {url} (this PC only)", flush=True)
    if not args.no_browser:
        print(f"Opening the app window ({open_app_window(url)}) ...", flush=True)
    else:
        print("Press Ctrl+C to stop.", flush=True)

    def _term(*_a):
        server.quit_event.set()
    try:
        signal.signal(signal.SIGTERM, _term)
    except (ValueError, OSError) as e:
        debuglog.app_debug("SIGTERM handler skipped: %s", type(e).__name__)
    try:
        while not server.quit_event.wait(0.5):
            if server.auto_quit and server.client_seen:
                now = time.monotonic()
                if server.bye_at is not None and (now - server.bye_at) >= BYE_GRACE_S and server.last_ping < server.bye_at:
                    debuglog.app_info("app window closed; shutting down")
                    server.quit_event.set()
                    break
                if (now - server.last_ping) >= HEARTBEAT_TIMEOUT_S:
                    debuglog.app_info("client heartbeat timed out; shutting down")
                    server.quit_event.set()
                    break
    except KeyboardInterrupt:
        debuglog.app_info("keyboard interrupt; shutting down")
    finally:
        server.msgs.shutdown()
        server.jobs.shutdown()
        server.shutdown()
        server.server_close()
        if args.port is None:
            clear_app_lock()
        debuglog.app_info("CLIPPA %s closed", VERSION)
    print("CLIPPA closed.", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
