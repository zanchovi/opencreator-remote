import io
import json
import os
import shutil
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

from ocremote import cli, config, hubclient

CLAIM_ID = "01jclaim000000000000000000"
DEVICE_ID = "01jdevice00000000000000000"


class _Hub(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    seen = []
    unpair_status = 204

    def log_message(self, *a):
        pass

    def _send(self, status, payload):
        data = json.dumps(payload).encode() if payload is not None else b""
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(length)) if length else None
        self.seen.append((self.command, self.path, body))
        if self.path == "/api/v1/devices/token":
            return self._send(200, {"token": "t", "expires_in": 3600, "server_time": 0})
        self._send(404, None)

    def do_DELETE(self):
        self.seen.append((self.command, self.path, None))
        self._send(self.unpair_status, None)


class CliTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), _Hub)
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()
        cls.url = "http://127.0.0.1:%d" % cls.server.server_address[1]

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def setUp(self):
        _Hub.seen = []
        _Hub.unpair_status = 204
        self.tmp = tempfile.mkdtemp()
        self.env = {"OC_CONFIG_DIR": os.path.join(self.tmp, "c"), "OC_PLUGIN_DATA": os.path.join(self.tmp, "d")}
        os.makedirs(self.env["OC_CONFIG_DIR"])
        with open(os.path.join(self.env["OC_CONFIG_DIR"], "remote.conf"), "w") as f:
            f.write("[remote]\n# Turns the agent on.\nenabled: false\nhub_url:\n")
        patches = [mock.patch.dict(os.environ, self.env), mock.patch.object(cli, "_restart_agent")]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    def tearDown(self):
        shutil.rmtree(self.tmp)

    def run_cli(self, argv, stdin=""):
        out, err = io.StringIO(), io.StringIO()
        with mock.patch("sys.stdin", io.StringIO(stdin)), mock.patch("sys.stdout", out), \
                mock.patch("sys.stderr", err):
            rc = cli.main(argv)
        return rc, out.getvalue(), err.getvalue()

    def cfg(self):
        return config.load(self.env)

    def write_pairing(self, code, life=600, add_url="https://hub.example.com/printers/add"):
        hubclient.save_pairing(self.cfg(), code, time.time() + life, add_url, CLAIM_ID)

    def write_creds(self, hub_url, workspace="Bob's Lab"):
        config.save_credentials(self.cfg(), {"device_id": DEVICE_ID, "device_secret": "s" * 43,
                                             "hub_url": hub_url, "workspace": workspace})

    def fake_time(self, script=None):
        """Patch the CLI's clock and sleep; script maps the n-th sleep call to an action."""
        now = [0.0]
        calls = [0]

        def sleep(sec):
            calls[0] += 1
            now[0] += sec
            action = (script or {}).get(calls[0])
            if action is not None:
                action()

        for name, fn in (("_now", lambda: now[0]), ("_sleep", sleep)):
            patcher = mock.patch.object(cli, name, fn)
            patcher.start()
            self.addCleanup(patcher.stop)
        return now

    def test_pair_sets_conf_and_waits_for_agent(self):
        hub = "https://hub.example.com"
        self.fake_time({2: lambda: self.write_pairing("ABCD-EFGH"),
                        5: lambda: self.write_pairing("WXYZ-2345"),
                        8: lambda: self.write_creds(hub)})
        rc, out, err = self.run_cli(["pair", hub + "/"])
        self.assertEqual(rc, 0, err)
        self.assertIn("Pairing code: ABCD-EFGH \u2014 enter it at https://hub.example.com/printers/add\n", out)
        self.assertIn("Pairing code: WXYZ-2345 \u2014 enter it at", out)
        self.assertEqual(out.count("Pairing code: ABCD-EFGH"), 1)       # shown again only when it changes
        self.assertTrue(out.endswith("Paired. This printer is now in Bob's Lab.\n"), out)
        cfg = self.cfg()
        self.assertTrue(cfg.enabled)
        self.assertEqual(cfg.hub_url, hub)
        self.assertFalse(cfg.allow_insecure_http)
        with open(cfg.path) as f:
            self.assertIn("# Turns the agent on.", f.read())   # comments kept
        cli._restart_agent.assert_called_once_with()
        self.assertEqual(_Hub.seen, [])                       # the CLI never talks to the hub

    def test_pair_allow_http(self):
        self.fake_time({1: lambda: self.write_creds(self.url)})
        rc, out, err = self.run_cli(["pair", self.url, "--allow-http"])
        self.assertEqual(rc, 0, err)
        cfg = self.cfg()
        self.assertTrue(cfg.allow_insecure_http)
        self.assertEqual(cfg.hub_url, self.url)

    def test_pair_http_needs_flag(self):
        rc, _, err = self.run_cli(["pair", self.url])
        self.assertEqual(rc, 1)
        self.assertIn("--allow-http", err)
        self.assertFalse(self.cfg().enabled)
        cli._restart_agent.assert_not_called()

    def test_pair_bad_url(self):
        for url in ("ftp://h", "https://u:p@h", "https://h/?x=1", "nonsense"):
            rc, _, err = self.run_cli(["pair", url])
            self.assertEqual(rc, 1, url)
        self.assertEqual(self.cfg().hub_url, "")

    def test_pair_without_url_uses_remote_conf(self):
        with open(self.cfg().path, "w") as f:
            f.write("[remote]\nenabled: false\nhub_url: https://hub.example.com\n")
        self.fake_time({1: lambda: self.write_creds("https://hub.example.com", workspace=None)})
        rc, out, err = self.run_cli(["pair"])
        self.assertEqual(rc, 0, err)
        self.assertTrue(self.cfg().enabled)
        self.assertIn("Paired. This printer is now in your hub.", out)

    def test_pair_without_any_url(self):
        rc, _, err = self.run_cli(["pair"])
        self.assertEqual(rc, 1)
        self.assertIn("hub_url", err)

    def test_pair_ignores_credentials_for_another_hub(self):
        self.write_creds("https://old.example.com")
        self.fake_time({3: lambda: self.write_creds("https://hub.example.com", workspace="New")})
        rc, out, err = self.run_cli(["pair", "https://hub.example.com"])
        self.assertEqual(rc, 0, err)
        self.assertIn("now in New.", out)

    def test_already_paired(self):
        with open(self.cfg().path, "w") as f:
            f.write("[remote]\nenabled: true\nhub_url: https://hub.example.com\n")
        self.write_creds("https://hub.example.com")
        rc, out, _ = self.run_cli(["pair", "https://hub.example.com"])
        self.assertEqual(rc, 0)
        self.assertIn("Already paired", out)
        cli._restart_agent.assert_not_called()

    def test_pair_no_code_from_agent_times_out(self):
        now = self.fake_time()
        rc, _, err = self.run_cli(["pair", "https://hub.example.com"])
        self.assertEqual(rc, 2)
        self.assertIn("did not show a pairing code", err)
        self.assertGreaterEqual(now[0], 60)
        self.assertLess(now[0], 62)

    def test_pair_expired_or_bad_pairing_file_ignored(self):
        self.write_pairing("ABCD-EFGH", life=-5)
        self.fake_time()
        rc, out, _ = self.run_cli(["pair", "https://hub.example.com"])
        self.assertEqual(rc, 2)
        self.assertNotIn("Pairing code", out)

    def test_pair_times_out_after_15_minutes(self):
        now = self.fake_time({1: lambda: self.write_pairing("ABCD-EFGH", life=10000)})
        rc, out, err = self.run_cli(["pair", "https://hub.example.com"])
        self.assertEqual(rc, 2)
        self.assertIn("Pairing code: ABCD-EFGH", out)
        self.assertIn("not paired after 15 minutes", err)
        self.assertGreaterEqual(now[0], 15 * 60)

    def test_pair_ctrl_c(self):
        def interrupt():
            raise KeyboardInterrupt
        self.fake_time({1: lambda: self.write_pairing("ABCD-EFGH"), 2: interrupt})
        rc, out, _ = self.run_cli(["pair", "https://hub.example.com"])
        self.assertEqual(rc, 2)
        self.assertIn("Stopped waiting", out)
        self.assertTrue(self.cfg().enabled)          # the printer keeps pairing

    def test_ascii_stdout_falls_back_to_hyphen(self):
        raw = io.BytesIO()
        ascii_out = io.TextIOWrapper(raw, encoding="ascii")
        with mock.patch("sys.stdout", ascii_out):
            cli._say("Pairing code: ABCD-EFGH \u2014 enter it at x")
        ascii_out.flush()
        self.assertEqual(raw.getvalue(), b"Pairing code: ABCD-EFGH - enter it at x\n")

    def test_unpair(self):
        with open(self.cfg().path, "w") as f:
            f.write("[remote]\nenabled: true\nhub_url: %s\nallow_insecure_http: true\n" % self.url)
        self.write_creds(self.url)
        self.write_pairing("ABCD-EFGH")
        rc, out, err = self.run_cli(["unpair"])
        self.assertEqual(rc, 0, err)
        self.assertIn(("DELETE", "/api/v1/devices/self", None), _Hub.seen)
        self.assertIsNone(config.load_credentials(self.cfg()))
        self.assertFalse(os.path.exists(hubclient.pairing_path(self.cfg())))
        self.assertFalse(self.cfg().enabled)

    def test_unpair_while_pairing(self):
        self.write_pairing("ABCD-EFGH")
        rc, out, _ = self.run_cli(["unpair"])
        self.assertEqual(rc, 0)
        self.assertIn("Not paired.", out)
        self.assertIsNone(hubclient.load_pairing(self.cfg()))

    def test_unpair_hub_failure_still_removes_locally(self):
        with open(self.cfg().path, "w") as f:
            f.write("[remote]\nenabled: true\nhub_url: %s\nallow_insecure_http: true\n" % self.url)
        self.write_creds(self.url)
        _Hub.unpair_status = 500
        rc, _, err = self.run_cli(["unpair"])
        self.assertEqual(rc, 0)
        self.assertIn("warning", err)
        self.assertIsNone(config.load_credentials(self.cfg()))

    def test_status(self):
        rc, out, _ = self.run_cli(["status"])
        self.assertEqual(rc, 0)
        self.assertIn("enabled: false", out)
        self.assertIn("device_id: not paired", out)
        self.assertIn("ca_bundle: ", out)
        self.assertNotIn("pairing:", out)
        self.write_pairing("ABCD-EFGH", life=300)
        rc, out, _ = self.run_cli(["status"])
        self.assertRegex(out, r"pairing: code ABCD-EFGH \(expires in (29[0-9]|300)s\)\n")
        with open(self.cfg().path, "w") as f:
            f.write("[remote]\nenabled: true\nhub_url: %s\nallow_insecure_http: true\n" % self.url)
        self.write_creds(self.url)
        rc, out, err = self.run_cli(["status", "--check"])
        self.assertEqual(rc, 0, err)
        self.assertIn("device_id: %s" % DEVICE_ID, out)
        self.assertNotIn("pairing:", out)
        self.assertIn("hub: credentials accepted", out)
        self.assertIn("clock offset:", out)
        self.assertNotIn("s" * 43, out)


if __name__ == "__main__":
    unittest.main()
