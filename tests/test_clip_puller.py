"""Offline tests: every Sony HTTP call is mocked. Run:  python -m unittest discover -s tests -v"""
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import requests  # noqa: E402
from requests.structures import CaseInsensitiveDict  # noqa: E402

import clip_puller  # noqa: E402
import debuglog  # noqa: E402
import psn_api  # noqa: E402
import shorts  # noqa: E402
import token_store  # noqa: E402

FAKE_ACCESS = "eyJhbGciOiJSUzI1NiJ9.eyJzdWIiOiJ0ZXN0YWNjZXNzIn0.c2lnbmF0dXJlZmFrZWFjY2Vzcw"
FAKE_REFRESH = "REFRESHzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzz"
NPSSO = "A" * 64


def make_resp(status=200, body=None, headers=None, url="https://x/", raw=None, cookies=None):
    r = requests.Response()
    r.status_code = status
    r.headers = CaseInsensitiveDict(headers or {})
    if body is not None:
        r._content = json.dumps(body).encode()
        r.headers.setdefault("Content-Type", "application/json")
    elif raw is not None:
        r._content = raw
        r.headers.setdefault("Content-Length", str(len(raw)))
    else:
        r._content = b""
    r.url = url
    r.request = requests.Request("GET", url).prepare()
    for k, v in (cookies or {}).items():
        r.cookies.set(k, v)
    r.raw = io.BytesIO(r._content)
    return r


def doc(i, ugc=2, game="Grand Theft Auto V", days_left=10, **kw):
    now = datetime.now(timezone.utc)
    up = now - timedelta(days=14 - days_left)
    d = {"id": f"ugc-{i:04d}-abcdef", "sceTitleName": game, "ugcType": ugc,
         "uploadDate": up.isoformat().replace("+00:00", "Z"),
         "expireAt": (up + timedelta(days=14)).isoformat().replace("+00:00", "Z"),
         "fileType": "mp4" if ugc == 2 else "jpg", "cloudStatus": "uploaded",
         "transcodeStatus": "completed", "videoDuration": 30000 if ugc == 2 else None}
    if ugc == 2:
        d["downloadUrl"] = f"https://cdn.example.net/v/{i}.mp4?Expires=1&Signature=SECRETSIGXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXX"
    else:
        d["screenshotUrl"] = f"https://cdn.example.net/s/{i}.jpg"
    d.update(kw)
    return d


class FakeSession:
    """Routes requests to handlers by (method, url-substring)."""

    def __init__(self, routes):
        self.routes = routes
        self.calls = []
        self.cookies = requests.cookies.RequestsCookieJar()

    def request(self, method, url, **kw):
        self.calls.append(SimpleNamespace(method=method, url=url, **kw))
        for (m, frag), handler in self.routes.items():
            if m == method and frag in url:
                r = handler(url=url, **kw) if callable(handler) else handler
                r.request = requests.Request(method, url, params=kw.get("params")).prepare()
                return r
        raise AssertionError(f"unrouted {method} {url}")


def token_ok(**kw):
    return make_resp(200, {"access_token": FAKE_ACCESS, "refresh_token": FAKE_REFRESH,
                           "expires_in": 3600, "refresh_token_expires_in": 5183999})


def authorize_ok(**kw):
    return make_resp(302, headers={"Location": psn_api.REDIRECT_URI + "?code=v3.ABCDEF&cid=xyz"})


