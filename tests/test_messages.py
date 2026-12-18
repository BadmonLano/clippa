"""Offline tests for Clip Puller messages (v1.3.0). Payload shapes follow what the
live read-only probe saw on Dec 18, 2026. All Sony HTTP is mocked.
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
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import app_ui  # noqa: E402
import clip_puller  # noqa: E402
import messages  # noqa: E402
import psn_api  # noqa: E402
import shorts  # noqa: E402
import token_store  # noqa: E402

GID = "g" * 44
TID = "t" * 44


def group(gid, gtype, name, members, latest_type=1, body="hey", ts=1700000000000, unread=False):
    return {"groupId": gid, "groupType": gtype, "modifiedTimestamp": str(ts),
            "groupName": {"value": name, "status": 0},
            "mainThread": {"threadId": gid, "modifiedTimestamp": str(ts), "existsUnreadMessage": unread,
                           "latestMessage": {"messageUid": "1#1", "messageType": latest_type, "body": body,
                                             "createdTimestamp": str(ts),
                                             "sender": {"accountId": "11", "onlineId": "friend1"}}},
            "members": [{"accountId": str(i), "onlineId": m} for i, m in enumerate(members)]}


MSGS = [
    {"messageUid": "1#5", "messageType": 210, "alternativeMessageType": 1, "body": "look at this",
     "createdTimestamp": "1765500005000", "sender": {"accountId": "11", "onlineId": "friend1"},
     "messageDetail": {"videoMessageDetail": {"ugcId": "vid" + "0" * 32}}},
    {"messageUid": "1#4", "messageType": 3, "body": "", "createdTimestamp": "1765500004000",
     "sender": {"accountId": "12", "onlineId": "friend2"},
     "messageDetail": {"imageMessageDetail": {"resourceId": "abc-802_message_1_2"}}},
    {"messageUid": "1#3", "messageType": 3, "body": "", "createdTimestamp": "1765500003000",
     "sender": {"accountId": "12", "onlineId": "friend2"},
     "messageDetail": {"imageMessageDetail": {"ugcId": "img" + "1" * 32}}},
    {"messageUid": "1#2", "messageType": 1, "body": "gg", "createdTimestamp": "1765500002000",
     "sender": {"accountId": "13", "onlineId": "me"}},
    {"messageUid": "1#1", "messageType": 2002, "body": "friend1 joined", "createdTimestamp": "1765500001000",
     "sender": {"accountId": "11", "onlineId": "friend1"}},
]


class Resp:
    def __init__(self, status=200, body=None, content=b"", ctype="application/json"):
        self.status_code = status
        self._body = body
        self.content = content if content else (json.dumps(body).encode() if body is not None else b"")
        self.headers = {"Content-Type": ctype}
        self.cookies = []
        self.text = self.content.decode("utf-8", "replace")

    def json(self):
        if self._body is None:
            return json.loads(self.content.decode())
        return self._body


class TempDirs(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="clippuller_msg_"))
        self.patches = [
            mock.patch.object(clip_puller, "DATA_DIR", self.tmp / "data"),
            mock.patch.object(clip_puller, "STATE_FILE", self.tmp / "data" / "state.json"),
            mock.patch.object(clip_puller, "DOWNLOAD_DIR", self.tmp / "downloads"),
            mock.patch.object(clip_puller, "BASE_DIR", self.tmp),
            mock.patch.object(token_store, "TOKEN_FILE", self.tmp / "data" / "tokens.dat"),
            mock.patch.object(shorts, "SHORTS_DIR", self.tmp / "shorts"),
        ]
        for p in self.patches:
            p.start()
        (self.tmp / "downloads").mkdir()

    def tearDown(self):
        for p in self.patches:
            p.stop()
        shutil.rmtree(self.tmp, ignore_errors=True)


class ParsingTests(unittest.TestCase):
    def test_parse_group_named_group_chat(self):
        g = messages.parse_group(group(GID, 1, "Squad", ["me", "friend1", "friend2"], 210, "lol", unread=True))
        self.assertEqual(g["name"], "Squad")
        self.assertEqual(g["kind"], "group")
        self.assertEqual(g["member_count"], 3)
        self.assertTrue(g["unread"])
        self.assertEqual(g["last_preview"], "Sent a video clip: lol")
        self.assertEqual(g["thread_id"], GID)
        self.assertIsNotNone(g["updated"])

    def test_parse_group_unnamed_dm_uses_handles(self):
        g = messages.parse_group(group(GID, 0, "", ["me", "bestie"]), me_account="0")
        self.assertEqual(g["kind"], "dm")
        self.assertEqual(g["name"], "bestie")

    def test_parse_messages_and_attachments(self):
        parsed = [messages.parse_message(m, GID) for m in MSGS]
        kinds = [m["kind"] for m in parsed]
        self.assertEqual(kinds, ["video", "image", "image", "text", "system"])
        v = parsed[0]["attachments"][0]
        self.assertEqual(v["kind"], "video")
        self.assertEqual(v["ugc_id"], "vid" + "0" * 32)
        self.assertTrue(v["key"].startswith("msg:ugc:"))
        r = parsed[1]["attachments"][0]
        self.assertEqual(r["resource_id"], "abc-802_message_1_2")
        self.assertTrue(r["key"].startswith("msg:res:"))
        self.assertEqual(parsed[2]["attachments"][0]["ugc_id"], "img" + "1" * 32)
        self.assertEqual(parsed[3]["attachments"], [])
        self.assertEqual(parsed[0]["sender"], "friend1")
        self.assertIsNotNone(parsed[0]["time"])

    def test_attachment_key_stable(self):
        a = {"resource_id": "x"}
        self.assertEqual(messages.attachment_key(GID, a), messages.attachment_key(GID, a))
        self.assertNotEqual(messages.attachment_key(GID, a), messages.attachment_key("other", a))

    def test_sniff_image(self):
        self.assertEqual(messages.sniff_image(b"\xff\xd8\xff\xe0abc"), "image/jpeg")
        self.assertEqual(messages.sniff_image(b"\x89PNG\r\n"), "image/png")
        self.assertEqual(messages.sniff_image(b"nope"), "application/octet-stream")

    def test_bad_ids_rejected(self):
        for bad in ("", "../x", "a/b", "a b", "x" * 300):
            with self.assertRaises(psn_api.PSNError):
                messages._check_id(bad, "id")


class FakeMC(messages.MessagesClient):
    """MessagesClient whose Sony calls are replaced by canned responses."""

    def __init__(self, routes):
        self.routes = routes
        self.calls = []
        self._ugc_cache = {}
        self._lock = threading.Lock()

    def _json(self, label, url, params=None):
        self.calls.append((url, dict(params or {})))
        for key, val in self.routes.items():
            if key in url:
                return val(params or {}) if callable(val) else val
        raise AssertionError("unexpected url " + url)


class ClientTests(TempDirs):
    def test_list_groups_sorted_and_paged(self):
        pages = {
            0: {"groups": [group("a" * 10, 1, "Old", ["x"], ts=1000), group("b" * 10, 0, "", ["x", "y"], ts=3000)],
                "nextOffset": 2},
            2: {"groups": [group("c" * 10, 1, "Mid", ["x"], ts=2000)], "nextOffset": 0},
        }
        mc = FakeMC({"/members/me/groups": lambda p: pages[int(p.get("offset", 0))]})
        gs = mc.list_groups()
        self.assertEqual([g["name"] for g in gs], ["x, y", "Mid", "Old"])
        self.assertIn("Accept-Language", messages._headers("t"))

    def test_get_messages_order_saved_and_cursor(self):
        mc = FakeMC({"/messages": {"messages": MSGS, "previous": "1#1", "next": "1#5",
                                   "reachedEndOfPage": False, "messageCount": 5}})
        d = mc.get_messages(GID, TID)
        self.assertEqual([m["uid"] for m in d["messages"]], ["1#1", "1#2", "1#3", "1#4", "1#5"])
        self.assertTrue(d["more"])
        self.assertEqual(d["before"], "1#1")
        vid = d["messages"][-1]["attachments"][0]
        self.assertFalse(vid["saved"])
        self.assertIn("/api/messages/thumb?", vid["thumb"])
        self.assertEqual(mc.calls[0][1]["limit"], 30)

    def test_get_messages_end_of_history(self):
        mc = FakeMC({"/messages": {"messages": MSGS[:1], "previous": "1#5", "reachedEndOfPage": True}})
        d = mc.get_messages(GID, TID, before="1#6")
        self.assertFalse(d["more"])
        self.assertIsNone(d["before"])
        self.assertEqual(mc.calls[0][1]["before"], "1#6")

    def test_headers_sent_include_accept_language(self):
        seen = {}

        class C:
            def _request(self, label, method, url, **kw):
                seen.update(kw.get("headers") or {})
                return Resp(200, {"groups": []})
        mc = messages.MessagesClient.__new__(messages.MessagesClient)
        mc.client = C()
        mc.sess = mock.Mock()
        mc.sess.call.side_effect = lambda fn: fn("tok")
        mc._ugc_cache, mc._lock = {}, threading.Lock()
        mc.list_groups()
        self.assertEqual(seen.get("Accept-Language"), "en-US")
        self.assertEqual(seen.get("Authorization"), "Bearer tok")


class HlsTests(unittest.TestCase):
    MASTER = ("#EXTM3U\n#EXT-X-VERSION:3\n"
              "#EXT-X-STREAM-INF:BANDWIDTH=800000\nlist_var3.m3u8\n"
              "#EXT-X-STREAM-INF:BANDWIDTH=5000000\nlist_var0.m3u8\n"
              "#EXT-X-STREAM-INF:BANDWIDTH=2000000\nlist_var1.m3u8\n")
    VARIANT = "#EXTM3U\n#EXT-X-TARGETDURATION:2\n#EXTINF:2.0,\n00000.ts\n#EXTINF:2.0,\n00001.ts\n#EXT-X-ENDLIST\n"

    def fetch(self, url):
        if url.endswith("master.m3u8?sig=1"):
            return self.MASTER.encode()
        if url.endswith(".m3u8"):
            return self.VARIANT.encode()
        return b"TS" + url[-8:].encode()

    def test_best_variant_and_segments(self):
        v = messages.hls_best_variant("https://cdn.example/x/master.m3u8?sig=1", self.fetch)
        self.assertEqual(v, "https://cdn.example/x/list_var0.m3u8")
        segs = messages.hls_segments(v, self.fetch)
        self.assertEqual(segs, ["https://cdn.example/x/00000.ts", "https://cdn.example/x/00001.ts"])

    def test_encrypted_stream_refused(self):
        with self.assertRaises(psn_api.PSNError):
            messages.hls_segments("https://cdn.example/v.m3u8",
                                  lambda u: b"#EXTM3U\n#EXT-X-KEY:METHOD=AES-128,URI=\"k\"\n00000.ts\n")


@unittest.skipUnless(shutil.which("ffmpeg"), "ffmpeg not installed")
class SaveTests(TempDirs):
    @classmethod
    def setUpClass(cls):
        cls.media = Path(tempfile.mkdtemp(prefix="hlssrc_"))
        subprocess.run(["ffmpeg", "-loglevel", "error", "-y", "-f", "lavfi", "-i", "testsrc2=size=640x360:rate=30",
                        "-f", "lavfi", "-i", "sine=frequency=440", "-t", "4", "-c:v", "libx264", "-pix_fmt", "yuv420p",
                        "-c:a", "aac", "-f", "hls", "-hls_time", "2", "-hls_list_size", "0",
                        str(cls.media / "list_var0.m3u8")], check=True)
        jpg = subprocess.run(["ffmpeg", "-loglevel", "error", "-y", "-f", "lavfi", "-i", "testsrc=size=320x180",
                              "-frames:v", "1", "-f", "image2", "-c:v", "mjpeg", "pipe:1"],
                             capture_output=True, check=True)
        cls.jpg = jpg.stdout

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.media, ignore_errors=True)

    def make_mc(self):
        media = self.media
        jpg = self.jpg

        class MC:
            def ugc_info(self, uid):
                return {"id": uid, "game": "Grand Theft Auto V", "owner": "friend1",
                        "uploaded": "2026-12-13T08:54:10.894Z", "ugc_type": 2}

            def ugc_urls(self, cid):
                return {"videoUrl": (media / "master.m3u8").as_uri(), "downloadUrl": "https://x/playlist.mp4"}

            def fetch_bytes(self, url, limit=0):
                p = Path(url.replace("file://", ""))
                if p.name == "master.m3u8":
                    return b"#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=5000000\nlist_var0.m3u8\n", ""
                return p.read_bytes(), ""

            def image_full(self, gid, uid, rid):
                return jpg, "image/jpeg"
        return MC()

    def test_save_video_from_hls_flat_and_dedupe(self):
        mc = self.make_mc()
        att = {"kind": "video", "ugc_id": "vid" + "0" * 32}
        p = messages.save_attachment(mc, GID, att, "friend1")
        self.assertEqual(p.parent, self.tmp / "downloads")
        self.assertTrue(p.name.startswith("Grand_Theft_Auto_V_2026-12-13_"))
        self.assertTrue(p.name.endswith(".mp4"))
        probe = subprocess.run(["ffmpeg", "-hide_banner", "-i", str(p)], capture_output=True, text=True).stderr
        self.assertIn("Video:", probe)
        self.assertIn("Audio:", probe)
        st = json.loads((self.tmp / "data" / "state.json").read_text())
        key = messages.attachment_key(GID, att)
        self.assertIn(key, st["downloaded"])
        self.assertEqual(st["downloaded"][key]["source"], "messages")
        again = messages.save_attachment(mc, GID, att, "friend1")
        self.assertEqual(again, p)
        self.assertEqual(len(list((self.tmp / "downloads").iterdir())), 1)
        # library lists it with the game name
        lib = app_ui.list_library()
        self.assertEqual(lib[0]["game"], "Grand Theft Auto V")

    def test_preview_goes_to_cache_not_downloads(self):
        mc = self.make_mc()
        att = {"kind": "video", "ugc_id": "vid" + "0" * 32}
        p = messages.save_attachment(mc, GID, att, "friend1", preview_only=True)
        self.assertEqual(p.parent, messages.cache_dir())
        self.assertEqual(list((self.tmp / "downloads").iterdir()), [])
        self.assertFalse((self.tmp / "data" / "state.json").exists())

    def test_save_image_resource_and_name_fallback(self):
        mc = self.make_mc()
        att = {"kind": "image", "resource_id": "abc-802_message_1_2"}
        p = messages.save_attachment(mc, GID, att, "friend2", "2026-12-09T01:21:23+00:00")
        self.assertEqual(p.parent, self.tmp / "downloads")
        self.assertTrue(p.name.startswith("From_friend2_"))
        self.assertTrue(p.name.endswith(".jpg"))
        self.assertEqual(p.read_bytes()[:3], b"\xff\xd8\xff")


class MessagesEndpointTests(TempDirs):
    def setUp(self):
        super().setUp()
        self.server = app_ui.make_server(0)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True).start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        super().tearDown()

    def req(self, method, path, body=None, token=True):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=20)
        h = {}
        data = None
        if method == "POST":
            data = json.dumps(body or {}).encode()
            h["Content-Type"] = "application/json"
            if token:
                h["X-App-Token"] = self.server.token
        c.request(method, path, body=data, headers=h)
        r = c.getresponse()
        raw = r.read()
        out = (r.status, dict(r.getheaders()), raw)
        c.close()
        return out

    def fake_client(self):
        mc = mock.Mock()
        mc.list_groups.return_value = [messages.parse_group(group(GID, 1, "Squad", ["me", "f1"]))]
        mc.get_messages.return_value = {"messages": [messages.parse_message(m, GID) for m in MSGS],
                                        "before": None, "more": False}
        mc.thumbnail.return_value = (b"\xff\xd8\xff\xe0thumb", "image/jpeg")
        mc.image_full.return_value = (b"\xff\xd8\xff\xe0full", "image/jpeg")
        return mc

    def test_groups_and_thread(self):
        mc = self.fake_client()
        with mock.patch.object(self.server.msgs, "client", return_value=mc):
            st, _, raw = self.req("GET", "/api/messages/groups")
            self.assertEqual(st, 200)
            self.assertEqual(json.loads(raw)["groups"][0]["name"], "Squad")
            st, _, raw = self.req("GET", f"/api/messages/thread?group={GID}&thread={TID}")
            self.assertEqual(st, 200)
            self.assertEqual(len(json.loads(raw)["messages"]), 5)
            mc.get_messages.assert_called_with(GID, TID, None)

    def test_not_signed_in_is_friendly(self):
        st, _, raw = self.req("GET", "/api/messages/groups")
        self.assertEqual(st, 401)
        self.assertIn("SIGN-IN NEEDED", json.loads(raw)["message"])

    def test_thumb_proxy(self):
        mc = self.fake_client()
        with mock.patch.object(self.server.msgs, "client", return_value=mc):
            st, hd, raw = self.req("GET", "/api/messages/thumb?g=abc&u=vid123")
            self.assertEqual(st, 200)
            self.assertEqual(hd["Content-Type"], "image/jpeg")
            self.assertEqual(raw, b"\xff\xd8\xff\xe0thumb")
            st, hd, raw = self.req("GET", "/api/messages/image?g=abc&r=res1")
            self.assertEqual(raw, b"\xff\xd8\xff\xe0full")

    def test_save_requires_token(self):
        st, _, _ = self.req("POST", "/api/messages/save", {"group_id": GID, "kind": "video", "ugc_id": "v"}, token=False)
        self.assertEqual(st, 403)
        st, _, _ = self.req("POST", "/api/messages/pull-all", {"group_id": GID}, token=False)
        self.assertEqual(st, 403)

    def test_save_endpoint(self):
        saved = self.tmp / "downloads" / "Game_2026-12-13_00-00-00_abc.mp4"
        saved.write_bytes(b"x")
        with mock.patch.object(self.server.msgs, "client", return_value=mock.Mock()), \
                mock.patch.object(messages, "save_attachment", return_value=saved) as sa:
            st, _, raw = self.req("POST", "/api/messages/save",
                                  {"group_id": GID, "kind": "video", "ugc_id": "vid1", "sender": "f1"})
        self.assertEqual(st, 200, raw)
        d = json.loads(raw)
        self.assertEqual(d["name"], saved.name)
        self.assertEqual(sa.call_args[0][2]["ugc_id"], "vid1")

    def test_save_missing_attachment(self):
        st, _, raw = self.req("POST", "/api/messages/save", {"group_id": GID, "kind": "video"})
        self.assertEqual(st, 502)
        self.assertIn("No clip", json.loads(raw)["message"])

    def test_pull_all_job(self):
        mc = self.fake_client()
        msgs = []
        for m in MSGS:
            pm = messages.parse_message(m, GID)
            for a in pm["attachments"]:
                a["saved"] = False
            msgs.append(pm)
        mc.get_messages.return_value = {"messages": msgs, "before": None, "more": False}

        def fake_save(mc_, gid, att, sender="", when=None, preview_only=False, progress=None):
            p = self.tmp / "downloads" / (att["key"].replace(":", "_") + ".mp4")
            p.write_bytes(b"x")
            messages.mark_saved(att["key"], p, "Game", att["kind"], None, sender)
            return p
        with mock.patch.object(self.server.msgs, "client", return_value=mc), \
                mock.patch.object(messages, "save_attachment", side_effect=fake_save):
            st, _, raw = self.req("POST", "/api/messages/pull-all", {"group_id": GID, "thread_id": TID})
            self.assertEqual(st, 200)
            end = time.time() + 10
            while time.time() < end:
                job = self.server.msgs.pull_job
                if not job.get("running") and job.get("finished_at"):
                    break
                time.sleep(0.05)
            st, _, raw = self.req("GET", "/api/messages/pull-all")
        job = json.loads(raw)["job"]
        self.assertEqual(job["found"], 3)
        self.assertEqual(job["saved"], 3)
        self.assertEqual(job["failed"], 0)
        # running again skips the already saved ones
        with mock.patch.object(self.server.msgs, "client", return_value=mc), \
                mock.patch.object(messages, "save_attachment", side_effect=fake_save) as sa:
            self.req("POST", "/api/messages/pull-all", {"group_id": GID})
            end = time.time() + 10
            while time.time() < end and (self.server.msgs.pull_job.get("running") or
                                         self.server.msgs.pull_job.get("started_at") == job["started_at"]):
                time.sleep(0.05)
            sa.assert_not_called()
        self.assertEqual(self.server.msgs.pull_job["skipped"], 3)

    def test_msgcache_route_validation(self):
        cdir = messages.cache_dir()
        cdir.mkdir(parents=True)
        (cdir / ("a" * 20 + ".mp4")).write_bytes(b"0123456789")
        st, hd, raw = self.req("GET", "/media/msgcache/" + "a" * 20 + ".mp4")
        self.assertEqual(st, 200)
        self.assertEqual(raw, b"0123456789")
        for bad in ("/media/msgcache/../tokens.dat", "/media/msgcache/evil.mp4", "/media/msgcache/..%2Fstate.json"):
            st, _, _ = self.req("GET", bad)
            self.assertEqual(st, 404, bad)

    def test_index_has_messages_rail(self):
        st, _, raw = self.req("GET", "/")
        self.assertIn(b'data-view="messages"', raw)
        self.assertIn(b"Pull All Clips", raw)




# ---------------------------------------------------------------- v1.4.0 send
class FakeSession:
    def __init__(self, req):
        self.s = req


class RecordingSession:
    """Stands in for requests.Session; records calls and returns queued responses."""

    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def request(self, method, url, **kw):
        self.calls.append((method, url, kw))
        r = self.responses.pop(0)
        if isinstance(r, Exception):
            raise r
        return r


def fake_client(responses):
    c = mock.Mock()
    c.s = RecordingSession(responses)
    return c


class SendMessageTests(unittest.TestCase):
    def test_clean_body_validation(self):
        self.assertEqual(messages.clean_body("  hey\r\nthere  "), "hey\nthere")
        for bad in ("", "   \n ", None):
            with self.assertRaises(psn_api.PSNError):
                messages.clean_body(bad)
        with self.assertRaises(psn_api.PSNError):
            messages.clean_body("x" * (messages.MAX_BODY_CHARS + 1))
        with self.assertRaises(psn_api.PSNError):
            messages.clean_body(123)
        with self.assertRaises(psn_api.PSNError):
            messages.clean_body("bad\x00char")

    def test_send_payload_headers_and_url(self):
        c = fake_client([Resp(200, {"messageUid": "1#99", "createdTimestamp": "1765500009000"})])
        out = messages.send_message("tok-abc", GID, TID, " gg wp ", client=c)
        self.assertEqual(out["message_uid"], "1#99")
        self.assertEqual(out["body"], "gg wp")
        self.assertTrue(out["created"])
        method, url, kw = c.s.calls[0]
        self.assertEqual(method, "POST")
        self.assertEqual(url, messages.LOUNGE + f"/groups/{GID}/threads/{TID}/messages")
        self.assertEqual(kw["json"], {"messageType": 1, "body": "gg wp"})
        h = kw["headers"]
        self.assertEqual(h["Accept-Language"], "en-US")
        self.assertEqual(h["Content-Type"], "application/json")
        self.assertEqual(h["Authorization"], "Bearer tok-abc")

    def test_send_defaults_thread_to_group_and_keeps_tilde(self):
        gid = "~1CACE0CDC2C96B5B.25C4C5406FD6D50E"
        c = fake_client([Resp(200, {"messageUid": "1#1", "createdTimestamp": "1"})])
        messages.send_message("t", gid, None, "hi", client=c)
        self.assertIn(f"/groups/{gid}/threads/{gid}/messages", c.s.calls[0][1])

    def test_send_rejects_bad_input_before_any_request(self):
        c = fake_client([])
        with self.assertRaises(psn_api.PSNError):
            messages.send_message("t", GID, TID, "   ", client=c)
        with self.assertRaises(psn_api.PSNError):
            messages.send_message("t", "../evil", TID, "hi", client=c)
        self.assertEqual(c.s.calls, [])

    def test_send_error_mapping(self):
        cases = [
            (Resp(401, {"error": {"message": "invalid token"}}), psn_api.TokenRejected),
            (Resp(403, {"error": {"message": "Invalid PSN scope"}}), psn_api.TokenRejected),
            (Resp(403, {"error": {"message": "not a member"}}), psn_api.Forbidden),
            (Resp(404, {}), psn_api.PSNError),
            (Resp(400, {"error": {"message": "too long"}}), psn_api.PSNError),
            (Resp(429, {}), psn_api.RateLimited),
            (Resp(503, {}), messages.SendUncertain),
        ]
        for resp, exc in cases:
            c = fake_client([resp])
            with self.assertRaises(exc, msg=str(resp.status_code)):
                messages.send_message("t", GID, TID, "hi", client=c)
            self.assertEqual(len(c.s.calls), 1, "send must never retry by itself")

    def test_network_error_is_uncertain_and_not_retried(self):
        c = fake_client([OSError("connection reset")])
        with self.assertRaises(messages.SendUncertain) as cm:
            messages.send_message("t", GID, TID, "hi", client=c)
        self.assertIn("Check the chat", str(cm.exception))
        self.assertEqual(len(c.s.calls), 1)

    def test_local_mock_server_receives_expected_post(self):
        """End-to-end over real HTTP against a local mock of Sony's endpoint."""
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        seen = []

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                n = int(self.headers.get("Content-Length") or 0)
                seen.append({"path": self.path, "headers": dict(self.headers), "body": json.loads(self.rfile.read(n))})
                out = json.dumps({"messageUid": "1#777", "createdTimestamp": "1765500007000"}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(out)))
                self.end_headers()
                self.wfile.write(out)

        srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            import requests
            c = mock.Mock()
            c.s = requests.Session()
            with mock.patch.object(messages, "LOUNGE", f"http://127.0.0.1:{srv.server_address[1]}/api/gamingLoungeGroups/v1"):
                out = messages.send_message("tok", GID, TID, "hello from test", client=c)
        finally:
            srv.shutdown()
            srv.server_close()
        self.assertEqual(out["message_uid"], "1#777")
        self.assertEqual(len(seen), 1)
        self.assertEqual(seen[0]["path"], f"/api/gamingLoungeGroups/v1/groups/{GID}/threads/{TID}/messages")
        self.assertEqual(seen[0]["body"], {"messageType": 1, "body": "hello from test"})
        self.assertEqual(seen[0]["headers"]["Accept-Language"], "en-US")
        self.assertEqual(seen[0]["headers"]["Content-Type"], "application/json")
        self.assertEqual(seen[0]["headers"]["Authorization"], "Bearer tok")


