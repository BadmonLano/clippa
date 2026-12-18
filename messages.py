"""CLIPPA messages (v1.5.0): read your PSN group chats and DMs, save the
clips and screenshots friends shared there into downloads\\, and (v1.4.0) send
text replies when you press Send.

Towards Sony this module only lists groups, reads messages, downloads media and
sends a text message when you ask it to. It never edits or deletes anything.

Endpoints (verified live, Dec 2026):
- GET gamingLoungeGroups/v1/members/me/groups?includeFields=...&limit=&offset=
  Needs the "Accept-Language" header (otherwise 400 code 2285569
  "Bad Request (header: Accept-Language)"). Returns groups[] with groupId,
  groupType (0 = DM between two people, 1 = group chat), groupName.value,
  members[], mainThread{threadId, latestMessage, existsUnreadMessage}.
- GET gamingLoungeGroups/v1/members/me/groups/{groupId}/threads/{threadId}/messages?limit=&before=
  Returns messages[] (newest first), previous (older cursor), next, reachedEndOfPage.
  messageType: 1 text, 3 image, 210 video clip, 1011 audio, 1013 sticker, others are
  system notices (member joined, voice chat started, ...).
  Video: messageDetail.videoMessageDetail.ugcId. Image: imageMessageDetail.ugcId
  (shared screenshot) or imageMessageDetail.resourceId (photo sent in chat).
- GET gameMediaService/v2/c2s/content?ugcIds=... -> ugcDocument[] (id, sceTitleName,
  sceUserOnlineId, uploadDate, videoDuration, ugcType).
- GET gameMediaService/v2/c2s/ugc/{id}/url -> signed CloudFront links. Shared video
  clips: downloadUrl (...playlist.mp4) answers 403 AccessDenied, but videoUrl
  (HLS master playlist) works, and so do its variant playlists and .ts segments.
  Screenshots: screenshotUrl works. Preview images work.
- GET gamingLoungeGroups/v1/groups/{groupId}/resources/{resourceId} -> image bytes
  (the Content-Type header wrongly says application/json).
- POST gamingLoungeGroups/v1/groups/{groupId}/threads/{threadId}/messages with JSON
  {"messageType": 1, "body": "..."} sends a text message (PSNAWP send_group_message;
  recorded Sony answer 200 {"messageUid": "1#...", "createdTimestamp": "..."}).
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
import threading
import time
import urllib.parse
from datetime import datetime, timezone
from pathlib import Path

import clip_puller
import debuglog
import psn_api
import shorts
from psn_api import PSNClient, PSNError

BASE_DIR = Path(__file__).resolve().parent
LOUNGE = "https://m.np.playstation.com/api/gamingLoungeGroups/v1"
MEDIA = "https://m.np.playstation.com/api/gameMediaService/v2/c2s"
GROUP_FIELDS = ("groupName,groupIcon,members,mainThread,joinedTimestamp,modifiedTimestamp,"
                "isFavorite,existsNewArrival")
PAGE_LIMIT = 30
MAX_PULL_PAGES = 40          # up to 40 x 50 = 2000 messages per "Pull All Clips"
NO_WINDOW = 0x08000000 if sys.platform == "win32" else 0

TYPE_TEXT = 1
TYPE_IMAGE = 3
TYPE_VIDEO = 210
TYPE_AUDIO = 1011
TYPE_STICKER = 1013

_SAFE_ID = re.compile(r"^[A-Za-z0-9_.\-:~#]{1,200}$")


MSG_CACHE_MAX_BYTES = 250 * 1024 * 1024  # 250 MB cap for preview cache


def cache_dir() -> Path:
    return clip_puller.DATA_DIR / "msg_cache"


def prune_cache(max_bytes: int = MSG_CACHE_MAX_BYTES) -> int:
    """Keep msg_cache under max_bytes by deleting the oldest files first."""
    cdir = cache_dir()
    if not cdir.is_dir():
        return 0
    files = []
    total = 0
    for f in cdir.iterdir():
        if not f.is_file():
            continue
        try:
            st = f.stat()
            files.append((st.st_mtime, st.st_size, f))
            total += st.st_size
        except OSError as e:
            debuglog.app_debug("msg_cache stat skipped: %s", type(e).__name__)
    if total <= max_bytes:
        return 0
    files.sort(key=lambda x: x[0])  # oldest first
    removed = 0
    for _, sz, f in files:
        if total <= max_bytes:
            break
        try:
            f.unlink()
            total -= sz
            removed += 1
        except OSError as e:
            debuglog.app_debug("msg_cache unlink skipped: %s", type(e).__name__)
    if removed:
        debuglog.app_info("pruned %d old preview(s) from msg_cache", removed)
    return removed


def _headers(tok: str) -> dict:
    # Accept-Language is required by the groups endpoints.
    return {"Authorization": f"Bearer {tok}", "User-Agent": psn_api.API_UA,
            "Accept": "application/json", "Accept-Language": "en-US"}


def _ms_to_iso(v) -> str | None:
    try:
        ms = int(v)
    except (TypeError, ValueError):
        return None
    if ms <= 0:
        return None
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).astimezone().isoformat()


def _check_id(value: str, what: str) -> str:
    value = str(value or "")
    if not _SAFE_ID.match(value) or ".." in value:
        raise PSNError(f"Bad {what}.")
    return value


# ------------------------------------------------------------------- parsing
def _preview_for(msg: dict) -> str:
    mt = msg.get("messageType")
    body = str(msg.get("body") or "").strip()
    if mt == TYPE_VIDEO:
        return "Sent a video clip" + (f": {body}" if body else "")
    if mt == TYPE_IMAGE:
        return "Sent an image" + (f": {body}" if body else "")
    if mt == TYPE_AUDIO:
        return "Sent a voice message"
    if mt == TYPE_STICKER:
        return "Sent a sticker"
    return body


def parse_group(g: dict, me_account: str | None = None) -> dict:
    members = [m for m in (g.get("members") or []) if isinstance(m, dict)]
    handles = [str(m.get("onlineId") or "") for m in members if m.get("onlineId")]
    others = [str(m.get("onlineId")) for m in members
              if m.get("onlineId") and (not me_account or str(m.get("accountId")) != str(me_account))]
    name = str(((g.get("groupName") or {}).get("value")) or "").strip()
    gtype = g.get("groupType")
    is_dm = (gtype == 0) or len(members) == 2
    if not name:
        name = ", ".join(others or handles) or "Conversation"
    mt = g.get("mainThread") or {}
    latest = mt.get("latestMessage") or {}
    ts = mt.get("modifiedTimestamp") or latest.get("createdTimestamp") or g.get("modifiedTimestamp")
    return {
        "id": str(g.get("groupId") or ""),
        "thread_id": str(mt.get("threadId") or g.get("groupId") or ""),
        "name": name,
        "kind": "dm" if is_dm else "group",
        "members": handles,
        "member_count": len(members),
        "unread": bool(mt.get("existsUnreadMessage") or g.get("existsNewArrival")),
        "updated": _ms_to_iso(ts),
        "updated_ms": int(ts) if str(ts or "").isdigit() else 0,
        "last_sender": str((latest.get("sender") or {}).get("onlineId") or ""),
        "last_preview": _preview_for(latest) if latest else "",
        "last_type": latest.get("messageType"),
    }


def attachment_key(group_id: str, att: dict) -> str:
    if att.get("ugc_id"):
        return "msg:ugc:" + att["ugc_id"]
    return "msg:res:" + hashlib.sha1(f"{group_id}/{att.get('resource_id')}".encode()).hexdigest()[:20]


def parse_message(m: dict, group_id: str) -> dict:
    mt = m.get("messageType")
    detail = m.get("messageDetail") or {}
    atts = []
    if mt == TYPE_VIDEO:
        uid = (detail.get("videoMessageDetail") or {}).get("ugcId")
        if uid:
            atts.append({"kind": "video", "ugc_id": str(uid)})
    elif mt == TYPE_IMAGE:
        im = detail.get("imageMessageDetail") or {}
        if im.get("ugcId"):
            atts.append({"kind": "image", "ugc_id": str(im["ugcId"])})
        elif im.get("resourceId"):
            atts.append({"kind": "image", "resource_id": str(im["resourceId"])})
    for a in atts:
        a["key"] = attachment_key(group_id, a)
        a["group_id"] = group_id
    if mt == TYPE_TEXT:
        kind = "text"
    elif mt == TYPE_VIDEO:
        kind = "video"
    elif mt == TYPE_IMAGE:
        kind = "image"
    elif mt == TYPE_AUDIO:
        kind = "audio"
    elif mt == TYPE_STICKER:
        kind = "sticker"
    else:
        kind = "system"
    sender = m.get("sender") or {}
    return {
        "uid": str(m.get("messageUid") or ""),
        "type": mt,
        "kind": kind,
        "text": str(m.get("body") or ""),
        "time": _ms_to_iso(m.get("createdTimestamp")),
        "sender": str(sender.get("onlineId") or ""),
        "sender_id": str(sender.get("accountId") or ""),
        "attachments": atts,
    }


# ------------------------------------------------------------- saved tracking
def saved_index() -> dict:
    """state key -> existing file path (only entries whose file still exists)."""
    sf = clip_puller.STATE_FILE
    try:
        st = json.loads(sf.read_text(encoding="utf-8")) if sf.exists() else {}
    except (OSError, ValueError):
        st = {}
    out = {}
    for k, v in ((st.get("downloaded") or {}) if isinstance(st, dict) else {}).items():
        p = v.get("path") if isinstance(v, dict) else None
        if p and Path(p).exists():
            out[k] = p
    return out


_state_lock = threading.Lock()


def mark_saved(key: str, path: Path, game: str, kind: str, uploaded: str | None, sender: str) -> None:
    entry = {
        "path": str(path), "game": game, "type": "video" if kind == "video" else "screenshot",
        "uploaded": uploaded, "expires": None, "source": "messages", "sender": sender,
        "saved_at": datetime.now(timezone.utc).isoformat()}
    with _state_lock:
        clip_puller.update_state(lambda st: st["downloaded"].__setitem__(key, entry))


# -------------------------------------------------------------------- client
class MessagesClient:
    """Uses the app's saved sign-in (refresh handled by clip_puller.Session)."""

    def __init__(self, client: PSNClient | None = None):
        self.client = client or PSNClient()
        self.sess = clip_puller.Session(self.client)
        self._ugc_cache: dict[str, dict] = {}
        self._lock = threading.Lock()

    def _get(self, label: str, url: str, params: dict | None = None):
        def go(tok):
            resp = self.client._request(label, "GET", url, params=params, headers=_headers(tok))
            if resp.status_code in (401, 403):
                msg = ""
                try:
                    j = resp.json()
                    msg = str(j.get("message") or (j.get("error") or {}).get("message") or "")
                except (ValueError, AttributeError) as e:
                    debuglog.app_debug('json auth error parse skipped: %s', type(e).__name__)
                if resp.status_code == 401 or re.search(r"scope|token|auth", msg, re.I):
                    raise psn_api.TokenRejected(f"Sony refused the access token ({resp.status_code} {msg}).",
                                                resp.status_code)
            return resp
        resp = self.sess.call(go)
        if resp.status_code == 200:
            return resp
        if resp.status_code in (403,):
            raise psn_api.Forbidden(f"Sony said 403 Forbidden on {label}.")
        if resp.status_code == 404:
            raise PSNError(f"Sony couldn't find that {label} (404). It may have been deleted.")
        msg = ""
        try:
            j = resp.json()
            msg = str(j.get("message") or (j.get("error") or {}).get("message") or "")
        except (ValueError, AttributeError) as e:
            debuglog.app_debug('json error parse skipped: %s', type(e).__name__)
        raise psn_api.EndpointChanged(f"Unexpected answer from Sony on {label} (HTTP {resp.status_code} {msg}).")

    def _json(self, label: str, url: str, params: dict | None = None) -> dict:
        resp = self._get(label, url, params)
        try:
            body = resp.json()
        except ValueError:
            raise psn_api.EndpointChanged(f"Sony's {label} answer wasn't JSON.") from None
        return body if isinstance(body, dict) else {}

    # ---- groups
    def list_groups(self) -> list[dict]:
        out, offset, seen = [], 0, set()
        for _ in range(20):
            body = self._json("group list", LOUNGE + "/members/me/groups",
                              {"includeFields": GROUP_FIELDS, "limit": 100, "offset": offset})
            groups = body.get("groups") or []
            for g in groups:
                pg = parse_group(g)
                if pg["id"] and pg["id"] not in seen:
                    seen.add(pg["id"])
                    out.append(pg)
            nxt = body.get("nextOffset")
            if not groups or nxt in (None, "", 0, "0") or str(nxt) == str(offset):
                break
            try:
                offset = int(nxt)
            except (TypeError, ValueError):
                break
        out.sort(key=lambda x: x["updated_ms"], reverse=True)
        return out

    # ---- messages
    def get_messages(self, group_id: str, thread_id: str | None = None, before: str | None = None,
                     limit: int = PAGE_LIMIT) -> dict:
        group_id = _check_id(group_id, "conversation id")
        thread_id = _check_id(thread_id or group_id, "thread id")
        params = {"limit": max(1, min(int(limit), 50))}
        if before:
            params["before"] = str(before)[:100]
        body = self._json("messages", f"{LOUNGE}/members/me/groups/{group_id}/threads/{thread_id}/messages", params)
        raw = [m for m in (body.get("messages") or []) if isinstance(m, dict)]
        msgs = [parse_message(m, group_id) for m in raw]
        saved = saved_index()
        for m in msgs:
            for a in m["attachments"]:
                p = saved.get(a["key"])
                a["saved"] = bool(p)
                a["saved_name"] = Path(p).name if p else None
                a["thumb"] = "/api/messages/thumb?" + urllib.parse.urlencode(
                    {"g": group_id, "k": a["key"], **({"u": a["ugc_id"]} if a.get("ugc_id") else {"r": a["resource_id"]})})
        msgs.sort(key=lambda x: x["time"] or "")  # oldest first for display
        prev = body.get("previous")
        more = bool(prev) and bool(raw) and not body.get("reachedEndOfPage") and str(prev) != str(before or "")
        return {"messages": msgs, "before": str(prev) if more else None, "more": more}

    # ---- media lookup
    def ugc_info(self, ugc_id: str) -> dict:
        ugc_id = _check_id(ugc_id, "clip id")
        with self._lock:
            hit = self._ugc_cache.get(ugc_id)
        if hit and time.time() - hit["_at"] < 600:
            return hit
        body = self._json("shared clip lookup", MEDIA + "/content", {"ugcIds": ugc_id})
        docs = body.get("ugcDocument") or []
        if not docs:
            raise PSNError("Sony no longer has this clip or screenshot (shared media can expire or be deleted).")
        d = docs[0]
        info = {
            "id": str(d.get("id") or ugc_id),
            "game": str(d.get("sceTitleName") or ""),
            "owner": str(d.get("sceUserOnlineId") or ""),
            "uploaded": d.get("uploadDate"),
            "ugc_type": d.get("ugcType"),
            "duration_ms": d.get("videoDuration"),
            "_at": time.time(),
        }
        with self._lock:
            self._ugc_cache[ugc_id] = info
        return info

    def ugc_urls(self, content_id: str) -> dict:
        content_id = _check_id(content_id, "clip id")
        return self._json("shared clip links", f"{MEDIA}/ugc/{urllib.parse.quote(content_id, safe='')}/url")

    def fetch_bytes(self, url: str, limit: int = 60 * 1024 * 1024) -> tuple[bytes, str]:
        resp = self.client._request("shared media", "GET", url, lane="cdn",
                                    headers={"User-Agent": psn_api.API_UA}, timeout=(20, 120))
        if resp.status_code not in (200, 206):
            raise PSNError(f"Sony's file server refused the preview (HTTP {resp.status_code}).")
        data = resp.content
        if len(data) > limit:
            mb = max(1, limit // (1024 * 1024))
            raise PSNError(f"This shared media piece was larger than the {mb} MB safety limit.")
        return data, resp.headers.get("Content-Type", "")

    def resource_bytes(self, group_id: str, resource_id: str) -> bytes:
        group_id = _check_id(group_id, "conversation id")
        resource_id = _check_id(resource_id, "image id")
        resp = self._get("chat image", f"{LOUNGE}/groups/{group_id}/resources/{urllib.parse.quote(resource_id, safe='')}")
        return resp.content

    # ---- thumbnails / previews (bytes served by the local app, never exposing signed links)
    def thumbnail(self, group_id: str, ugc_id: str | None, resource_id: str | None) -> tuple[bytes, str]:
        if resource_id:
            data = self.resource_bytes(group_id, resource_id)
        else:
            info = self.ugc_info(ugc_id or "")
            urls = self.ugc_urls(info["id"])
            link = urls.get("smallPreviewImage") or urls.get("largePreviewImage") or urls.get("screenshotUrl")
            if not link:
                raise PSNError("No preview available.")
            data, _ = self.fetch_bytes(link, limit=10 * 1024 * 1024)
        return data, sniff_image(data)

    def image_full(self, group_id: str, ugc_id: str | None, resource_id: str | None) -> tuple[bytes, str]:
        if resource_id:
            data = self.resource_bytes(group_id, resource_id)
        else:
            info = self.ugc_info(ugc_id or "")
            urls = self.ugc_urls(info["id"])
            link = urls.get("screenshotUrl") or urls.get("largePreviewImage")
            if not link:
                raise PSNError("No image available.")
            data, _ = self.fetch_bytes(link)
        return data, sniff_image(data)


def sniff_image(data: bytes) -> str:
    if data[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if data[:4] == b"\x89PNG":
        return "image/png"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    return "application/octet-stream"


def _ext_for_image(mime: str) -> str:
    return {"image/png": ".png", "image/webp": ".webp", "image/gif": ".gif"}.get(mime, ".jpg")


# ------------------------------------------------------------------ HLS mux
def _playlist_lines(text: str) -> list[str]:
    return [l.strip() for l in text.splitlines() if l.strip()]


def hls_best_variant(master_url: str, fetch) -> str:
    """Return the highest-bandwidth media playlist URL from an HLS master."""
    text = fetch(master_url).decode("utf-8", "replace")
    lines = _playlist_lines(text)
    best, best_bw = None, -1
    for i, l in enumerate(lines):
        if l.startswith("#EXT-X-STREAM-INF"):
            m = re.search(r"BANDWIDTH=(\d+)", l)
            bw = int(m.group(1)) if m else 0
            nxt = next((x for x in lines[i + 1:] if not x.startswith("#")), None)
            if nxt and bw > best_bw:
                best, best_bw = urllib.parse.urljoin(master_url, nxt), bw
    if best:
        return best
    if any(l.startswith("#EXTINF") for l in lines):
        return master_url  # already a media playlist
    raise PSNError("Sony's clip stream had no playable version.")


def hls_segments(variant_url: str, fetch) -> list[str]:
    text = fetch(variant_url).decode("utf-8", "replace")
    if "#EXT-X-KEY" in text and "METHOD=NONE" not in text:
        raise PSNError("This clip's stream is encrypted, so it can't be saved.")
    if "#EXT-X-BYTERANGE" in text:
        raise PSNError("This clip uses byte-range HLS segments, which aren't supported yet.")
    lines = _playlist_lines(text)
    segs = []
    for l in lines:
        if l.startswith("#EXT-X-MAP:"):
            m = re.search(r'URI="([^"]+)"', l)
            if m:
                segs.append(urllib.parse.urljoin(variant_url, m.group(1)))
        elif not l.startswith("#"):
            segs.append(urllib.parse.urljoin(variant_url, l))
    if not segs:
        raise PSNError("Sony's clip stream was empty.")
    return segs


def download_hls_to_mp4(master_url: str, fetch, out: Path, ffmpeg: str | None = None,
                        progress=None) -> Path:
    """Download the best HLS variant's .ts segments and remux them (no re-encode) to MP4."""
    ff = shorts.find_ffmpeg(ffmpeg)
    if not ff:
        raise shorts.FFmpegMissing("ffmpeg wasn't found, and it's needed to save shared video clips. "
                                   "Install it with: winget install Gyan.FFmpeg")
    variant = hls_best_variant(master_url, fetch)
    segs = hls_segments(variant, fetch)
    tmp_ts = out.with_name(out.name + ".ts.part")
    tmp_mp4 = out.with_name(out.stem + ".part.mp4")
    try:
        with open(tmp_ts, "wb") as f:
            for i, s in enumerate(segs):
                data = fetch(s)
                if not data:
                    raise PSNError("A piece of the clip came back empty.")
                f.write(data)
                if progress:
                    progress(i + 1, len(segs))
        r = subprocess.run([ff, "-hide_banner", "-loglevel", "error", "-y", "-i", str(tmp_ts),
                            "-c", "copy", "-bsf:a", "aac_adtstoasc", "-movflags", "+faststart", str(tmp_mp4)],
                           capture_output=True, text=True, encoding="utf-8", errors="replace",
                           creationflags=NO_WINDOW, timeout=600)
        if r.returncode != 0 or not tmp_mp4.exists() or tmp_mp4.stat().st_size == 0:
            raise PSNError("Couldn't convert the clip to MP4: " + (r.stderr or "").strip()[-300:])
        os.replace(tmp_mp4, out)
        return out
    finally:
        tmp_ts.unlink(missing_ok=True)
        tmp_mp4.unlink(missing_ok=True)


# ------------------------------------------------------------------ saving
def _unique_flat_path(game: str, when: datetime, ident: str, ext: str) -> Path:
    root = clip_puller.DOWNLOAD_DIR
    root.mkdir(parents=True, exist_ok=True)
    short_id = re.sub(r"[^A-Za-z0-9]", "", ident)[-8:] or "noid"
    base = f"{clip_puller.file_slug(game)}_{when.astimezone():%Y-%m-%d_%H-%M-%S}_{short_id}"
    p = root / f"{base}{ext}"
    n = 2
    while p.exists():
        p = root / f"{base}_{n}{ext}"
        n += 1
    return p


def save_attachment(mc: MessagesClient, group_id: str, att: dict, sender: str = "",
                    msg_time: str | None = None, preview_only: bool = False,
                    progress=None) -> Path:
    """Save one shared clip/image into downloads\\ (flat). Returns the file path.
    preview_only=True writes a video into data\\msg_cache instead (for playback)."""
    group_id = _check_id(group_id, "conversation id")
    key = attachment_key(group_id, att)
    if not preview_only:
        existing = saved_index().get(key)
        if existing:
            return Path(existing)
    kind = att.get("kind") or "video"
    game, uploaded = "", None
    ident = att.get("ugc_id") or att.get("resource_id") or key
    if att.get("ugc_id"):
        info = mc.ugc_info(att["ugc_id"])
        game = info.get("game") or ""
        uploaded = info.get("uploaded")
        ident = att["ugc_id"]
    if not game:
        game = f"From {sender}" if sender else "Messages"
    when = psn_api._parse_time(uploaded) or psn_api._parse_time(msg_time) or datetime.now(timezone.utc)

    if kind == "video":
        if not att.get("ugc_id"):
            raise PSNError("This video has no clip id.")
        if preview_only:
            cdir = cache_dir()
            cdir.mkdir(parents=True, exist_ok=True)
            target = cdir / (hashlib.sha1(key.encode()).hexdigest()[:20] + ".mp4")
            if target.exists() and target.stat().st_size > 0:
                return target
        else:
            target = _unique_flat_path(game, when, ident, ".mp4")
        urls = mc.ugc_urls(info["id"])
        master = urls.get("videoUrl")
        if not master:
            raise PSNError("Sony didn't give a playable stream for this clip.")
        fetch = lambda u: mc.fetch_bytes(u, limit=200 * 1024 * 1024)[0]  # noqa: E731
        download_hls_to_mp4(master, fetch, target, progress=progress)
        if preview_only:
            prune_cache()
    else:
        data, mime = mc.image_full(group_id, att.get("ugc_id"), att.get("resource_id"))
        if sniff_image(data) == "application/octet-stream":
            raise PSNError("Sony didn't return an image for this message.")
        target = _unique_flat_path(game, when, ident, _ext_for_image(mime))
        tmp = target.with_name(target.name + ".part")
        tmp.write_bytes(data)
        os.replace(tmp, target)
    if not preview_only:
        try:
            ts = when.timestamp()
            os.utime(target, (ts, ts))
        except OSError as e:
            debuglog.app_debug('utime on saved message skipped: %s', type(e).__name__)
        mark_saved(key, target, game, kind, uploaded, sender)
    return target


# ------------------------------------------------------------------ sending
MAX_BODY_CHARS = 1024   # our own safety cap; Sony's real limit isn't documented
SEND_TIMEOUT = (20, 60)


class SendUncertain(PSNError):
    """The send may or may not have reached Sony (network drop or server error).
    Never retried automatically, so a reply can't be posted twice."""


def clean_body(body) -> str:
    """Validate a reply. Returns the trimmed text or raises PSNError."""
    if body is None:
        body = ""
    if not isinstance(body, str):
        raise PSNError("The message must be text.")
    text = body.replace("\r\n", "\n").replace("\r", "\n").strip()
    if not text:
        raise PSNError("Type a message first.")
    if len(text) > MAX_BODY_CHARS:
        raise PSNError(f"That message is too long ({len(text)} characters). Keep it under {MAX_BODY_CHARS}.")
    if any(ord(c) < 32 and c not in "\n\t" for c in text):
        raise PSNError("That message has characters that can't be sent.")
    return text


def _err_text(resp) -> str:
    try:
        j = resp.json()
        if isinstance(j, dict):
            err = j.get("error")
            if isinstance(err, dict):
                return str(err.get("message") or "")
            return str(j.get("message") or err or "")
    except (ValueError, AttributeError) as e:
        debuglog.app_debug('error body parse skipped: %s', type(e).__name__)
    return ""


def send_message(access_token: str, group_id: str, thread_id: str | None, body: str,
                 client: PSNClient | None = None) -> dict:
    """POST one text message to a group chat or DM with the given access token.

    Single attempt, no automatic retries. Returns {"message_uid", "created", "created_ms"}.
    Raises psn_api.TokenRejected on 401 (or a token/scope 403) so the caller can
    refresh once and try again, and other PSNError subclasses otherwise."""
    group_id = _check_id(group_id, "conversation id")
    thread_id = _check_id(thread_id or group_id, "thread id")
    text = clean_body(body)
    client = client or PSNClient()
    url = f"{LOUNGE}/groups/{urllib.parse.quote(group_id, safe='~')}/threads/{urllib.parse.quote(thread_id, safe='~')}/messages"
    headers = _headers(access_token)
    headers["Content-Type"] = "application/json"
    payload = {"messageType": TYPE_TEXT, "body": text}
    try:
        resp = client.s.request("POST", url, json=payload, headers=headers, timeout=SEND_TIMEOUT)
    except Exception as e:  # requests.RequestException and friends
        raise SendUncertain(f"Couldn't confirm the message was sent ({type(e).__name__}). "
                            "Check the chat before sending it again.") from None
    try:
        import debuglog
        debuglog.log_response("send message", resp)
    except Exception as e:
        debuglog.app_debug('send log_response skipped: %s', type(e).__name__)
    code = resp.status_code
    if code in (200, 201):
        try:
            data = resp.json()
        except ValueError:
            data = {}
        data = data if isinstance(data, dict) else {}
        ms = data.get("createdTimestamp")
        return {"message_uid": str(data.get("messageUid") or ""),
                "created": _ms_to_iso(ms),
                "created_ms": int(ms) if str(ms or "").isdigit() else None,
                "body": text}
    msg = _err_text(resp)
    if code == 401 or (code == 403 and re.search(r"scope|token|auth", msg, re.I)):
        raise psn_api.TokenRejected(f"Sony refused the access token ({code} {msg}).", code)
    if code == 403:
        raise psn_api.Forbidden("Sony wouldn't let you send to this conversation (403"
                                + (f": {msg}" if msg else "") + "). You may have been removed from it.")
    if code == 404:
        raise PSNError("Sony couldn't find this conversation (404). It may have been deleted or you left it.")
    if code == 400:
        raise PSNError("Sony rejected the message (400" + (f": {msg}" if msg else "") + ").")
    if code == 429:
        raise psn_api.RateLimited("Sony is rate-limiting requests (429). Wait a bit and send again.")
    if code >= 500:
        raise SendUncertain(f"Sony's server had an error ({code}) while sending. "
                            "Check the chat before sending it again.")
    raise psn_api.EndpointChanged(f"Unexpected answer from Sony while sending (HTTP {code}"
                                  + (f" {msg}" if msg else "") + ").")


def send_with_session(mc: "MessagesClient", group_id: str, thread_id: str | None, body: str) -> dict:
    """Send using the app's saved sign-in. Refreshes the token first if needed, and
    retries once with a forced refresh only if Sony rejected the token (401), which
    means the message was not posted."""
    text = clean_body(body)
    group_id = _check_id(group_id, "conversation id")
    thread_id = _check_id(thread_id or group_id, "thread id")
    sess = mc.sess
    try:
        return send_message(sess.access(), group_id, thread_id, text, client=mc.client)
    except psn_api.TokenRejected:
        if not sess.tokens.refresh_valid():
            raise clip_puller.ReauthNeeded(psn_api.MSG_REAUTH) from None
        try:
            return send_message(sess.access(force=True), group_id, thread_id, text, client=mc.client)
        except psn_api.TokenRejected as e:
            if e.status == 403:
                raise psn_api.Forbidden("Sony refused to send with this sign-in (403). "
                                        "Try Account & Settings, Sign in again.") from None
            raise clip_puller.ReauthNeeded(psn_api.MSG_REAUTH) from None
