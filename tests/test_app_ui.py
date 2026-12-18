"""Offline tests for the Clip Puller desktop app (app_ui.py). Sony HTTP calls are
mocked or the CLI child process is replaced; nothing touches the network.
Run:  python -m unittest discover -s tests -v"""
import http.client
import json
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.parse
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import app_ui  # noqa: E402
import clip_puller  # noqa: E402
import psn_api  # noqa: E402
import shorts  # noqa: E402
import token_store  # noqa: E402

NPSSO = "Zq8" + "k" * 58 + "Xy1"  # 64 chars, fake


class FakeTokens:
    access_token = "fake-access"
    refresh_token = "fake-refresh"
    refresh_expires_at = time.time() + 86400 * 50

    def to_dict(self):
        return {"access_token": self.access_token, "refresh_token": self.refresh_token,
                "access_expires_at": time.time() + 3000, "refresh_expires_at": self.refresh_expires_at}


class Cap:
    def __init__(self, video):
        self.is_video = video


class AppTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="clippuller_ui_"))
        self.patches = [
            mock.patch.object(clip_puller, "DATA_DIR", self.tmp / "data"),
            mock.patch.object(clip_puller, "STATE_FILE", self.tmp / "data" / "state.json"),
            mock.patch.object(clip_puller, "DOWNLOAD_DIR", self.tmp / "downloads"),
            mock.patch.object(clip_puller, "BASE_DIR", self.tmp),
            mock.patch.object(token_store, "TOKEN_FILE", self.tmp / "data" / "tokens.dat"),
            mock.patch.object(shorts, "SHORTS_DIR", self.tmp / "shorts"),
            mock.patch.object(app_ui, "LOG_DIR", self.tmp / "logs"),
        ]
        for p in self.patches:
            p.start()
        (self.tmp / "downloads").mkdir()
        (self.tmp / "shorts").mkdir()
        self.server = app_ui.make_server(0)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.server.jobs.shutdown()
        self.server.shutdown()
        self.server.server_close()
        for p in self.patches:
            p.stop()
        shutil.rmtree(self.tmp, ignore_errors=True)

    # helpers
    def req(self, method, path, body=None, headers=None, token=True):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        h = dict(headers or {})
        data = None
        if method == "POST":
            data = json.dumps(body if body is not None else {}).encode()
            h["Content-Type"] = "application/json"
            if token is True:
                h["X-App-Token"] = self.server.token
            elif isinstance(token, str):
                h["X-App-Token"] = token
        c.request(method, path, body=data, headers=h)
        r = c.getresponse()
        raw = r.read()
        out = (r.status, dict(r.getheaders()), raw)
        c.close()
        return out

    def jreq(self, method, path, body=None, **kw):
        st, hd, raw = self.req(method, path, body, **kw)
        try:
            return st, json.loads(raw.decode())
        except ValueError:
            return st, {}

    def wait_job(self, key, timeout=30):
        end = time.time() + timeout
        while time.time() < end:
            snap = self.server.jobs.snapshot()[key]
            if not snap.get("running") and snap.get("started_at"):
                return snap
            time.sleep(0.1)
        self.fail(f"{key} did not finish in {timeout}s")


class ServerBasics(AppTestCase):
    def test_bound_to_loopback_only(self):
        self.assertEqual(self.server.server_address[0], "127.0.0.1")

    def test_index_embeds_token(self):
        st, hd, raw = self.req("GET", "/")
        self.assertEqual(st, 200)
        self.assertIn("text/html", hd.get("Content-Type", ""))
        html = raw.decode()
        self.assertIn(self.server.token, html)
        self.assertNotIn("__APP_TOKEN__", html)
        self.assertIn("CLIPPA", html)
        self.assertNotIn("Clip Puller", html)
        self.assertNotIn("\u2014", html)

    def test_tokens_are_random_per_launch(self):
        other = app_ui.make_server(0)
        try:
            self.assertNotEqual(other.token, self.server.token)
            self.assertGreaterEqual(len(other.token), 32)
        finally:
            other.server_close()

    def test_status(self):
        st, d = self.jreq("GET", "/api/status")
        self.assertEqual(st, 200)
        self.assertEqual(d["version"], "1.5.0")
        self.assertFalse(d["account"]["signed_in"])
        self.assertEqual(d["downloads"]["total"], 0)
        self.assertIn("ffmpeg", d)
        self.assertIn("jobs", d)

    def test_foreign_host_header_rejected(self):
        st, _, _ = self.req("GET", "/api/status", headers={"Host": "evil.example.com"})
        self.assertEqual(st, 403)
        st, _, _ = self.req("GET", "/api/status", headers={"Host": f"localhost:{self.port}"})
        self.assertEqual(st, 200)

    def test_unknown_route_404(self):
        st, d = self.jreq("GET", "/api/nope")
        self.assertEqual(st, 404)