class SendSessionTests(unittest.TestCase):
    def _mc(self, refresh_ok=True):
        mc = mock.Mock()
        mc.sess.tokens.refresh_valid.return_value = refresh_ok
        mc.sess.access.side_effect = lambda force=False: "fresh" if force else "current"
        return mc

    def test_retries_once_after_401(self):
        mc = self._mc()
        with mock.patch.object(messages, "send_message", side_effect=[
                psn_api.TokenRejected("no", 401), {"message_uid": "1#2"}]) as sm:
            out = messages.send_with_session(mc, GID, TID, "hi")
        self.assertEqual(out["message_uid"], "1#2")
        self.assertEqual(sm.call_count, 2)
        self.assertEqual(sm.call_args_list[0][0][0], "current")
        self.assertEqual(sm.call_args_list[1][0][0], "fresh")

    def test_uncertain_is_not_retried(self):
        mc = self._mc()
        with mock.patch.object(messages, "send_message", side_effect=messages.SendUncertain("maybe")) as sm:
            with self.assertRaises(messages.SendUncertain):
                messages.send_with_session(mc, GID, TID, "hi")
        self.assertEqual(sm.call_count, 1)

    def test_401_with_dead_refresh_needs_signin(self):
        mc = self._mc(refresh_ok=False)
        with mock.patch.object(messages, "send_message", side_effect=psn_api.TokenRejected("no", 401)):
            with self.assertRaises(psn_api.ReauthNeeded):
                messages.send_with_session(mc, GID, TID, "hi")


