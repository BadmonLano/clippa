"""CLIPPA: back up your PS5 cloud captures to this PC, and turn clips into 9:16 Shorts.

Unofficial. Not affiliated with, endorsed or sponsored by Sony Interactive Entertainment.
Usage:
  python clip_puller.py setup            sign in (paste your NPSSO code)
  python clip_puller.py pull [--short]   download every new capture once
  python clip_puller.py watch [--every 15] [--short]   keep pulling every N minutes
  python clip_puller.py short [FILE] [--start S] [--length S]   make a 9:16 Short
  python clip_puller.py status           show sign-in and download stats
  python clip_puller.py signout          delete the saved sign-in
Add --debug to any command to write a sanitized log (no tokens) into logs\\.
"""
from __future__ import annotations

import argparse
import getpass
import json
import os
import re
import sys
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

VERSION = "1.5.0"
BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / "data"
STATE_FILE = DATA_DIR / "state.json"
DOWNLOAD_DIR = BASE_DIR / "downloads"
WARN_DAYS = 3

for _s in (sys.stdout, sys.stderr):
    if _s is None or not hasattr(_s, "reconfigure"):
        continue
    try:
        _s.reconfigure(errors="replace")
    except Exception:
        pass

try:
    import requests  # noqa: F401
except ImportError:
    print("The 'requests' package is missing. Run:  python -m pip install -r requirements.txt")
    sys.exit(2)

import debuglog  # noqa: E402
import psn_api  # noqa: E402
import shorts  # noqa: E402
import token_store  # noqa: E402
from psn_api import PSNClient, PSNError, ReauthNeeded, Tokens  # noqa: E402

