import base64
import json
import os
import shutil
import stat
import tempfile
import socket
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from ocremote import config, hubclient
from ocremote.hubclient import ClaimExpired, HubClient, HubError, Unauthorized

CLAIM_ID = "01jclaim000000000000000000"
DEVICE_ID = "01jdevice00000000000000000"
SECRET = "s" * 43


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    routes = {}      # (method, path) -> (status, body dict or None)
    seen = []

    def log_message(self, *a):
        pass

    def _handle(self):
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length) if length else b""
        self.seen.append({"method": self.command, "path": self.path, "headers": dict(self.headers),
                          "body": json.loads(body) if body else None})
        status, payload = self.routes.get((self.command, self.path), (404, {"error": {"code": "nf", "message": "no"}}))
        if status in (301, 302):
            self.send_response(status)
            self.send_header("Location", payload)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        data = json.dumps(payload).encode() if payload is not None else b""
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    do_GET = do_POST = do_DELETE = _handle


class HubClientTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()
        cls.url = "http://127.0.0.1:%d" % cls.server.server_address[1]

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def setUp(self):
        _Handler.routes = {}
        _Handler.seen = []
        self.hub = HubClient(self.url, None, timeout=5, allow_http=True)

    def test_refuses_http_without_allow(self):
        with self.assertRaises(HubError) as cm:
            HubClient(self.url, None)
        self.assertEqual(cm.exception.code, "insecure_url")
        with self.assertRaises(HubError):
            HubClient("ftp://example.com", None)
        with self.assertRaises(HubError):
            HubClient("https://user:pw@example.com", None)
        HubClient("https://example.com/", None)   # fine

    def claim_body(self, **over):
        b = {"claim_id": CLAIM_ID, "claim_secret": SECRET, "code": "ABCD-EFGH", "expires_at": 1765000600,
             "poll_interval": 5, "server_time": 1765000000, "add_url": "https://hub.example.com/printers/add"}
        b.update(over)
        return b

    def test_open_claim(self):
        _Handler.routes[("POST", "/api/v1/devices/claims")] = (201, self.claim_body(server_time=int(time.time()) + 50))
        c = self.hub.open_claim("printer", None, "1.0")
        self.assertEqual((c["claim_id"], c["claim_secret"], c["code"], c["expires_at"], c["poll_interval"],
                          c["add_url"]), (CLAIM_ID, SECRET, "ABCD-EFGH", 1765000600, 5,
                                          "https://hub.example.com/printers/add"))
        self.assertAlmostEqual(c["hub_offset_s"], 50, delta=3)
        req = _Handler.seen[-1]
        self.assertEqual(req["body"], {"name": "printer", "model": None, "agent_version": "1.0"})
        self.assertTrue(req["headers"]["User-Agent"].startswith("ocremote/"))
        self.assertEqual(req["headers"]["Content-Type"], "application/json")
        self.assertNotIn("Authorization", req["headers"])

    def test_open_claim_rejects_bad_fields(self):
        for over in ({"code": "abcd-efgh"}, {"code": "ABCD-EFG1"}, {"code": "ABCDEFGH"}, {"code": "ABCD-EFGH\n"},
                     {"code": 'ABCD-EF"H'}, {"code": None}, {"claim_id": "01J" + "0" * 23}, {"claim_id": "x/../y"},
                     {"claim_id": CLAIM_ID + "\n"}, {"claim_secret": ""}, {"claim_secret": "a b"},
                     {"expires_at": None}, {"expires_at": True}):
            _Handler.routes[("POST", "/api/v1/devices/claims")] = (201, self.claim_body(**over))
            with self.assertRaises(HubError, msg=over) as cm:
                self.hub.open_claim("p", None, "1")
            self.assertNotIn(SECRET, str(cm.exception))

    def test_open_claim_poll_interval(self):
        for value, want in ((2, 2), (30, 30), (1, 3), (31, 3), (2.5, 3), ("5", 3), (True, 3), (None, 3)):
            _Handler.routes[("POST", "/api/v1/devices/claims")] = (201, self.claim_body(poll_interval=value))
            self.assertEqual(self.hub.open_claim("p", None, "1")["poll_interval"], want, value)

    def test_open_claim_add_url(self):
        ok = "http://h.example:8000/printers/add?x=1&y=a%20b+c~d_e"
        for value, want in ((ok, ok), ("https://h/" + "a" * 190, "https://h/" + "a" * 190), ("https://h/" + "a" * 191, None), ("ftp://h/x", None),
                            ("javascript:alert(1)", None), ('https://h/"x', None), ("https://h/x;y", None),
                            ("https://h/x\nRUN_SHELL_COMMAND", None), ("https://h/x y", None), ("https://h/#x", None),
                            ("https://h|x", None), ("https:///x", None), (None, None), (5, None)):
            _Handler.routes[("POST", "/api/v1/devices/claims")] = (201, self.claim_body(add_url=value))
            self.assertEqual(self.hub.open_claim("p", None, "1")["add_url"], want, value)

    def test_open_claim_rate_limited(self):
        _Handler.routes[("POST", "/api/v1/devices/claims")] = (429, None)
        with self.assertRaises(HubError) as cm:
            self.hub.open_claim("p", None, "1")
        self.assertEqual(cm.exception.status, 429)

    def test_poll_claim(self):
        path = "/api/v1/devices/claims/%s/poll" % CLAIM_ID
        _Handler.routes[("POST", path)] = (200, {"status": "waiting"})
        self.assertEqual(self.hub.poll_claim(CLAIM_ID, SECRET), {"status": "waiting"})
        self.assertEqual(_Handler.seen[-1]["body"], {"claim_secret": SECRET})
        _Handler.routes[("POST", path)] = (200, {"status": "paired", "device_id": DEVICE_ID, "device_secret": SECRET,
                                                 "mqtt_url": "wss://b.example.com/mqtt", "topic_prefix": "ocr/v1",
                                                 "workspace": "Bob's \"Lab\";\nRUN_SHELL_COMMAND " + "x" * 50})
        r = self.hub.poll_claim(CLAIM_ID, SECRET)
        self.assertEqual((r["status"], r["device_id"], r["device_secret"], r["mqtt_url"], r["topic_prefix"]),
                         ("paired", DEVICE_ID, SECRET, "wss://b.example.com/mqtt", "ocr/v1"))
        # sanitized only: the agent's gcode builder refuses blocked command words on top of this
        self.assertEqual(r["workspace"], "Bob's LabRUN_SHELL_COMMAND xxxxxxxxxxxxx")
        self.assertEqual(len(r["workspace"]), 40)

    def test_poll_claim_rejects_bad_responses(self):
        path = "/api/v1/devices/claims/%s/poll" % CLAIM_ID
        good = {"status": "paired", "device_id": DEVICE_ID, "device_secret": SECRET}
        for body in ({"status": "pending"}, {}, dict(good, device_id="01J" + "0" * 23),
                     dict(good, device_id="a/#"), dict(good, device_secret=None)):
            _Handler.routes[("POST", path)] = (200, body)
            with self.assertRaises(HubError, msg=body):
                self.hub.poll_claim(CLAIM_ID, SECRET)
        _Handler.routes[("POST", path)] = (200, dict(good, topic_prefix="a/#", workspace="\n\"", mqtt_url=7))
        r = self.hub.poll_claim(CLAIM_ID, SECRET)
        self.assertEqual((r["topic_prefix"], r["workspace"], r["mqtt_url"]), (None, None, None))

    def test_poll_claim_expired_and_rate_limited(self):
        path = "/api/v1/devices/claims/%s/poll" % CLAIM_ID
        _Handler.routes[("POST", path)] = (404, {"error": {"code": "not_found", "message": "no"}})
        with self.assertRaises(ClaimExpired) as cm:
            self.hub.poll_claim(CLAIM_ID, SECRET)
        self.assertEqual(cm.exception.status, 404)
        self.assertIsInstance(cm.exception, HubError)
        _Handler.routes[("POST", path)] = (429, None)
        with self.assertRaises(HubError) as cm:
            self.hub.poll_claim(CLAIM_ID, SECRET)
        self.assertNotIsInstance(cm.exception, ClaimExpired)
        self.assertEqual(cm.exception.status, 429)

    def test_poll_claim_bad_id_not_sent(self):
        with self.assertRaises(HubError):
            self.hub.poll_claim("../../devices/self", SECRET)
        self.assertEqual(_Handler.seen, [])

    def test_token_basic_auth_and_offset(self):
        server_time = int(time.time()) + 100
        _Handler.routes[("POST", "/api/v1/devices/token")] = (200, {"token": "t", "expires_in": 3600,
                                                                     "server_time": server_time, "status": "active"})
        r = self.hub.token("dev1", "sec:ret")
        self.assertEqual(r["token"], "t")
        self.assertAlmostEqual(r["hub_offset_s"], 100, delta=3)
        auth = _Handler.seen[-1]["headers"]["Authorization"]
        self.assertEqual(base64.b64decode(auth.split(" ", 1)[1]), b"dev1:sec:ret")

    def test_token_without_server_time(self):
        _Handler.routes[("POST", "/api/v1/devices/token")] = (200, {"token": "t", "expires_in": 3600})
        self.assertEqual(self.hub.token("d", "s")["hub_offset_s"], 0.0)

    def test_unpair(self):
        _Handler.routes[("DELETE", "/api/v1/devices/self")] = (204, None)
        self.assertIsNone(self.hub.unpair("dev1", "secret"))
        self.assertEqual(_Handler.seen[-1]["method"], "DELETE")
        self.assertIn("Authorization", _Handler.seen[-1]["headers"])

    def test_401_is_unauthorized(self):
        _Handler.routes[("POST", "/api/v1/devices/token")] = (401, {"error": {"code": "unauthorized",
                                                                              "message": "bad credentials"}})
        with self.assertRaises(Unauthorized) as cm:
            self.hub.token("dev1", "topsecret")
        self.assertEqual(cm.exception.status, 401)
        self.assertNotIn("topsecret", str(cm.exception))

    def test_error_body_mapped(self):
        _Handler.routes[("POST", "/api/v1/devices/claims")] = (400, {"error": {"code": "invalid_code",
                                                                               "message": "Invalid\x1b[31m code"}})
        with self.assertRaises(HubError) as cm:
            self.hub.open_claim("n", None, "1")
        e = cm.exception
        self.assertNotIsInstance(e, Unauthorized)
        self.assertEqual((e.status, e.code), (400, "invalid_code"))
        self.assertEqual(str(e), "Invalid[31m code")   # control characters stripped

    def test_error_without_json_body(self):
        _Handler.routes[("POST", "/api/v1/devices/claims")] = (503, None)
        with self.assertRaises(HubError) as cm:
            self.hub.open_claim("n", None, "1")
        self.assertEqual(cm.exception.status, 503)
        self.assertIsNone(cm.exception.code)

    def test_redirect_not_followed(self):
        _Handler.routes[("POST", "/api/v1/devices/token")] = (302, self.url + "/elsewhere")
        with self.assertRaises(HubError) as cm:
            self.hub.token("d", "s")
        self.assertEqual(cm.exception.status, 302)
        self.assertEqual([r["path"] for r in _Handler.seen], ["/api/v1/devices/token"])

    def test_transport_error(self):
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
        s.close()
        hub = HubClient("http://127.0.0.1:%d" % port, None, timeout=2, allow_http=True)
        with self.assertRaises(HubError) as cm:
            hub.open_claim("n", None, "1")
        self.assertIsNone(cm.exception.status)

    def test_non_object_json(self):
        _Handler.routes[("POST", "/api/v1/devices/claims")] = (200, [1, 2])
        with self.assertRaises(HubError):
            self.hub.open_claim("n", None, "1")


class PairingFileTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp)
        self.cfg = config.Config()
        self.cfg.data_dir = os.path.join(self.tmp, "d")

    def test_roundtrip_0600_no_secret(self):
        hubclient.save_pairing(self.cfg, "ABCD-EFGH", 123.0, "https://h/add", CLAIM_ID)
        path = hubclient.pairing_path(self.cfg)
        self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)
        with open(path) as f:
            self.assertEqual(set(json.load(f)), {"code", "expires_at", "add_url", "claim_id"})
        self.assertEqual(hubclient.load_pairing(self.cfg), {"code": "ABCD-EFGH", "expires_at": 123.0,
                                                            "add_url": "https://h/add", "claim_id": CLAIM_ID})
        hubclient.delete_pairing(self.cfg)
        hubclient.delete_pairing(self.cfg)   # idempotent
        self.assertIsNone(hubclient.load_pairing(self.cfg))

    def test_load_revalidates(self):
        os.makedirs(self.cfg.data_dir)
        for d in ({"code": "ABCD-EFGH\n", "expires_at": 1}, {"code": "ABCD-EFGH"}, [], "x"):
            with open(hubclient.pairing_path(self.cfg), "w") as f:
                json.dump(d, f)
            self.assertIsNone(hubclient.load_pairing(self.cfg), d)
        with open(hubclient.pairing_path(self.cfg), "w") as f:
            json.dump({"code": "ABCD-EFGH", "expires_at": 1, "add_url": "https://h/\x1b[2J", "claim_id": "x"}, f)
        p = hubclient.load_pairing(self.cfg)
        self.assertEqual((p["add_url"], p["claim_id"]), (None, None))


if __name__ == "__main__":
    unittest.main()