class SendEndpointTests(MessagesEndpointTests):
    def test_send_requires_token(self):
        with mock.patch.object(messages, "send_with_session") as sw:
            st, _, _ = self.req("POST", "/api/messages/send", {"group_id": GID, "body": "hi"}, token=False)
        self.assertEqual(st, 403)
        sw.assert_not_called()

    def test_send_ok(self):
        with mock.patch.object(self.server.msgs, "client", return_value=mock.Mock()), \
                mock.patch.object(messages, "send_with_session",
                                  return_value={"message_uid": "1#5", "created": "x", "body": "hi"}) as sw:
            st, _, raw = self.req("POST", "/api/messages/send", {"group_id": GID, "thread_id": TID, "body": " hi "})
        self.assertEqual(st, 200, raw)
        d = json.loads(raw)
        self.assertTrue(d["ok"])
        self.assertEqual(d["sent"]["message_uid"], "1#5")
        self.assertEqual(sw.call_args[0][1:], (GID, TID, "hi"))

    def test_send_empty_body_rejected(self):
        with mock.patch.object(messages, "send_with_session") as sw:
            for body in ("", "   ", None):
                st, _, raw = self.req("POST", "/api/messages/send", {"group_id": GID, "body": body})
                self.assertEqual(st, 400, raw)
            st, _, raw = self.req("POST", "/api/messages/send", {"body": "hi"})
            self.assertEqual(st, 400)
        sw.assert_not_called()

    def test_send_too_long_rejected(self):
        with mock.patch.object(messages, "send_with_session") as sw:
            st, _, _ = self.req("POST", "/api/messages/send",
                                {"group_id": GID, "body": "x" * (messages.MAX_BODY_CHARS + 1)})
        self.assertEqual(st, 400)
        sw.assert_not_called()

    def test_send_failure_reported(self):
        with mock.patch.object(self.server.msgs, "client", return_value=mock.Mock()), \
                mock.patch.object(messages, "send_with_session", side_effect=messages.SendUncertain("maybe sent")):
            st, _, raw = self.req("POST", "/api/messages/send", {"group_id": GID, "body": "hi"})
        d = json.loads(raw)
        self.assertEqual(st, 502)
        self.assertFalse(d["ok"])
        self.assertTrue(d["uncertain"])
        self.assertIn("maybe sent", d["message"])

    def test_index_has_composer_and_auto_refresh(self):
        st, _, raw = self.req("GET", "/")
        for needle in (b'id="replyBox"', b'Write a reply...', b'id="sendBtn"', b'id="autoPill"', b"Auto: On",
                       b"AUTO_MS = 15000", b"1.4.0" if b"1.4.0" in raw else b"Clip Puller"):
            self.assertIn(needle, raw)