class CsrfTests(AppTestCase):
    POSTS = ["/api/pull", "/api/watch/start", "/api/watch/stop", "/api/short", "/api/signin",
             "/api/signout", "/api/open-folder", "/api/quit"]

    def test_post_without_token_rejected(self):
        for path in self.POSTS:
            st, d = self.jreq("POST", path, {"npsso": NPSSO}, token=False)
            self.assertEqual(st, 403, path)
        self.assertFalse(self.server.quit_event.is_set())
        self.assertFalse((self.tmp / "data" / "tokens.dat").exists())

    def test_post_with_wrong_token_rejected(self):
        for path in self.POSTS:
            st, d = self.jreq("POST", path, {}, token="not-the-token")
            self.assertEqual(st, 403, path)

    def test_post_from_foreign_origin_rejected(self):
        st, d = self.jreq("POST", "/api/quit", {}, headers={"Origin": "https://evil.example.com"})
        self.assertEqual(st, 403)
        self.assertFalse(self.server.quit_event.is_set())

    def test_quit_with_token(self):
        st, d = self.jreq("POST", "/api/quit", {})
        self.assertEqual(st, 200)
        self.assertTrue(d["ok"])
        self.assertTrue(self.server.quit_event.wait(2))


class LibraryAndMediaTests(AppTestCase):
    def setUp(self):
        super().setUp()
        dl = self.tmp / "downloads"
        self.video_bytes = bytes(range(256)) * 4000  # 1,024,000 bytes
        (dl / "Grand_Theft_Auto_V_2026-12-15_21-10-05_ab12cd34.mp4").write_bytes(self.video_bytes)
        (dl / "Spider_Man_2_2026-12-17_10-00-00_55667788.jpg").write_bytes(b"\xff\xd8\xff" + b"j" * 500)
        (dl / "half.mp4.part").write_bytes(b"x")
        old = dl / "Old_Game"
        old.mkdir()
        (old / "Old_Game_2026-12-01_10-00-00_deadbeef.mp4").write_bytes(b"o" * 1000)
        (self.tmp / "shorts" / "clip_9x16.mp4").write_bytes(b"s" * 5000)
        (self.tmp / "data").mkdir(exist_ok=True)
        (self.tmp / "data" / "tokens.dat").write_bytes(b"secret-should-never-be-served")
        (self.tmp / "secret.txt").write_text("nope")
        now = datetime.now(timezone.utc)
        st = {"version": 1, "last_pull": now.isoformat(), "downloaded": {
            "id1": {"path": str(dl / "Grand_Theft_Auto_V_2026-12-15_21-10-05_ab12cd34.mp4"),
                    "game": "Grand Theft Auto V", "type": "video",
                    "uploaded": (now - timedelta(days=4)).isoformat(),
                    "expires": (now + timedelta(days=10)).isoformat()}}}
        (self.tmp / "data" / "state.json").write_text(json.dumps(st))

    def test_library_lists_media_with_metadata(self):
        st, d = self.jreq("GET", "/api/library")
        self.assertEqual(st, 200)
        names = {i["name"]: i for i in d["items"]}
        self.assertEqual(len(names), 3)  # .part ignored
        v = names["Grand_Theft_Auto_V_2026-12-15_21-10-05_ab12cd34.mp4"]
        self.assertEqual(v["kind"], "video")
        self.assertEqual(v["game"], "Grand Theft Auto V")
        self.assertTrue(9.5 < v["days_left"] <= 10.0)
        self.assertEqual(names["Spider_Man_2_2026-12-17_10-00-00_55667788.jpg"]["kind"], "image")
        self.assertEqual(names["Spider_Man_2_2026-12-17_10-00-00_55667788.jpg"]["game"], "Spider Man 2")
        self.assertIn("Old_Game/Old_Game_2026-12-01_10-00-00_deadbeef.mp4", names)
        st, d = self.jreq("GET", "/api/status")
        self.assertEqual(d["downloads"], {"total": 3, "videos": 2, "screenshots": 1, "tracked": 1})
        self.assertIsNotNone(d["last_pull"])

    def test_damaged_state_is_not_moved(self):
        sf = self.tmp / "data" / "state.json"
        sf.write_text("{broken")
        st, d = self.jreq("GET", "/api/library")
        self.assertEqual(st, 200)
        self.assertTrue(sf.exists())
        self.assertFalse((self.tmp / "data" / "state.corrupt.json").exists())

    def test_full_media_get(self):
        st, hd, raw = self.req("GET", "/media/downloads/Grand_Theft_Auto_V_2026-12-15_21-10-05_ab12cd34.mp4")
        self.assertEqual(st, 200)
        self.assertEqual(hd.get("Accept-Ranges"), "bytes")
        self.assertEqual(hd.get("Content-Type"), "video/mp4")
        self.assertEqual(raw, self.video_bytes)

    def test_range_206(self):
        path = "/media/downloads/Grand_Theft_Auto_V_2026-12-15_21-10-05_ab12cd34.mp4"
        n = len(self.video_bytes)
        st, hd, raw = self.req("GET", path, headers={"Range": "bytes=100-199"})
        self.assertEqual(st, 206)
        self.assertEqual(hd.get("Content-Range"), f"bytes 100-199/{n}")
        self.assertEqual(raw, self.video_bytes[100:200])
        st, hd, raw = self.req("GET", path, headers={"Range": "bytes=1023900-"})
        self.assertEqual(st, 206)
        self.assertEqual(raw, self.video_bytes[1023900:])
        st, hd, raw = self.req("GET", path, headers={"Range": "bytes=-50"})
        self.assertEqual(st, 206)
        self.assertEqual(raw, self.video_bytes[-50:])
        st, hd, raw = self.req("GET", path, headers={"Range": f"bytes={n + 10}-"})
        self.assertEqual(st, 416)
        st, hd, raw = self.req("HEAD", path, headers={"Range": "bytes=0-9"})
        self.assertEqual(st, 206)
        self.assertEqual(hd.get("Content-Length"), "10")
        self.assertEqual(raw, b"")

    def test_shorts_media_and_subfolder_media(self):
        st, hd, raw = self.req("GET", "/media/shorts/clip_9x16.mp4", headers={"Range": "bytes=10-19"})
        self.assertEqual(st, 206)
        self.assertEqual(raw, b"s" * 10)
        st, hd, raw = self.req("GET", "/media/downloads/Old_Game/Old_Game_2026-12-01_10-00-00_deadbeef.mp4")
        self.assertEqual(st, 200)
        st, d = self.jreq("GET", "/api/shorts")
        self.assertEqual([i["name"] for i in d["items"]], ["clip_9x16.mp4"])

    def test_path_traversal_rejected(self):
        bad = [
            "/media/downloads/../data/tokens.dat",
            "/media/downloads/..%2Fdata%2Ftokens.dat",
            "/media/downloads/%2e%2e/%2e%2e/secret.txt",
            "/media/downloads/..%5Cdata%5Ctokens.dat",
            "/media/downloads/%2Fetc%2Fpasswd",
            "/media/downloads/C:%5CWindows%5Cwin.ini",
            "/media/downloads/Grand_Theft_Auto_V_2026-12-15_21-10-05_ab12cd34.mp4%00.jpg",
            "/media/data/tokens.dat",
            "/media/shorts/../data/tokens.dat",
            "/ui/../app_ui.py",
            "/ui/..%2Fclip_puller.py",
        ]
        for path in bad:
            st, hd, raw = self.req("GET", path)
            self.assertIn(st, (403, 404), path)
            self.assertNotIn(b"secret-should-never-be-served", raw, path)
            self.assertNotIn(b"import", raw, path)

    def test_symlink_escape_rejected(self):
        link = self.tmp / "downloads" / "link.mp4"
        try:
            link.symlink_to(self.tmp / "data" / "tokens.dat")
        except (OSError, NotImplementedError):
            self.skipTest("symlinks not supported")
        st, hd, raw = self.req("GET", "/media/downloads/link.mp4")
        self.assertEqual(st, 404)


