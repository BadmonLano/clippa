"""Small client for the unofficial endpoints the official phone app uses
to list and download a player's own cloud captures.

Auth flow (same as the open-source PSNAWP library, Dec 2026):
  1. GET  ca.account.sony.com/api/authz/v3/oauth/authorize  with Cookie npsso=...
     -> 302 redirect to com.scee.psxandroid.scecompcall://redirect?code=...
  2. POST ca.account.sony.com/api/authz/v3/oauth/token  (grant_type=authorization_code)
     -> access_token (~1 h) + refresh_token (~2 months)
  3. POST .../token (grant_type=refresh_token) whenever the access token expires.
Gallery:
  GET m.np.playstation.com/api/gameMediaService/v2/c2s/category/cloudMediaGallery/ugcType/all
      ?includeTokenizedUrls=true&limit=100[&nextCursorMark=...]
  The response sets CloudFront-Policy / -Signature / -Key-Pair-Id cookies that
  every file download must send back.
"""
from __future__ import annotations

import re
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs, urlsplit

import requests

import debuglog

# Public OAuth client of the official phone app, as used by PSNAWP v3.x
# (github.com/isFakeAccount/psnawp, src/psnawp_api/core/authenticator.py) and psnap.
CLIENT_ID = "09515159-7237-4370-9b40-3806e67c0891"
BASIC_AUTH = "Basic MDk1MTUxNTktNzIzNy00MzcwLTliNDAtMzgwNmU2N2MwODkxOnVjUGprYTV0bnRCMktxc1A="
SCOPE = "psn:mobile.v2.core psn:clientapp"
REDIRECT_URI = "com.scee.psxandroid.scecompcall://redirect"

AUTH_BASE = "https://ca.account.sony.com/api/authz/v3/oauth"
SSOCOOKIE_URL = "https://ca.account.sony.com/api/v1/ssocookie"
GALLERY_URL = ("https://m.np.playstation.com/api/gameMediaService/v2/c2s/"
               "category/cloudMediaGallery/ugcType/all")

TOKEN_UA = "com.sony.snei.np.android.sso.share.oauth.versa.USER_AGENT"
API_UA = "ClipPuller/1.0 (personal capture backup; +local tool)"

PAGE_SIZE = 100      # gallery rejects bigger pages
MAX_PAGES = 50
MAX_RETRIES = 3
API_GAP = 1.0        # seconds between API calls (Sony allows ~300 per 15 min)
CDN_GAP = 0.5
RETENTION_DAYS = 14

_NPSSO_RE = re.compile(r"^[A-Za-z0-9]{16,256}$")


# ---------------------------------------------------------------- errors
class PSNError(Exception):
    """Base error. str(e) is always a plain-English message safe to print."""


class BadNPSSO(PSNError):
    pass


class ReauthNeeded(PSNError):
    pass


class TokenRejected(ReauthNeeded):
    """The API refused the access token (401, or 403 'Invalid PSN scope').
    The caller should force one refresh and retry before giving up."""

    def __init__(self, msg: str, status: int):
        super().__init__(msg)
        self.status = status


class ClientRejected(PSNError):
    pass


class Forbidden(PSNError):
    pass


class RateLimited(PSNError):
    pass


class EndpointChanged(PSNError):
    pass


class NetworkError(PSNError):
    pass


MSG_BAD_NPSSO = (
    "Sony rejected that NPSSO code (it's expired, wrong, or you're signed out).\n"
    "  1. Sign in at https://www.playstation.com (same browser).\n"
    "  2. Open " + SSOCOOKIE_URL + "\n"
    "  3. Copy ONLY the 64-character value after \"npsso\": and run Set up / Sign in again.")
MSG_REAUTH = ("Your saved sign-in expired or was revoked (signing out of playstation.com, "
              "changing your password, or ~2 months passing does this). Run Set up / Sign in again.")
MSG_CLIENT = (
    "Sony refused the app's login client (401 invalid_client / 4102). This is on Sony's side, "
    "not your account: they may have rotated the shared app client or blocked this region/VPN.\n"
    "Turn off any VPN and try again. If it keeps happening, run with --debug and send the log in logs\\.")