class TempDirs(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.patches = [
            mock.patch.object(clip_puller, "DATA_DIR", self.tmp / "data"),
            mock.patch.object(clip_puller, "STATE_FILE", self.tmp / "data" / "state.json"),
            mock.patch.object(clip_puller, "DOWNLOAD_DIR", self.tmp / "downloads"),
            mock.patch.object(clip_puller, "BASE_DIR", self.tmp),
            mock.patch.object(token_store, "TOKEN_FILE", self.tmp / "data" / "tokens.dat"),
            mock.patch.object(shorts, "SHORTS_DIR", self.tmp / "shorts"),
            mock.patch.object(debuglog, "LOG_DIR", self.tmp / "logs"),
        ]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in self.patches:
            p.stop()
        for h in list(debuglog.log.handlers):
            if not isinstance(h, __import__("logging").NullHandler):
                h.close()
                debuglog.log.removeHandler(h)
        debuglog._enabled = False
        shutil.rmtree(self.tmp, ignore_errors=True)

    def client(self, routes):
        fs = FakeSession(routes)
        return psn_api.PSNClient(session=fs, sleep=lambda s: None, api_gap=0, cdn_gap=0), fs


class AuthTests(TempDirs):
    def test_npsso_parsing(self):
        self.assertEqual(psn_api.npsso_from_input('{"npsso":"%s"}' % NPSSO), NPSSO)
        self.assertEqual(psn_api.npsso_from_input(f"  {NPSSO}\n"), NPSSO)
        self.assertEqual(psn_api.npsso_from_input('"%s"' % NPSSO), NPSSO)

    def test_exchange_success_and_params(self):
        c, fs = self.client({("GET", "/authorize"): authorize_ok, ("POST", "/token"): token_ok})
        t = c.exchange_npsso(NPSSO)
        self.assertEqual(t.access_token, FAKE_ACCESS)
        self.assertGreater(t.refresh_expires_at, time.time() + 86400 * 50)
        auth, tok = fs.calls
        self.assertEqual(auth.headers["Cookie"], "npsso=" + NPSSO)
        self.assertFalse(auth.allow_redirects)
        self.assertEqual(auth.params["client_id"], psn_api.CLIENT_ID)
        self.assertEqual(auth.params["scope"], "psn:mobile.v2.core psn:clientapp")
        self.assertEqual(tok.data["code"], "v3.ABCDEF")
        self.assertEqual(tok.data["grant_type"], "authorization_code")
        self.assertTrue(tok.headers["Authorization"].startswith("Basic "))
        self.assertNotIn(FAKE_ACCESS, repr(t))

    def test_bad_format_npsso(self):
        c, fs = self.client({})
        with self.assertRaises(psn_api.BadNPSSO):
            c.exchange_npsso("short!")
        self.assertEqual(fs.calls, [])

    def test_expired_npsso_4165(self):
        loc = psn_api.REDIRECT_URI + "?error=login_required&error_code=4165&error_description=x"
        c, _ = self.client({("GET", "/authorize"): make_resp(302, headers={"Location": loc})})
        with self.assertRaises(psn_api.BadNPSSO) as cm:
            c.exchange_npsso(NPSSO)
        self.assertIn("4165", str(cm.exception))
        self.assertIn("ssocookie", str(cm.exception))

    def test_login_page_instead_of_redirect(self):
        c, _ = self.client({("GET", "/authorize"): make_resp(200, raw=b"<html>login</html>")})
        with self.assertRaises(psn_api.BadNPSSO):
            c.exchange_npsso(NPSSO)

    def test_invalid_client_4102(self):
        c, _ = self.client({("GET", "/authorize"): authorize_ok, ("POST", "/token"): make_resp(
            401, {"error": "invalid_client", "error_code": 4102, "error_description": "Bad client credentials"})})
        with self.assertRaises(psn_api.ClientRejected) as cm:
            c.exchange_npsso(NPSSO)
        self.assertIn("4102", str(cm.exception))

    def test_refresh_and_reauth(self):
        c, fs = self.client({("POST", "/token"): token_ok})
        old = psn_api.Tokens("old", FAKE_REFRESH, time.time() - 10, time.time() + 1e6)
        new, changed = c.ensure_fresh(old)
        self.assertTrue(changed)
        self.assertEqual(fs.calls[0].data["grant_type"], "refresh_token")
        same, changed = c.ensure_fresh(new)
        self.assertFalse(changed)
        dead = psn_api.Tokens("old", FAKE_REFRESH, 0, time.time() - 5)
        with self.assertRaises(psn_api.ReauthNeeded):
            c.ensure_fresh(dead)
        c2, _ = self.client({("POST", "/token"): make_resp(400, {"error": "invalid_grant"})})
        with self.assertRaises(psn_api.ReauthNeeded):
            c2.refresh(old)

    def test_token_store_roundtrip_no_plaintext_on_windows(self):
        token_store.save({"access_token": "abc"})
        self.assertEqual(token_store.load(), {"access_token": "abc"})
        blob = token_store.TOKEN_FILE.read_bytes()
        if token_store.ENCRYPTED:
            self.assertNotIn(b"abc", blob)
        self.assertTrue(token_store.clear())
        self.assertIsNone(token_store.load())


class GalleryTests(TempDirs):
    def gallery_routes(self, pages, dl=None):
        state = {"i": 0}

        def gallery(url, **kw):
            p = pages[min(state["i"], len(pages) - 1)]
            state["i"] += 1
            return make_resp(200, p, cookies={"CloudFront-Policy": "POL", "CloudFront-Signature": "SIG",
                                              "CloudFront-Key-Pair-Id": "KP", "other": "x"})
        routes = {("GET", "cloudMediaGallery"): gallery,
                  ("GET", "cdn.example.net"): dl or (lambda url, **kw: make_resp(200, raw=b"DATA" * 100,
                                                     headers={"Content-Type": "video/mp4"}))}
        return routes

    def test_paging_and_cookies(self):
        pages = [{"ugcDocument": [doc(1), doc(2)], "nextCursorMark": "abc"},
                 {"ugcDocument": [doc(3, ugc=1)], "nextCursorMark": "-1"}]
        c, fs = self.client(self.gallery_routes(pages))
        g = c.list_gallery(FAKE_ACCESS)
        self.assertEqual(len(g.captures), 3)
        self.assertEqual(fs.calls[1].params["nextCursorMark"], "abc")
        self.assertEqual(fs.calls[0].params["limit"], "100")
        self.assertEqual(fs.calls[0].headers["Authorization"], "Bearer " + FAKE_ACCESS)
        self.assertEqual(set(g.cookies), {"CloudFront-Policy", "CloudFront-Signature", "CloudFront-Key-Pair-Id"})
        self.assertFalse(g.captures[2].is_video)

    def test_numeric_last_cursor(self):
        c, fs = self.client(self.gallery_routes([{"ugcDocument": [doc(1)], "nextCursorMark": -1}]))
        c.list_gallery(FAKE_ACCESS)
        self.assertEqual(len(fs.calls), 1)

    def test_errors(self):
        c, _ = self.client({("GET", "cloudMediaGallery"): make_resp(
            403, {"status": 403, "error": "Forbidden", "message": "Invalid PSN scope"})})
        with self.assertRaises(psn_api.TokenRejected):
            c.list_gallery(FAKE_ACCESS)
        for status, exc in ((401, psn_api.TokenRejected), (403, psn_api.Forbidden),
                            (404, psn_api.EndpointChanged), (418, psn_api.EndpointChanged)):
            c, _ = self.client({("GET", "cloudMediaGallery"): make_resp(status, {"error": "x"})})
            with self.assertRaises(exc):
                c.list_gallery(FAKE_ACCESS)
        c, _ = self.client({("GET", "cloudMediaGallery"): make_resp(200, {"items": []})})
        with self.assertRaises(psn_api.EndpointChanged) as cm:
            c.list_gallery(FAKE_ACCESS)
        self.assertIn("ugcDocument", str(cm.exception))

    def test_rate_limit_retry_then_fail(self):
        n = {"i": 0}

        def flaky(url, **kw):
            n["i"] += 1
            if n["i"] < 3:
                return make_resp(429, {"error": "slow"}, headers={"Retry-After": "2"})
            return make_resp(200, {"ugcDocument": [], "nextCursorMark": -1})
        c, _ = self.client({("GET", "cloudMediaGallery"): flaky})
        with redirect_stdout(io.StringIO()):
            c.list_gallery(FAKE_ACCESS)
        self.assertEqual(n["i"], 3)
        c, fs = self.client({("GET", "cloudMediaGallery"): lambda url, **kw: make_resp(429, {})})
        with redirect_stdout(io.StringIO()), self.assertRaises(psn_api.RateLimited):
            c.list_gallery(FAKE_ACCESS)
        self.assertEqual(len(fs.calls), psn_api.MAX_RETRIES + 1)

    def test_parse_states(self):
        self.assertFalse(psn_api.parse_capture(doc(1, cloudStatus="uploadAborted")).ready)
        self.assertFalse(psn_api.parse_capture(doc(1, transcodeStatus="processing")).ready)
        c = psn_api.parse_capture(doc(1, expireAt=None))
        self.assertTrue(c.expires_estimated)
        self.assertAlmostEqual(c.days_left(), 10, delta=0.01)
        self.assertAlmostEqual(psn_api.parse_capture(doc(1)).duration_s, 30, delta=0.1)


class PullTests(TempDirs):
    def args(self, **kw):
        a = SimpleNamespace(short=False, verbose=False, ffmpeg=None, debug=False, every=15)
        a.__dict__.update(kw)
        return a

    def run_pull(self, pages, dl=None, args=None, tokens=None):
        gt = GalleryTests.gallery_routes(None, pages, dl)
        gt[("POST", "/token")] = token_ok
        c, fs = self.client(gt)
        token_store.save((tokens or psn_api.Tokens(FAKE_ACCESS, FAKE_REFRESH, time.time() + 3000,
                                                   time.time() + 1e6)).to_dict())
        sess = clip_puller.Session(c)
        out = io.StringIO()
        with redirect_stdout(out):
            stats = clip_puller.pull_once(args or self.args(), c, sess)
        return stats, out.getvalue(), fs

    def test_download_dedupe_names_and_warning(self):
        pages = [{"ugcDocument": [doc(1, days_left=2), doc(2, ugc=1, game='Marvel\'s Spider-Man 2™: "PS5"'),
                                  doc(3, cloudStatus="uploadAborted")], "nextCursorMark": -1}]
        stats, out, fs = self.run_pull(pages)
        self.assertEqual(stats["new"], 2)
        self.assertEqual(stats["waiting"], 1)
        self.assertIn("WARNING", out)
        self.assertIn("days left", out)
        dl = self.tmp / "downloads"
        self.assertEqual([p for p in dl.iterdir() if p.is_dir()], [], "no per-game subfolders")
        files = sorted(p.name for p in dl.iterdir() if p.is_file())
        self.assertEqual(len(files), 2)
        self.assertTrue(any(f.startswith("Grand_Theft_Auto_V_") and f.endswith(".mp4") for f in files), files)
        self.assertTrue(any(f.startswith("Marvel_s_Spider_Man_2_PS5_") and f.endswith(".jpg") for f in files), files)
        dl = [c for c in fs.calls if "cdn.example.net" in c.url][0]
        self.assertIn("CloudFront-Signature=SIG", dl.headers["Cookie"])
        self.assertNotIn("other=", dl.headers["Cookie"])
        self.assertNotIn(FAKE_ACCESS, out)
        # second run: nothing new
        stats2, out2, fs2 = self.run_pull(pages)
        self.assertEqual(stats2["new"], 0)
        self.assertEqual(stats2["skipped"], 2)
        self.assertFalse([c for c in fs2.calls if "cdn.example.net" in c.url])

    def test_cdn_403_refreshes_cookies_once(self):
        n = {"i": 0}

        def dl(url, **kw):
            n["i"] += 1
            return make_resp(403, raw=b"denied") if n["i"] == 1 else make_resp(200, raw=b"VIDEO")
        stats, out, fs = self.run_pull([{"ugcDocument": [doc(1)], "nextCursorMark": -1}], dl=dl)
        self.assertEqual(stats["new"], 1)
        self.assertEqual(len([c for c in fs.calls if "cloudMediaGallery" in c.url]), 2)

    def test_truncated_download_not_marked_done(self):
        def dl(url, **kw):
            r = make_resp(200, raw=b"abc")
            r.headers["Content-Length"] = "999"
            return r
        stats, out, _ = self.run_pull([{"ugcDocument": [doc(1)], "nextCursorMark": -1}], dl=dl)
        self.assertEqual(stats["failed"], 1)
        self.assertEqual(clip_puller.load_state()["downloaded"], {})
        self.assertFalse(list((self.tmp / "downloads").rglob("*.part")))

    def test_expired_access_refreshes_and_saves(self):
        t = psn_api.Tokens("stale", FAKE_REFRESH, time.time() - 5, time.time() + 1e6)
        stats, out, fs = self.run_pull([{"ugcDocument": [], "nextCursorMark": -1}], tokens=t)
        self.assertEqual(fs.calls[0].method, "POST")
        self.assertEqual(token_store.load()["access_token"], FAKE_ACCESS)

    def test_401_forces_one_refresh(self):
        n = {"i": 0}
        gt = GalleryTests.gallery_routes(None, [{"ugcDocument": [], "nextCursorMark": -1}])
        ok = gt[("GET", "cloudMediaGallery")]

        def gallery(url, **kw):
            n["i"] += 1
            return make_resp(401, {}) if n["i"] == 1 else ok(url=url)
        gt[("GET", "cloudMediaGallery")] = gallery
        gt[("POST", "/token")] = token_ok
        c, fs = self.client(gt)
        token_store.save(psn_api.Tokens("revoked", FAKE_REFRESH, time.time() + 3000, time.time() + 1e6).to_dict())
        with redirect_stdout(io.StringIO()):
            clip_puller.pull_once(self.args(), c, clip_puller.Session(c))
        self.assertEqual(n["i"], 2)

    def test_403_scope_twice_gives_clear_error(self):
        gt = {("GET", "cloudMediaGallery"): lambda url, **kw: make_resp(
            403, {"status": 403, "error": "Forbidden", "message": "Invalid PSN scope"}),
              ("POST", "/token"): token_ok}
        c, fs = self.client(gt)
        token_store.save(psn_api.Tokens(FAKE_ACCESS, FAKE_REFRESH, time.time() + 3000, time.time() + 1e6).to_dict())
        with redirect_stdout(io.StringIO()), self.assertRaises(psn_api.Forbidden) as cm:
            clip_puller.pull_once(self.args(), c, clip_puller.Session(c))
        self.assertIn("scope", str(cm.exception))
        self.assertEqual([x.method for x in fs.calls], ["GET", "POST", "GET"])

    def test_not_signed_in_message(self):
        with redirect_stdout(io.StringIO()) as out:
            rc = clip_puller.main(["pull"])
        self.assertEqual(rc, 4)
        self.assertIn("not signed in", out.getvalue())

    @unittest.skipUnless(shutil.which("ffmpeg"), "ffmpeg not installed")
    def test_pull_with_short(self):
        src = self.tmp / "src.mp4"
        subprocess.run(["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i", "testsrc=size=1920x1080:rate=30",
                        "-f", "lavfi", "-i", "sine", "-t", "2", "-shortest", "-pix_fmt", "yuv420p", str(src)], check=True)
        data = src.read_bytes()
        stats, out, _ = self.run_pull([{"ugcDocument": [doc(1)], "nextCursorMark": -1}],
                                      dl=lambda url, **kw: make_resp(200, raw=data), args=self.args(short=True))
        self.assertEqual(stats["shorts"], 1, out)
        made = list((self.tmp / "shorts").glob("*_9x16.mp4"))
        r = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
                            "stream=width,height", "-of", "csv=p=0", str(made[0])], capture_output=True, text=True)
        self.assertEqual(r.stdout.strip(), "1080,1920")

    def test_short_without_ffmpeg(self):
        src = self.tmp / "a.mp4"
        src.write_bytes(b"x")
        with mock.patch.object(shorts, "find_ffmpeg", return_value=None):
            with self.assertRaises(shorts.FFmpegMissing):
                shorts.make_short(src)
            with redirect_stdout(io.StringIO()) as out:
                rc = clip_puller.main(["short", str(src)])
        self.assertEqual(rc, 3)
        self.assertIn("ffmpeg wasn't found", out.getvalue())