class SigninTests(AppTestCase):
    def test_signin_success_saves_encrypted_and_never_echoes_code(self):
        client = mock.Mock()
        client.exchange_npsso.return_value = FakeTokens()
        gallery = mock.Mock(captures=[Cap(True), Cap(True), Cap(False)])
        with mock.patch.object(app_ui, "PSNClient", return_value=client), \
                mock.patch.object(clip_puller, "Session") as Sess:
            Sess.return_value.call.return_value = gallery
            st, d = self.jreq("POST", "/api/signin", {"npsso": '{"npsso":"' + NPSSO + '"}'})
        self.assertEqual(st, 200, d)
        self.assertTrue(d["ok"])
        self.assertEqual(d["gallery"], {"videos": 2, "screenshots": 1})
        self.assertIn("Signed in", d["message"])
        client.exchange_npsso.assert_called_once_with(NPSSO)
        self.assertEqual(token_store.load()["refresh_token"], "fake-refresh")
        self.assertNotIn(NPSSO, json.dumps(d))
        _, act = self.jreq("GET", "/api/activity?since=0")
        self.assertNotIn(NPSSO, json.dumps(act))
        st, d = self.jreq("GET", "/api/status")
        self.assertTrue(d["account"]["signed_in"])

    def test_signin_bad_code_message(self):
        client = mock.Mock()
        client.exchange_npsso.side_effect = psn_api.BadNPSSO(psn_api.MSG_BAD_NPSSO)
        with mock.patch.object(app_ui, "PSNClient", return_value=client):
            st, d = self.jreq("POST", "/api/signin", {"npsso": NPSSO})
        self.assertEqual(st, 400)
        self.assertFalse(d["ok"])
        self.assertIn("SIGN-IN NEEDED", d["message"])
        self.assertNotIn(NPSSO, json.dumps(d))
        self.assertFalse((self.tmp / "data" / "tokens.dat").exists())

    def test_signin_empty_or_garbage(self):
        with mock.patch.object(app_ui, "PSNClient") as C:
            st, d = self.jreq("POST", "/api/signin", {"npsso": "   "})
            self.assertEqual(st, 400)
            st, d = self.jreq("POST", "/api/signin", {"npsso": "not a code!! <script>"})
            self.assertEqual(st, 400)
            self.assertIn("doesn't look like", d["message"])
            C.assert_not_called()

    def test_signout(self):
        token_store.save({"refresh_token": "r"})
        st, d = self.jreq("POST", "/api/signout", {})
        self.assertEqual(st, 200)
        self.assertIn("deleted", d["message"])
        self.assertFalse((self.tmp / "data" / "tokens.dat").exists())
        st, d = self.jreq("POST", "/api/signout", {})
        self.assertEqual(d["message"], "No saved sign-in.")