def npsso_from_input(text: str) -> str:
    """Accept the bare value or the whole {"npsso":"..."} JSON the page shows."""
    text = (text or "").strip().strip('"').strip()
    m = re.search(r'"?npsso"?\s*[:=]\s*"?([A-Za-z0-9]+)', text)
    if m:
        text = m.group(1)
    return text


@dataclass
class Tokens:
    access_token: str = ""
    refresh_token: str = ""
    access_expires_at: float = 0.0
    refresh_expires_at: float = 0.0

    def access_valid(self, now: float | None = None) -> bool:
        now = time.time() if now is None else now
        return bool(self.access_token) and now < self.access_expires_at - 60

    def refresh_valid(self, now: float | None = None) -> bool:
        now = time.time() if now is None else now
        return bool(self.refresh_token) and (self.refresh_expires_at == 0 or now < self.refresh_expires_at - 60)

    def to_dict(self) -> dict:
        return self.__dict__.copy()

    @classmethod
    def from_dict(cls, d: dict | None) -> "Tokens":
        d = d or {}
        return cls(**{k: d.get(k, v) for k, v in cls().__dict__.items()})

    def __repr__(self) -> str:  # never leak tokens through repr/logging
        return (f"Tokens(access={'set' if self.access_token else 'none'}, "
                f"refresh={'set' if self.refresh_token else 'none'})")


@dataclass
class Capture:
    id: str
    game: str
    ugc_type: int                 # 1 screenshot, 2 video
    url: str
    file_type: str = ""
    uploaded: datetime | None = None
    expires: datetime | None = None
    expires_estimated: bool = False
    duration_s: float | None = None
    size: int | None = None
    ready: bool = True
    not_ready_reason: str = ""
    raw_title: str = ""

    @property
    def is_video(self) -> bool:
        return self.ugc_type == 2

    def days_left(self, now: datetime | None = None) -> float | None:
        if not self.expires:
            return None
        now = now or datetime.now(timezone.utc)
        return (self.expires - now).total_seconds() / 86400


@dataclass
class Gallery:
    captures: list[Capture] = field(default_factory=list)
    cookies: dict[str, str] = field(default_factory=dict)