class DebugLogTests(TempDirs):
    def test_no_secrets_in_debug_log(self):
        path = debuglog.enable(True)
        c, _ = self.client({("GET", "/authorize"): authorize_ok, ("POST", "/token"): token_ok,
                            **GalleryTests.gallery_routes(None, [{"ugcDocument": [doc(1)], "nextCursorMark": -1}])})
        t = c.exchange_npsso(NPSSO)
        c.list_gallery(t.access_token)
        text = path.read_text()
        for secret in (NPSSO, FAKE_ACCESS, FAKE_REFRESH, "v3.ABCDEF", "SECRETSIG", "SIG\"", "POL"):
            self.assertNotIn(secret, text, secret)
        self.assertIn("cloudMediaGallery", text)
        self.assertIn("sceTitleName", text)

    def test_redact_helpers(self):
        self.assertNotIn("abc123", debuglog.redact_url("https://h/p?code=abc123&x=1"))
        self.assertEqual(debuglog.redact({"access_token": "zz"})["access_token"], "<redacted>")


class DebugLogTests(TempDirs):
    def test_no_secrets_in_debug_log(self):
        path = debuglog.enable(True)
        c, _ = self.client({("GET", "/authorize"): authorize_ok, ("POST", "/token"): token_ok,
                            **GalleryTests.gallery_routes(None, [{"ugcDocument": [doc(1)], "nextCursorMark": -1}])})
        t = c.exchange_npsso(NPSSO)
        c.list_gallery(t.access_token)
        text = path.read_text()
        for secret in (NPSSO, FAKE_ACCESS, FAKE_REFRESH, "v3.ABCDEF", "SECRETSIG", "SIG\"", "POL"):
            self.assertNotIn(secret, text, secret)
        self.assertIn("cloudMediaGallery", text)
        self.assertIn("sceTitleName", text)

    def test_redact_helpers(self):
        self.assertNotIn("abc123", debuglog.redact_url("https://h/p?code=abc123&x=1"))
        self.assertEqual(debuglog.redact({"access_token": "zz"})["access_token"], "<redacted>")