def fake_cli(*lines, code=0, sleep=0.0):
    script = "import sys,time\n" + "".join(f"print({l!r}, flush=True)\n" for l in lines) + \
             (f"time.sleep({sleep})\n" if sleep else "") + f"sys.exit({code})\n"
    return [sys.executable, "-c", script]


class PullJobTests(AppTestCase):
    def test_pull_runs_cli_and_streams_activity(self):
        seen = []
        real_spawn = app_ui.Jobs._spawn

        def spy(jobs, cmd):
            seen.append(cmd)
            return real_spawn(jobs, fake_cli("Checking your cloud captures...",
                                             "  ++ clip saved downloads\\a.mp4", "  Done: 1 new"))
        with mock.patch.object(app_ui.Jobs, "_spawn", spy):
            st, d = self.jreq("POST", "/api/pull", {"debug": True})
            self.assertEqual(st, 200, d)
            snap = self.wait_job("pull")
        self.assertEqual(len(seen), 1)
        self.assertEqual(seen[0][-2:], ["pull", "--debug"])
        self.assertEqual(Path(seen[0][-3]).name, "clip_puller.py")
        self.assertEqual(snap["exit_code"], 0)
        _, act = self.jreq("GET", "/api/activity?since=0")
        texts = [l["text"] for l in act["lines"]]
        self.assertIn("  ++ clip saved downloads\\a.mp4", texts)
        self.assertIn("Pull finished OK.", texts)

    def test_pull_signin_needed_exit_code_explained(self):
        with mock.patch.object(app_ui, "cli_command", side_effect=lambda *a: fake_cli("SIGN-IN NEEDED", code=4)):
            self.jreq("POST", "/api/pull", {})
            snap = self.wait_job("pull")
        self.assertEqual(snap["exit_code"], 4)
        _, act = self.jreq("GET", "/api/activity?since=0")
        self.assertTrue(any("sign-in needed" in l["text"] for l in act["lines"]))

    def test_second_pull_while_running_is_refused(self):
        with mock.patch.object(app_ui, "cli_command", side_effect=lambda *a: fake_cli("working", sleep=2)):
            st, _ = self.jreq("POST", "/api/pull", {})
            self.assertEqual(st, 200)
            st, d = self.jreq("POST", "/api/pull", {})
            self.assertEqual(st, 409)

    def test_real_cli_pull_without_signin_reports_cleanly(self):
        # Runs the real clip_puller.py pull in the temp folder: no sign-in saved, so it
        # exits 4 without any network call.
        st, d = self.jreq("POST", "/api/pull", {})
        self.assertEqual(st, 200)
        snap = self.wait_job("pull")
        self.assertEqual(snap["exit_code"], 4)
        _, act = self.jreq("GET", "/api/activity?since=0")
        self.assertTrue(any("not signed in" in l["text"].lower() for l in act["lines"]), act)

    def test_watch_start_stop(self):
        script = "import time\nprint('Watching', flush=True)\nwhile True: time.sleep(0.2)\n"
        spawned = []
        real_spawn = app_ui.Jobs._spawn

        def spy(jobs, cmd):
            spawned.append(cmd)
            return real_spawn(jobs, [sys.executable, "-c", script])
        with mock.patch.object(app_ui, "cli_command", wraps=app_ui.cli_command) as cc, \
                mock.patch.object(app_ui.Jobs, "_spawn", spy):
            st, d = self.jreq("POST", "/api/watch/start", {"every": 20, "short": True})
            self.assertEqual(st, 200, d)
            self.assertEqual(cc.call_args[0], ("watch", "--every", "20"))
            self.assertIn("--short", spawned[-1])
            time.sleep(0.5)
            st, d = self.jreq("GET", "/api/status")
            self.assertTrue(d["jobs"]["watch"]["running"])
            st, d = self.jreq("POST", "/api/pull", {})
            self.assertEqual(st, 409)
            st, d = self.jreq("POST", "/api/watch/stop", {})
            self.assertEqual(st, 200)
            time.sleep(0.3)
            st, d = self.jreq("GET", "/api/status")
            self.assertFalse(d["jobs"]["watch"]["running"])
        st, d = self.jreq("POST", "/api/watch/stop", {})
        self.assertEqual(st, 409)

    def test_watch_interval_validation(self):
        st, d = self.jreq("POST", "/api/watch/start", {"every": 1})
        self.assertEqual(st, 400)
        st, d = self.jreq("POST", "/api/watch/start", {"every": "abc"})
        self.assertEqual(st, 400)