def _parse_time(s) -> datetime | None:
    if not s:
        return None
    if isinstance(s, (int, float)):
        v = float(s)
        if v > 1e12:
            v /= 1000
        return datetime.fromtimestamp(v, tz=timezone.utc)
    try:
        dt = datetime.fromisoformat(str(s).replace("Z", "+00:00"))
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def _num(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def parse_capture(d: dict) -> Capture:
    ugc = int(_num(d.get("ugcType")) or 0)
    if ugc == 0:  # fall back on file type when ugcType is missing
        ft = str(d.get("fileType", "")).lower()
        ugc = 2 if ("mp4" in ft or "video" in ft) else 1
    url = (d.get("downloadUrl") or d.get("videoUrl") or "") if ugc == 2 else \
          (d.get("screenshotUrl") or d.get("downloadUrl") or "")
    uploaded = _parse_time(d.get("uploadDate") or d.get("uploadedDate") or d.get("createdDate"))
    expires = _parse_time(d.get("expireAt") or d.get("expiredDate"))
    estimated = False
    if expires is None and uploaded is not None:
        expires = uploaded + timedelta(days=RETENTION_DAYS)
        estimated = True
    cloud = str(d.get("cloudStatus", "")).lower()
    trans = str(d.get("transcodeStatus", "")).lower()
    ready, why = True, ""
    if "abort" in cloud or cloud in ("error", "failed", "failure"):
        ready, why = False, f"upload never finished on the console (cloudStatus={cloud})"
    elif trans in ("error", "failed", "failure"):
        ready, why = False, f"Sony failed to process it (transcodeStatus={trans})"
    elif ugc == 2 and trans in ("processing", "inprogress", "in_progress", "pending", "queued"):
        ready, why = False, "Sony is still processing it, will retry next pull"
    elif not url:
        ready, why = False, "no download link yet, will retry next pull"
    size = _num(d.get("fileSize"))
    dur = _num(d.get("videoDuration"))
    if dur and dur > 10000:  # some payloads give milliseconds
        dur /= 1000
    return Capture(
        id=str(d.get("id") or d.get("ugcId") or ""),
        game=str(d.get("sceTitleName") or d.get("titleName") or d.get("title") or "Unknown Game"),
        ugc_type=ugc, url=url, file_type=str(d.get("fileType") or ""),
        uploaded=uploaded, expires=expires, expires_estimated=estimated,
        duration_s=dur, size=int(size) if size else None,
        ready=ready, not_ready_reason=why, raw_title=str(d.get("title") or ""),
    )


class PSNClient:
    def __init__(self, session: requests.Session | None = None, sleep=time.sleep,
                 api_gap: float = API_GAP, cdn_gap: float = CDN_GAP):
        self.s = session or requests.Session()
        self._sleep = sleep
        self._gaps = {"api": api_gap, "cdn": cdn_gap}
        self._next = {"api": 0.0, "cdn": 0.0}
        self.cid = str(uuid.UUID(int=uuid.getnode()))

    # ------------------------------------------------------------ plumbing
    def _wait(self, lane: str) -> None:
        now = time.monotonic()
        at = max(now, self._next[lane])
        self._next[lane] = at + self._gaps[lane]
        if at > now:
            self._sleep(at - now)

    def _request(self, label: str, method: str, url: str, lane: str = "api", **kw) -> requests.Response:
        kw.setdefault("timeout", (20, 120))
        last_exc = None
        for attempt in range(MAX_RETRIES + 1):
            self._wait(lane)
            try:
                resp = self.s.request(method, url, **kw)
            except requests.RequestException as e:
                last_exc = e
                debuglog.debug("%s network error: %s", label, type(e).__name__)
                if attempt == MAX_RETRIES:
                    raise NetworkError(f"Couldn't reach Sony ({label}): {type(e).__name__}. "
                                       "Check your internet connection and try again.") from None
                self._sleep(5 * (2 ** attempt))
                continue
            debuglog.log_response(label, resp)
            if resp.status_code == 429 or resp.status_code >= 500:
                if attempt == MAX_RETRIES:
                    if resp.status_code == 429:
                        raise RateLimited(
                            "Sony is rate-limiting requests (429). Wait ~15 minutes and try again; "
                            "if you use watch mode, use a longer interval (e.g. --every 30).")
                    raise NetworkError(f"Sony's server had an error ({resp.status_code}) during {label}. "
                                       "Try again in a few minutes.")
                delay = 5 * (2 ** attempt)
                ra = resp.headers.get("Retry-After", "")
                if ra.isdigit() and 0 < int(ra) <= 600:
                    delay = int(ra)
                print(f"  Sony said {resp.status_code} on {label}, retrying in {delay}s...")
                resp.close()
                self._sleep(delay)
                continue
            return resp
        raise NetworkError(str(last_exc))  # pragma: no cover

    # ---------------------------------------------------------------- auth
    def exchange_npsso(self, npsso: str) -> Tokens:
        npsso = npsso_from_input(npsso)
        if not _NPSSO_RE.match(npsso):
            raise BadNPSSO("That doesn't look like an NPSSO code (should be ~64 letters/numbers).\n" + MSG_BAD_NPSSO)
        params = {
            "access_type": "offline", "cid": self.cid, "client_id": CLIENT_ID,
            "device_base_font_size": "10", "device_profile": "mobile",
            "elements_visibility": "no_aclink", "enable_scheme_error_code": "true",
            "no_captcha": "true", "PlatformPrivacyWs1": "minimal",
            "redirect_uri": REDIRECT_URI, "response_type": "code", "scope": SCOPE,
            "service_entity": "urn:service-entity:psn", "service_logo": "ps",
            "smcid": "psapp:signin", "support_scheme": "sneiprls",
            "turnOnTrustedBrowser": "true", "ui": "pr",
        }
        headers = {
            "Cookie": f"npsso={npsso}",
            "X-Requested-With": "com.scee.psxandroid",
            "Sec-Fetch-Dest": "document", "Sec-Fetch-Mode": "navigate",
            "Sec-Fetch-Site": "same-site", "Sec-Fetch-User": "?1",
        }
        resp = self._request("authorize", "GET", f"{AUTH_BASE}/authorize", params=params,
                             headers=headers, allow_redirects=False)
        code = self._code_from_authorize(resp)
        return self._token({
            "cid": self.cid, "code": code, "grant_type": "authorization_code",
            "redirect_uri": REDIRECT_URI, "scope": SCOPE, "token_format": "jwt",
        }, first=True)

    @staticmethod
    def _code_from_authorize(resp: requests.Response) -> str:
        loc = resp.headers.get("Location") or resp.headers.get("location") or ""
        q = parse_qs(urlsplit(loc).query) if loc else {}
        if resp.status_code in (301, 302, 303, 307, 308) and q.get("code"):
            return q["code"][0]
        if q.get("error") or resp.status_code in (400, 401, 403):
            err = (q.get("error_code") or q.get("error") or [str(resp.status_code)])[0]
            if resp.status_code == 403 and not q:
                raise Forbidden("Sony blocked the sign-in request (403). Turn off VPN/proxy and try "
                                "again; if it keeps happening Sony may have changed the login flow. "
                                "Run with --debug and send the log.")
            raise BadNPSSO(f"(Sony code {err}) " + MSG_BAD_NPSSO)
        if resp.status_code == 200:
            # Sony served a login page instead of redirecting: npsso not accepted.
            raise BadNPSSO("(Sony showed a login page) " + MSG_BAD_NPSSO)
        raise EndpointChanged(f"Unexpected sign-in answer from Sony (HTTP {resp.status_code}). "
                              "The login flow may have changed. Run with --debug and send the log.")

    def refresh(self, tokens: Tokens) -> Tokens:
        if not tokens.refresh_valid():
            raise ReauthNeeded(MSG_REAUTH)
        new = self._token({"refresh_token": tokens.refresh_token, "grant_type": "refresh_token",
                           "scope": SCOPE, "token_format": "jwt"}, first=False)
        if not new.refresh_token:
            new.refresh_token, new.refresh_expires_at = tokens.refresh_token, tokens.refresh_expires_at
        return new

    def ensure_fresh(self, tokens: Tokens, force: bool = False) -> tuple[Tokens, bool]:
        if not force and tokens.access_valid():
            return tokens, False
        return self.refresh(tokens), True

    def _token(self, form: dict, first: bool) -> Tokens:
        headers = {"Authorization": BASIC_AUTH, "Content-Type": "application/x-www-form-urlencoded",
                   "User-Agent": TOKEN_UA}
        if first:
            headers["X-Psn-Correlation-Id"] = self.cid
        resp = self._request("token", "POST", f"{AUTH_BASE}/token", data=form, headers=headers)
        body = {}
        try:
            body = resp.json()
        except ValueError as e:
            debuglog.app_debug('token response not JSON: %s', type(e).__name__)
        if resp.status_code != 200:
            blob = f"{body}".lower()
            if "invalid_client" in blob or "4102" in blob:
                raise ClientRejected(MSG_CLIENT)
            if resp.status_code in (400, 401):
                if first:
                    raise BadNPSSO("Sony accepted the NPSSO but refused to issue a token "
                                   f"(HTTP {resp.status_code}). " + MSG_BAD_NPSSO)
                raise ReauthNeeded(MSG_REAUTH)
            if resp.status_code == 403:
                raise Forbidden("Sony blocked the token request (403). Turn off VPN/proxy and retry.")
            raise EndpointChanged(f"Unexpected token answer from Sony (HTTP {resp.status_code}). "
                                  "Run with --debug and send the log.")
        if not body.get("access_token"):
            raise EndpointChanged("Sony's token answer had no access token. The login flow may have "
                                  "changed. Run with --debug and send the log.")
        now = time.time()
        return Tokens(
            access_token=body["access_token"],
            refresh_token=body.get("refresh_token", ""),
            access_expires_at=now + float(body.get("expires_in", 3600)),
            refresh_expires_at=(now + float(body["refresh_token_expires_in"]))
            if body.get("refresh_token_expires_in") else 0.0,
        )

    # ------------------------------------------------------------- gallery
    def list_gallery(self, access_token: str) -> Gallery:
        g = Gallery()
        seen: set[str] = set()
        cursor = ""
        for _ in range(MAX_PAGES):
            docs, nxt = self._fetch_page(access_token, cursor, g)
            for d in docs:
                cap = parse_capture(d)
                if not cap.id or cap.id in seen:
                    continue
                seen.add(cap.id)
                g.captures.append(cap)
            if not docs or nxt in ("", "-1", None) or nxt == cursor:
                break
            cursor = nxt
        return g

    def refresh_cookies(self, access_token: str, g: Gallery) -> None:
        self._fetch_page(access_token, "", g)

    def _fetch_page(self, access_token: str, cursor: str, g: Gallery):
        params = {"includeTokenizedUrls": "true", "limit": str(PAGE_SIZE)}
        if cursor:
            params["nextCursorMark"] = cursor
        resp = self._request("gallery", "GET", GALLERY_URL, params=params, headers={
            "Authorization": f"Bearer {access_token}", "User-Agent": API_UA,
            "Accept": "application/json", "Accept-Language": "en-US"})
        sony_msg = ""
        if resp.status_code in (401, 403):
            try:
                sony_msg = str(resp.json().get("message") or resp.json().get("error") or "")
            except (ValueError, AttributeError):
                sony_msg = ""
        if resp.status_code == 401:
            raise TokenRejected(f"Sony rejected the access token (401 {sony_msg}).", 401)
        if resp.status_code == 403 and re.search(r"scope|token|auth", sony_msg, re.I):
            # Sony answers 403 "Invalid PSN scope" for a bad/expired token too.
            raise TokenRejected(f"Sony refused the access token (403 {sony_msg}).", 403)
        if resp.status_code == 403:
            raise Forbidden("Sony said 403 Forbidden on the capture gallery. Your account may not "
                            "have the app's cloud captures turned on, or Sony blocked this client/region. "
                            "Check PS5 Auto-Upload is on, turn off VPN, then run with --debug.")
        if resp.status_code == 404:
            raise EndpointChanged("The capture gallery address returned 404, so Sony probably moved the "
                                  "endpoint. Run with --debug and send the log so it can be updated.")
        if resp.status_code != 200:
            raise EndpointChanged(f"Unexpected gallery answer (HTTP {resp.status_code}). "
                                  "Run with --debug and send the log.")
        for c in resp.cookies:
            if c.name.startswith("CloudFront-"):
                g.cookies[c.name] = c.value
        # We send the CDN cookies ourselves; keep the session jar empty so requests
        # never overrides our Cookie header or replays cookies to other hosts.
        self.s.cookies.clear()
        try:
            body = resp.json()
        except ValueError:
            raise EndpointChanged("The gallery didn't return JSON; Sony may have changed it. "
                                  "Run with --debug and send the log.") from None
        if not isinstance(body, dict) or "ugcDocument" not in body:
            keys = list(body)[:8] if isinstance(body, dict) else type(body).__name__
            raise EndpointChanged(f"The gallery answer changed shape (no 'ugcDocument'; got {keys}). "
                                  "Run with --debug and send the log.")
        docs = body.get("ugcDocument") or []
        nxt = body.get("nextCursorMark")
        return docs, ("" if nxt is None else str(nxt))

    # ------------------------------------------------------------ download
    def open_download(self, cap: Capture, g: Gallery) -> requests.Response:
        if not cap.url:
            raise PSNError(f"No download link for capture {cap.id}.")
        cookie = "; ".join(f"{k}={v}" for k, v in g.cookies.items())
        headers = {"User-Agent": API_UA}
        if cookie:
            headers["Cookie"] = cookie
        resp = self._request("download", "GET", cap.url, lane="cdn", headers=headers,
                             stream=True, timeout=(20, 300))
        if resp.status_code in (401, 403):
            resp.close()
            raise Forbidden("CDN refused the download (cookies expired).")
        if resp.status_code != 200:
            resp.close()
            raise PSNError(f"Download failed (HTTP {resp.status_code}).")
        return resp