class FlatFolderTests(PullTests):
    test_401_forces_one_refresh = None
    test_403_scope_twice_gives_clear_error = None
    test_cdn_403_refreshes_cookies_once = None
    test_download_dedupe_names_and_warning = None
    test_expired_access_refreshes_and_saves = None
    test_not_signed_in_message = None
    test_pull_with_short = None
    test_short_without_ffmpeg = None
    test_truncated_download_not_marked_done = None
    def test_legacy_subfolder_files_still_count_as_saved(self):
        pages = [{"ugcDocument": [doc(1)], "nextCursorMark": -1}]
        legacy = self.tmp / "downloads" / "Grand Theft Auto V" / "old.mp4"
        legacy.parent.mkdir(parents=True)
        legacy.write_bytes(b"OLD")
        clip_puller.save_state({"version": 1, "downloaded": {"ugc-0001-abcdef": {"path": str(legacy), "type": "video"}}})
        stats, out, fs = self.run_pull(pages)
        self.assertEqual(stats["skipped"], 1)
        self.assertEqual(stats["new"], 0)

    def test_name_clash_with_other_capture_gets_suffix(self):
        d1 = doc(1)
        d2 = doc(1)  # same game + time, same last-8 id -> same filename
        d2["id"] = "zzzz-ugc-0001-abcdef"
        d2["downloadUrl"] = "https://cdn.example.net/v/other.mp4"
        stats, out, _ = self.run_pull([{"ugcDocument": [d1, d2], "nextCursorMark": -1}])
        self.assertEqual(stats["new"], 2, out)
        names = sorted(p.name for p in (self.tmp / "downloads").iterdir() if p.is_file())
        self.assertEqual(len(names), 2)
        self.assertTrue(any(n.endswith("_2.mp4") for n in names), names)
        paths = {v["path"] for v in clip_puller.load_state()["downloaded"].values()}
        self.assertEqual(len(paths), 2)


class NamingTests(unittest.TestCase):
    def test_safe_name(self):
        self.assertEqual(clip_puller.safe_name('A<b>c:d"e/f\\g|h?i*'), "Abcdefghi")
        self.assertEqual(clip_puller.safe_name("CON"), "_CON")
        self.assertEqual(clip_puller.safe_name("  ...  "), "Unknown Game")
        self.assertEqual(clip_puller.safe_name("Game. "), "Game")


if __name__ == "__main__":
    unittest.main()