class V150MessagesTests(TempDirs):
    def test_hls_map_init_segment_included(self):
        playlist = (
            b'#EXTM3U\n#EXT-X-VERSION:7\n'
            b'#EXT-X-MAP:URI="init.mp4"\n'
            b'#EXTINF:2.0,\nseg0.m4s\n#EXTINF:2.0,\nseg1.m4s\n'
        )
        segs = messages.hls_segments("https://cdn.example/a/v.m3u8", lambda u: playlist)
        self.assertEqual(segs, [
            "https://cdn.example/a/init.mp4",
            "https://cdn.example/a/seg0.m4s",
            "https://cdn.example/a/seg1.m4s",
        ])

    def test_hls_byterange_rejected(self):
        playlist = b'#EXTM3U\n#EXT-X-BYTERANGE:100@0\nseg0.ts\n'
        with self.assertRaises(psn_api.PSNError):
            messages.hls_segments("https://cdn.example/v.m3u8", lambda u: playlist)

    def test_fetch_bytes_rejects_oversized_instead_of_truncating(self):
        mc = object.__new__(messages.MessagesClient)
        mc.client = mock.Mock()
        mc.client._request.return_value = Resp(200, content=b"x" * 2048, ctype="video/MP2T")
        with self.assertRaises(psn_api.PSNError):
            mc.fetch_bytes("https://cdn.example/big.ts", limit=1024)

    def test_prune_cache_evicts_oldest_files(self):
        import os
        cdir = messages.cache_dir()
        cdir.mkdir(parents=True, exist_ok=True)
        f1 = cdir / "a.mp4"
        f2 = cdir / "b.mp4"
        f3 = cdir / "c.mp4"
        for i, f in enumerate((f1, f2, f3)):
            f.write_bytes(b"0" * 1000)
            t = time.time() - (300 - i * 100)
            os.utime(f, (t, t))
        removed = messages.prune_cache(max_bytes=1500)
        self.assertEqual(removed, 2)
        self.assertFalse(f1.exists())
        self.assertFalse(f2.exists())
        self.assertTrue(f3.exists())


if __name__ == "__main__":
    unittest.main()