@unittest.skipUnless(shutil.which("ffmpeg"), "ffmpeg not installed")
class ShortJobTests(AppTestCase):
    def test_render_short_in_background(self):
        src = self.tmp / "downloads" / "Game_2026-12-15_21-10-05_ab12cd34.mp4"
        subprocess.run(["ffmpeg", "-loglevel", "error", "-y", "-f", "lavfi", "-i", "testsrc=size=640x360:rate=15",
                        "-t", "3", "-pix_fmt", "yuv420p", str(src)], check=True)
        st, d = self.jreq("POST", "/api/short", {"name": src.name, "start": "1", "length": "1.5"})
        self.assertEqual(st, 200, d)
        snap = self.wait_job("short", timeout=60)
        self.assertIsNone(snap["error"], snap)
        out = self.tmp / "shorts" / snap["output"]
        self.assertTrue(out.exists())
        self.assertEqual(snap["output"], "Game_2026-12-15_21-10-05_ab12cd34_from1s_1s_9x16.mp4")
        probe = subprocess.run(["ffmpeg", "-hide_banner", "-i", str(out)], capture_output=True, text=True).stderr
        self.assertIn("1080x1920", probe)

    def test_short_bad_input(self):
        st, d = self.jreq("POST", "/api/short", {"name": "../clip_puller.py"})
        self.assertEqual(st, 400)
        st, d = self.jreq("POST", "/api/short", {"name": "missing.mp4"})
        self.assertEqual(st, 400)
        (self.tmp / "downloads" / "a.mp4").write_bytes(b"x")
        st, d = self.jreq("POST", "/api/short", {"name": "a.mp4", "start": "-3"})
        self.assertEqual(st, 400)
        st, d = self.jreq("POST", "/api/short", {"name": "a.mp4", "length": "abc"})
        self.assertEqual(st, 400)

    def test_short_without_ffmpeg(self):
        (self.tmp / "downloads" / "a.mp4").write_bytes(b"x")
        with mock.patch.object(shorts, "find_ffmpeg", return_value=None):
            st, d = self.jreq("POST", "/api/short", {"name": "a.mp4"})
        self.assertEqual(st, 409)
        self.assertIn("ffmpeg", d["message"])