_WIN_BAD = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
_RESERVED = {"CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10)), *(f"LPT{i}" for i in range(1, 10))}


# ------------------------------------------------------------------ helpers
def safe_name(name: str, limit: int = 80) -> str:
    n = _WIN_BAD.sub("", name or "").replace("\u2122", "").replace("\u00ae", "").replace("\u00a9", "")
    n = re.sub(r"\s+", " ", n).strip().rstrip(". ")
    if not n:
        n = "Unknown Game"
    if n.split(".")[0].upper() in _RESERVED:
        n = "_" + n
    return n[:limit].rstrip(". ")


def file_slug(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9]+", "_", safe_name(name)).strip("_")[:40] or "game"


def guess_ext(cap: psn_api.Capture, content_type: str = "") -> str:
    path = cap.url.split("?")[0].lower()
    for ext in (".mp4", ".webm", ".jpg", ".jpeg", ".png", ".webp"):
        if path.endswith(ext):
            return ".jpg" if ext == ".jpeg" else ext
    ft = (cap.file_type or content_type or "").lower()
    if "png" in ft:
        return ".png"
    if "webp" in ft:
        return ".webp"
    if "jp" in ft:
        return ".jpg"
    if "mp4" in ft or "video" in ft:
        return ".mp4"
    return ".mp4" if cap.is_video else ".jpg"


def target_path(cap: psn_api.Capture, ext: str, root: Path | None = None) -> Path:
    root = root or DOWNLOAD_DIR
    when = (cap.uploaded or datetime.now(timezone.utc)).astimezone()
    short_id = re.sub(r"[^A-Za-z0-9]", "", cap.id)[-8:] or "noid"
    fname = f"{file_slug(cap.game)}_{when:%Y-%m-%d_%H-%M-%S}_{short_id}{ext}"
    # v1.1: flat folder - everything lands directly in downloads\, no per-game subfolders.
    return root / fname


def free_target_path(cap: psn_api.Capture, ext: str, st: dict, root: Path | None = None) -> Path:
    """target_path, but never overwrite a different capture's file. If the name is
    taken by a file that belongs to another id in state, add _2, _3, ..."""
    path = target_path(cap, ext, root)
    owners = {str(Path(v.get("path", "")).resolve()).lower()
              for k, v in st.get("downloaded", {}).items() if k != cap.id}

    def taken(p: Path) -> bool:
        return str(p.resolve()).lower() in owners
    if not taken(path):
        return path
    n = 2
    while True:
        alt = path.with_name(f"{path.stem}_{n}{path.suffix}")
        if not taken(alt):
            return alt
        n += 1


def fmt_days(cap: psn_api.Capture) -> str:
    d = cap.days_left()
    if d is None:
        return "expiry unknown"
    if d <= 0:
        return "EXPIRED"
    approx = "~" if cap.expires_estimated else ""
    if d < 1:
        return f"{approx}{d * 24:.0f}h left"
    return f"{approx}{d:.1f} days left"


def load_state(path: Path | None = None) -> dict:
    path = path or STATE_FILE
    if path.exists():
        try:
            st = json.loads(path.read_text(encoding="utf-8"))
            st.setdefault("downloaded", {})
            return st
        except (OSError, ValueError):
            bak = path.with_suffix(".corrupt.json")
            path.replace(bak)
            print(f"  (state file was damaged; moved to {bak.name} and starting fresh)")
    return {"version": 1, "downloaded": {}}


_state_tls = threading.local()
STATE_LOCK_STALE_S = 60.0


@contextmanager
def state_lock(path: Path | None = None, timeout: float = 15.0):
    """Cross-process lock around state.json using an atomic lock file."""
    path = path or STATE_FILE
    depth = getattr(_state_tls, "depth", 0)
    if depth > 0:
        _state_tls.depth = depth + 1
        try:
            yield
        finally:
            _state_tls.depth -= 1
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = path.with_name(path.stem + ".lock")
    deadline = time.monotonic() + timeout
    acquired = False
    while True:
        try:
            fd = os.open(str(lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            try:
                os.write(fd, f"{os.getpid()} {time.time():.0f}\n".encode("ascii"))
            finally:
                os.close(fd)
            acquired = True
            break
        except FileExistsError:
            try:
                age = time.time() - lock_path.stat().st_mtime
                if age > STATE_LOCK_STALE_S:
                    lock_path.unlink(missing_ok=True)
                    debuglog.app_warn("removed stale state.lock (age %.1fs)", age)
                    continue
            except OSError:
                continue
            if time.monotonic() >= deadline:
                debuglog.app_warn("state.lock wait timed out after %.1fs; proceeding", timeout)
                break
            time.sleep(0.05)
    _state_tls.depth = 1
    try:
        yield
    finally:
        _state_tls.depth = 0
        if acquired:
            try:
                lock_path.unlink(missing_ok=True)
            except OSError as e:
                debuglog.app_debug("couldn't remove state.lock: %s", type(e).__name__)


def save_state(st: dict, path: Path | None = None) -> None:
    path = path or STATE_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    with state_lock(path):
        tmp = path.with_name(f"{path.stem}.{os.getpid()}.{threading.get_ident()}.tmp")
        try:
            tmp.write_text(json.dumps(st, indent=2, ensure_ascii=False), encoding="utf-8")
            os.replace(tmp, path)
        finally:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass


def update_state(fn, path: Path | None = None) -> dict:
    """Atomically load, mutate via fn(st), and save state.json under state_lock."""
    path = path or STATE_FILE
    with state_lock(path):
        st = load_state(path)
        fn(st)
        save_state(st, path)
        return st


class Session:
    """Holds tokens, refreshes them and saves them back encrypted."""

    def __init__(self, client: PSNClient):
        self.client = client
        raw = token_store.load()
        if not raw:
            raise ReauthNeeded("You're not signed in yet. Choose Set up / Sign in first "
                               "(or run: python clip_puller.py setup).")
        self.tokens = Tokens.from_dict(raw)

    def access(self, force: bool = False) -> str:
        new, changed = self.client.ensure_fresh(self.tokens, force=force)
        if changed:
            self.tokens = new
            token_store.save(new.to_dict())
            debuglog.debug("access token refreshed and saved")
        return self.tokens.access_token

    def call(self, fn, *a, **kw):
        """Run fn(access_token, ...) and retry once with a forced refresh on 401."""
        try:
            return fn(self.access(), *a, **kw)
        except psn_api.TokenRejected:
            if not self.tokens.refresh_valid():
                raise ReauthNeeded(psn_api.MSG_REAUTH) from None
            debuglog.debug("token rejected, forcing one refresh")
            try:
                return fn(self.access(force=True), *a, **kw)
            except psn_api.TokenRejected as e:
                if e.status == 403:
                    raise psn_api.Forbidden(
                        f"{e} even right after a fresh sign-in token. Your sign-in works, but Sony "
                        "won't let this token read captures; they may have changed the required "
                        "scope. Try Set up / Sign in once more; if it repeats, run with --debug "
                        "and send the log.") from None
                raise ReauthNeeded(psn_api.MSG_REAUTH) from None


# ----------------------------------------------------------------- commands
def cmd_setup(args) -> int:
    print("\n=== Sign in ===")
    print("1. In your web browser, sign in at https://www.playstation.com")
    print(f"2. In the SAME browser open: {psn_api.SSOCOOKIE_URL}")
    print('   You will see something like {"npsso":"AbC123..."}')
    print("3. Copy the 64-character value (or the whole line) and paste it below.")
    print("   Treat it like a password: never share it or post it anywhere.\n")
    raw = args.npsso or os.environ.get("CLIP_PULLER_NPSSO") or ""
    if not raw:
        try:
            raw = getpass.getpass("Paste NPSSO (hidden, press Enter when done): ")
        except (EOFError, KeyboardInterrupt):
            print("\nCancelled.")
            return 1
    npsso = psn_api.npsso_from_input(raw)
    print(f"  Got {len(npsso)} characters. Talking to Sony...")
    client = PSNClient()
    tokens = client.exchange_npsso(npsso)
    token_store.save(tokens.to_dict())
    del npsso, raw
    where = "encrypted with Windows DPAPI" if token_store.ENCRYPTED else "NOT encrypted (non-Windows)"
    days = (tokens.refresh_expires_at - time.time()) / 86400 if tokens.refresh_expires_at else None
    print(f"  Signed in. Sign-in saved to data\\tokens.dat ({where}).")
    if days:
        print(f"  It should keep working for about {days:.0f} days, then you'll sign in again.")
    print("  Checking your cloud captures...")
    sess = Session(client)
    g = sess.call(client.list_gallery)
    v = sum(1 for c in g.captures if c.is_video)
    print(f"  Works: {v} video(s) and {len(g.captures) - v} screenshot(s) in your cloud right now.")
    if not g.captures:
        print("  (Empty? Turn on PS5 Settings > Captures and Broadcasts > Captures > Auto-Upload,\n"
              "   then make a NEW clip of 3 minutes or less and wait a minute.)")
    return 0


def pull_once(args, client: PSNClient | None = None, sess: Session | None = None) -> dict:
    client = client or PSNClient()
    sess = sess or Session(client)
    st = load_state()
    done = st["downloaded"]
    stamp = datetime.now().astimezone().strftime("%I:%M %p %Z").lstrip("0")
    print(f"\n[{stamp}] Checking your cloud captures...")
    g = sess.call(client.list_gallery)
    vids = sum(1 for c in g.captures if c.is_video)
    print(f"  Cloud has {vids} video(s), {len(g.captures) - vids} screenshot(s).")
    if not g.captures:
        print("  Nothing in the cloud. Is Auto-Upload on? (see README)")
    stats = {"new": 0, "skipped": 0, "failed": 0, "waiting": 0, "shorts": 0, "urgent": 0}
    caps = sorted(g.captures, key=lambda c: c.uploaded or datetime.min.replace(tzinfo=timezone.utc))
    for cap in caps:
        kind = "clip " if cap.is_video else "photo"
        label = f"{kind} {safe_name(cap.game)[:34]:<34} {fmt_days(cap):>16}"
        d = cap.days_left()
        if cap.id in done and Path(done[cap.id].get("path", "")).exists():
            stats["skipped"] += 1
            if args.verbose:
                print(f"  =  {label}  already saved")
            continue
        if d is not None and d <= WARN_DAYS:
            stats["urgent"] += 1
        warn = "  !! WARNING: Sony deletes this soon" if d is not None and d <= WARN_DAYS else ""
        if not cap.ready:
            stats["waiting"] += 1
            print(f"  .. {label}  not downloadable: {cap.not_ready_reason}{warn}")
            continue
        try:
            path = download(client, sess, g, cap, st)
        except PSNError as e:
            stats["failed"] += 1
            print(f"  XX {label}  download failed: {e}{warn}")
            continue
        entry = {"path": str(path), "game": cap.game, "type": "video" if cap.is_video else "screenshot",
                 "uploaded": cap.uploaded.isoformat() if cap.uploaded else None,
                 "expires": cap.expires.isoformat() if cap.expires else None,
                 "saved_at": datetime.now(timezone.utc).isoformat()}
        done[cap.id] = entry
        update_state(lambda cur, cid=cap.id, ent=entry: cur["downloaded"].__setitem__(cid, ent))
        stats["new"] += 1
        try:
            rel = path.relative_to(BASE_DIR)
        except ValueError:
            rel = path
        print(f"  ++ {label}  saved {rel}{warn}")
        if args.short and cap.is_video:
            try:
                out = shorts.make_short(path, ffmpeg=getattr(args, "ffmpeg", None))
                done[cap.id]["short"] = str(out)
                update_state(lambda cur, cid=cap.id, so=str(out): cur["downloaded"].setdefault(cid, done[cap.id]).__setitem__("short", so))
                stats["shorts"] += 1
                print(f"     9:16 Short -> shorts\\{out.name}")
            except shorts.FFmpegMissing as e:
                print("     " + str(e).splitlines()[0])
                args.short = False  # don't repeat the warning for every clip
            except Exception as e:
                print(f"     Couldn't make the Short: {e}")
    lp_now = datetime.now(timezone.utc).isoformat()
    st["last_pull"] = lp_now
    update_state(lambda cur, lp=lp_now: cur.__setitem__("last_pull", lp))
    print(f"  Done: {stats['new']} new, {stats['skipped']} already saved, "
          f"{stats['waiting']} not ready, {stats['failed']} failed.")
    if stats["failed"]:
        print("  Failed items will be retried on the next pull.")
    return stats


def download(client: PSNClient, sess: Session, g, cap, st: dict | None = None) -> Path:
    for attempt in range(2):
        try:
            resp = client.open_download(cap, g)
            break
        except psn_api.Forbidden:
            if attempt:
                raise psn_api.Forbidden("Sony's file server refused the download even with fresh "
                                        "cookies (403). Run with --debug and send the log.") from None
            debuglog.debug("CDN 403, refreshing CloudFront cookies")
            sess.call(client.refresh_cookies, g)
    ext = guess_ext(cap, resp.headers.get("Content-Type", ""))
    path = free_target_path(cap, ext, st or {})
    path.parent.mkdir(parents=True, exist_ok=True)
    part = path.with_name(path.name + ".part")
    expected = int(resp.headers.get("Content-Length") or 0)
    got = 0
    try:
        with open(part, "wb") as f:
            for chunk in resp.iter_content(1 << 20):
                if chunk:
                    f.write(chunk)
                    got += len(chunk)
    except Exception as e:
        part.unlink(missing_ok=True)
        raise PSNError(f"connection dropped mid-download ({type(e).__name__})") from None
    finally:
        resp.close()
    if got == 0 or (expected and got != expected):
        part.unlink(missing_ok=True)
        raise PSNError(f"incomplete file ({got} of {expected or '?'} bytes)")
    os.replace(part, path)
    if cap.uploaded:
        ts = cap.uploaded.timestamp()
        try:
            os.utime(path, (ts, ts))
        except OSError:
            pass
    return path


def cmd_pull(args) -> int:
    stats = pull_once(args)
    return 1 if stats["failed"] else 0


def cmd_watch(args) -> int:
    every = max(5.0, float(args.every))
    if every < 15:
        print(f"  Note: polling every {every:g} min. 15+ is kinder to Sony's rate limits.")
    print(f"Watching your cloud every {every:g} minutes. Leave this window open; press Ctrl+C to stop.")
    client = PSNClient()
    sess = Session(client)
    fails = 0
    try:
        while True:
            try:
                pull_once(args, client, sess)
                fails = 0
            except (ReauthNeeded, psn_api.BadNPSSO, psn_api.ClientRejected):
                raise
            except PSNError as e:
                fails += 1
                print(f"  Problem this round: {e}\n  Will try again next round.")
                if fails >= 6:
                    print("  6 rounds failed in a row, stopping. Run with --debug and send the log.")
                    return 1
            nxt = datetime.fromtimestamp(time.time() + every * 60).astimezone()
            print(f"  Next check at {nxt.strftime('%I:%M %p %Z').lstrip('0')}.")
            time.sleep(every * 60)
    except KeyboardInterrupt:
        print("\nStopped watching.")
        return 0


def latest_video() -> Path | None:
    if not DOWNLOAD_DIR.exists():
        return None
    vids = [p for p in DOWNLOAD_DIR.rglob("*") if p.suffix.lower() in (".mp4", ".webm", ".mov") and p.is_file()]
    return max(vids, key=lambda p: p.stat().st_mtime_ns, default=None) if vids else None


def cmd_short(args) -> int:
    src = Path(args.file.strip().strip('"')) if args.file else latest_video()
    if src is None:
        print("No clip given and nothing in downloads\\ yet. Pull first, or drag a clip file in.")
        return 1
    ff = shorts.find_ffmpeg(args.ffmpeg)
    if not ff:
        try:
            shorts.make_short(src, ffmpeg=args.ffmpeg)
        except shorts.FFmpegMissing as e:
            print(str(e))
            return 3
    dur = shorts.probe_duration(ff, src) if src.is_file() else None
    length = args.length
    if dur and (dur - (args.start or 0)) > shorts.SHORTS_MAX_S and not length:
        print(f"  Heads up: this clip is {dur:.0f}s; YouTube Shorts max is {shorts.SHORTS_MAX_S}s. "
              "Use --length to trim.")
    print(f"Making a 1080x1920 Short from {src.name} ...")
    try:
        out = shorts.make_short(src, start=args.start, length=length, ffmpeg=args.ffmpeg)
    except FileNotFoundError as e:
        print(str(e))
        return 1
    print(f"Done: {out}")
    return 0


def cmd_status(args) -> int:
    try:
        raw = token_store.load()
    except token_store.TokenStoreError as e:
        print(f"Sign-in: {e}")
        raw = None
    if raw:
        t = Tokens.from_dict(raw)
        if t.refresh_expires_at:
            d = (t.refresh_expires_at - time.time()) / 86400
            print(f"Sign-in: saved, about {max(d, 0):.0f} days until you need to sign in again.")
        else:
            print("Sign-in: saved.")
    elif raw is None:
        print("Sign-in: not signed in. Run Set up / Sign in.")
    st = load_state()
    n = len(st["downloaded"])
    v = sum(1 for x in st["downloaded"].values() if x.get("type") == "video")
    print(f"Downloaded so far: {v} clip(s), {n - v} screenshot(s) in {DOWNLOAD_DIR}")
    if st.get("last_pull"):
        lp = datetime.fromisoformat(st["last_pull"]).astimezone()
        print(f"Last pull: {lp.strftime('%b %d, %I:%M %p %Z')}")
    ff = shorts.find_ffmpeg(args.ffmpeg)
    print(f"ffmpeg: {ff or 'NOT FOUND (Shorts disabled; pulling still works)'}")
    return 0


def cmd_signout(args) -> int:
    print("Saved sign-in deleted." if token_store.clear() else "No saved sign-in.")
    print("To fully revoke it, also sign out of playstation.com in your browser.")
    return 0


def build_parser() -> argparse.ArgumentParser:
    # Options work before or after the command. Sub-commands use SUPPRESS defaults so
    # they never overwrite a flag given before the command name.
    def common(sub: bool) -> argparse.ArgumentParser:
        d = argparse.SUPPRESS if sub else None
        c = argparse.ArgumentParser(add_help=False)
        c.add_argument("--debug", action="store_true", default=d if sub else False,
                       help="write a sanitized log (no tokens) to logs\\ for troubleshooting")
        c.add_argument("--ffmpeg", default=d, help="full path to ffmpeg.exe if it isn't found automatically")
        c.add_argument("--verbose", "-v", action="store_true", default=d if sub else False,
                       help="also list already-saved items")
        return c

    def pull_opts(c: argparse.ArgumentParser, sub: bool, watch_flag: bool = True) -> None:
        if watch_flag:
            c.add_argument("--watch", action="store_true", default=argparse.SUPPRESS if sub else False,
                           help="keep pulling every --every minutes")
        c.add_argument("--every", type=float, default=argparse.SUPPRESS if sub else 15.0,
                       help="minutes between checks in watch mode (default 15)")
        c.add_argument("--short", action="store_true", default=argparse.SUPPRESS if sub else False,
                       help="also make a 9:16 Short of each new clip")

    p = argparse.ArgumentParser(
        prog="clip_puller", parents=[common(False)],
        description="CLIPPA: back up your PS5 cloud captures (clips + screenshots) to this PC "
                    "before the 14-day cloud deletion, and make 9:16 Shorts. Unofficial; not "
                    "affiliated with Sony. Running with no command = pull once.")
    p.add_argument("--version", action="version", version=f"%(prog)s {VERSION}")
    pull_opts(p, sub=False)
    sub = p.add_subparsers(dest="cmd")

    s = sub.add_parser("setup", parents=[common(True)], help="sign in by pasting your NPSSO code")
    s.add_argument("--npsso", help=argparse.SUPPRESS)  # for scripted tests; prefer the hidden prompt
    s.set_defaults(func=cmd_setup)

    s = sub.add_parser("pull", parents=[common(True)], help="download every new capture once (default)")
    pull_opts(s, sub=True)
    s.set_defaults(func=cmd_pull)

    s = sub.add_parser("watch", parents=[common(True)], help="keep pulling every N minutes (default 15)")
    pull_opts(s, sub=True, watch_flag=False)
    s.set_defaults(func=cmd_watch)

    s = sub.add_parser("short", parents=[common(True)], help="make a 1080x1920 9:16 Short from a clip")
    s.add_argument("file", nargs="?", help="clip path (default: newest downloaded clip)")
    s.add_argument("--start", type=float, help="start at this second")
    s.add_argument("--length", type=float, help="keep this many seconds")
    s.set_defaults(func=cmd_short)

    s = sub.add_parser("status", parents=[common(True)], help="show sign-in, downloads and ffmpeg status")
    s.set_defaults(func=cmd_status)

    s = sub.add_parser("signout", parents=[common(True)], help="delete the saved sign-in from this PC")
    s.set_defaults(func=cmd_signout)
    return p


# --------------------------------------------------------------------- main
def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    if args.cmd is None:
        args.cmd, args.func = "pull", cmd_pull
    if getattr(args, "watch", False) and args.cmd == "pull":
        args.func = cmd_watch
    logp = debuglog.enable(args.debug)
    if logp:
        print(f"(debug log: {logp.relative_to(BASE_DIR)} - tokens are removed, safe to share)")
        debuglog.debug("clip_puller %s cmd=%s python=%s platform=%s", VERSION, args.cmd,
                       sys.version.split()[0], sys.platform)
    try:
        return args.func(args)
    except psn_api.ClientRejected as e:
        print(f"\nSIGN-IN PROBLEM: {e}")
        return 4
    except (ReauthNeeded, psn_api.BadNPSSO) as e:
        print(f"\nSIGN-IN NEEDED: {e}")
        return 4
    except psn_api.RateLimited as e:
        print(f"\nSLOW DOWN: {e}")
        return 5
    except psn_api.EndpointChanged as e:
        print(f"\nSONY CHANGED SOMETHING: {e}")
        return 6
    except (PSNError, token_store.TokenStoreError) as e:
        print(f"\nERROR: {e}")
        return 1
    except KeyboardInterrupt:
        print("\nStopped.")
        return 130


if __name__ == "__main__":
    sys.exit(main())