class FolderAndLaunchTests(AppTestCase):
    def test_open_folder_validates(self):
        with mock.patch.object(app_ui, "open_folder", return_value=(True, "Opened")) as of:
            st, d = self.jreq("POST", "/api/open-folder", {"which": "downloads"})
        self.assertEqual(st, 200)
        of.assert_called_once_with("downloads")
        st, d = self.jreq("POST", "/api/open-folder", {"which": "../../etc"})
        self.assertEqual(st, 400)

    def test_cli_command_uses_existing_cli(self):
        cmd = app_ui.cli_command("pull", "--debug")
        self.assertEqual(Path(cmd[-3]).name, "clip_puller.py")
        self.assertEqual(cmd[-2:], ["pull", "--debug"])

    def test_default_port_falls_back_when_busy(self):
        import socket
        s = socket.socket()
        try:
            s.bind(("127.0.0.1", app_ui.DEFAULT_PORT))
            s.listen(1)
            busy = True
        except OSError:
            busy = False
        try:
            srv = app_ui.make_server(None)
            try:
                if busy:
                    self.assertNotEqual(srv.server_address[1], app_ui.DEFAULT_PORT)
                self.assertEqual(srv.server_address[0], "127.0.0.1")
            finally:
                srv.server_close()
        finally:
            s.close()


class V150HardeningTests(AppTestCase):
    def test_health_and_single_instance_lock(self):
        st, _, raw = self.req("GET", "/api/health")
        self.assertEqual(st, 200)
        d = json.loads(raw)
        self.assertTrue(d["ok"])
        self.assertEqual(d["app"], "CLIPPA")
        self.assertEqual(d["version"], "1.5.0")

        lp = self.tmp / "data" / "app.lock"
        app_ui.write_app_lock(self.port, lp)
        self.assertEqual(app_ui.probe_existing_instance(lp), f"http://127.0.0.1:{self.port}/")
        app_ui.clear_app_lock(lp)
        self.assertFalse(lp.exists())

        # Stale lock pointing to dead port gets cleaned up
        lp.parent.mkdir(parents=True, exist_ok=True)
        lp.write_text(json.dumps({"pid": 999999, "port": 1}), encoding="utf-8")
        self.assertIsNone(app_ui.probe_existing_instance(lp))
        self.assertFalse(lp.exists())

    def test_client_ping_and_bye_beacon(self):
        st, _, _ = self.req("POST", "/api/client/ping", {}, token=False)
        self.assertEqual(st, 403)
        st, _, _ = self.req("POST", "/api/client/ping", {})
        self.assertEqual(st, 200)
        self.assertTrue(self.server.client_seen)
        self.assertIsNone(self.server.bye_at)

        # Beacon with wrong token rejected
        st, _, _ = self.req("POST", "/api/client/bye?t=wrong", {}, token=False)
        self.assertEqual(st, 403)
        # Beacon with valid ?t= token accepted
        st, _, _ = self.req("POST", "/api/client/bye?t=" + urllib.parse.quote(self.server.token), {}, token=False)
        self.assertEqual(st, 200)
        self.assertIsNotNone(self.server.bye_at)

    def test_origin_wrong_port_rejected(self):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        data = b"{}"
        c.request("POST", "/api/client/ping", body=data, headers={
            "Content-Type": "application/json",
            "X-App-Token": self.server.token,
            "Origin": f"http://127.0.0.1:{self.port + 1}",
        })
        r = c.getresponse()
        r.read()
        c.close()
        self.assertEqual(r.status, 403)

    def test_app_log_writes_and_redacts_secrets(self):
        import debuglog
        logp = debuglog.init_app_log(self.tmp / "logs")
        self.assertIsNotNone(logp)
        fake_secret = "A" * 52
        debuglog.app_info("startup check secret=%s", fake_secret)
        txt = logp.read_text(encoding="utf-8")
        self.assertIn("startup check", txt)
        self.assertNotIn(fake_secret, txt)
        self.assertIn("<redacted:", txt)

    def test_state_lock_and_update_state(self):
        sf = self.tmp / "data" / "state.json"
        clip_puller.update_state(lambda st: st["downloaded"].__setitem__("k1", {"path": "a.mp4"}), sf)
        clip_puller.update_state(lambda st: st["downloaded"].__setitem__("k2", {"path": "b.mp4"}), sf)
        loaded = clip_puller.load_state(sf)
        self.assertEqual(set(loaded["downloaded"].keys()), {"k1", "k2"})
        self.assertFalse((self.tmp / "data" / "state.lock").exists())

    def test_shorts_atomic_part_and_no_overwrite(self):
        src = self.tmp / "downloads" / "clip.mp4"
        src.write_bytes(b"src")
        out_dir = self.tmp / "shorts"
        out_dir.mkdir(exist_ok=True)
        existing = out_dir / "clip_9x16.mp4"
        existing.write_bytes(b"first")

        def fake_run(cmd, **kw):
            Path(cmd[-1]).write_bytes(b"second-render")
            m = mock.Mock(returncode=0, stderr="")
            return m

        with mock.patch.object(shorts, "find_ffmpeg", return_value="/usr/bin/ffmpeg"),                 mock.patch.object(shorts.subprocess, "run", side_effect=fake_run):
            out = shorts.make_short(src, out_dir=out_dir)
        self.assertEqual(out.name, "clip_9x16_2.mp4")
        self.assertEqual(existing.read_bytes(), b"first")
        self.assertEqual(out.read_bytes(), b"second-render")
        # No leftover .part.mp4
        self.assertEqual(list(out_dir.glob("*.part.mp4")), [])

        # Failure cleans up .part.mp4 and leaves no corrupt final file
        def fake_fail(cmd, **kw):
            Path(cmd[-1]).write_bytes(b"partial")
            return mock.Mock(returncode=1, stderr="boom")

        with mock.patch.object(shorts, "find_ffmpeg", return_value="/usr/bin/ffmpeg"),                 mock.patch.object(shorts.subprocess, "run", side_effect=fake_fail):
            with self.assertRaises(RuntimeError):
                shorts.make_short(src, out_dir=out_dir)
        self.assertFalse((out_dir / "clip_9x16_3.mp4").exists())
        self.assertEqual(list(out_dir.glob("*.part.mp4")), [])


if __name__ == "__main__":
    unittest.main()


class TestPythonwHeadless(unittest.TestCase):
    def test_pythonw_headless_import(self):
        import subprocess
        code = (
            "import sys; "
            "sys.path.insert(0, sys.argv[1]); "
            "sys.stdout = None; sys.stderr = None; "
            "import clip_puller, app_ui; "
            "assert app_ui.VERSION == clip_puller.VERSION"
        )
        r = subprocess.run([sys.executable, "-c", code, str(ROOT)], capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
