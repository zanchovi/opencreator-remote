"""The agent's pairing loop (PROTOCOL.md 1.3): claim, code on the printer, poll, credentials."""
import json
import os
import re
import shutil
import stat
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from ocremote import agent, config, hubclient
from ocremote.agent import CHANGED, PAIRED, STOP, FileWatcher, Pairing, pairing_gcode
from ocremote.hubclient import ClaimExpired, HubClient, HubError
from ocremote.moonraker import MoonrakerError

CLAIM_A = "01jclaimaaaaaaaaaaaaaaaaaa"
CLAIM_B = "01jclaimbbbbbbbbbbbbbbbbbb"
DEVICE_ID = "01jdevice00000000000000000"
SECRET = "c" * 43
DEV_SECRET = "d" * 43
ADD_URL = "https://hub.example.com/printers/add"

CODE_LINES = [
    "M117 Pair: ABCD-EFGH",
    'RESPOND TYPE=command MSG="action:prompt_begin OpenCreator Remote"',
    'RESPOND TYPE=command MSG="action:prompt_text Pairing code: ABCD-EFGH"',
    'RESPOND TYPE=command MSG="action:prompt_text Enter it at https://hub.example.com/printers/add"',
    'RESPOND TYPE=command MSG="action:prompt_footer_button Close|RESPOND TYPE=command MSG=action:prompt_end"',
    'RESPOND TYPE=command MSG="action:prompt_show"',
]
PAIRED_LINES = [
    'RESPOND TYPE=command MSG="action:prompt_begin OpenCreator Remote"',
    'RESPOND TYPE=command MSG="action:prompt_text Added to Bob\'s Lab"',
    'RESPOND TYPE=command MSG="action:prompt_footer_button Close|RESPOND TYPE=command MSG=action:prompt_end"',
    'RESPOND TYPE=command MSG="action:prompt_show"',
    "M117 Remote: paired",
]
CLOSE_LINES = ['RESPOND TYPE=command MSG="action:prompt_end"', "M117"]

# Every line we may send: M117 or a RESPOND whose MSG is one quoted string with nothing after it.
_SAFE_LINE = re.compile(r'^(M117( [A-Za-z0-9 :._-]*)?|RESPOND TYPE=command MSG="action:prompt_[a-z_]+'
                        r'( [A-Za-z0-9 :/._~%?&=+\'|-]*)?")\Z')


def claim(code="ABCD-EFGH", claim_id=CLAIM_A, add_url=ADD_URL, life=600, interval=3):
    return {"claim_id": claim_id, "claim_secret": SECRET, "code": code, "expires_at": 1765000000 + life,
            "server_time": 1765000000, "poll_interval": interval, "add_url": add_url, "hub_offset_s": 0.0}


def paired(workspace="Bob's Lab"):
    return {"status": "paired", "device_id": DEVICE_ID, "device_secret": DEV_SECRET,
            "mqtt_url": "wss://b.example.com/mqtt", "topic_prefix": "ocr/v1", "workspace": workspace}


class FakeHub(object):
    def __init__(self):
        self.opens, self.polls = [], []
        self.open_results, self.poll_results = [], []

    @staticmethod
    def _next(results):
        r = results.pop(0)
        if isinstance(r, Exception):
            raise r
        return r

    def open_claim(self, name, model, agent_version):
        self.opens.append((name, model, agent_version))
        return self._next(self.open_results)

    def poll_claim(self, claim_id, claim_secret):
        self.polls.append((claim_id, claim_secret))
        return self._next(self.poll_results)


class FakeMoonraker(object):
    def __init__(self):
        self.scripts = []
        self.down = False

    def gcode(self, script):
        if self.down:
            raise MoonrakerError("Klippy host not connected")
        self.scripts.append(script.split("\n"))


def assert_safe(test, scripts):
    for lines in scripts:
        for line in lines:
            test.assertRegex(line, _SAFE_LINE)
            test.assertNotIn(";", line)
            test.assertNotIn("RUN_SHELL_COMMAND", line.upper())
            test.assertIn(line.count('"'), (0, 2))


class PairingTestBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp)
        self.env = {"OC_CONFIG_DIR": os.path.join(self.tmp, "c"), "OC_PLUGIN_DATA": os.path.join(self.tmp, "d")}
        os.makedirs(self.env["OC_CONFIG_DIR"])
        self.conf("enabled: true\nhub_url: https://hub.example.com\n")
        self.now = [1000.0]
        self.stop, self.wake = threading.Event(), threading.Event()
        self.mr = FakeMoonraker()

    def conf(self, text):
        with open(os.path.join(self.env["OC_CONFIG_DIR"], "remote.conf"), "w") as f:
            f.write("[remote]\n" + text)

    def clock(self):
        return self.now[0]

    def make(self, hub):
        gate = agent.evaluate_gate(self.env)
        self.assertTrue(gate.pair)
        gate = gate._replace(hub=hub)
        self.cfg = gate.cfg
        watcher = FileWatcher(agent.watch_paths(self.env), clock=self.clock)
        return Pairing(gate, watcher, self.stop, self.wake, self.env, clock=self.clock, moonraker=self.mr)

    def pairing_file(self):
        return hubclient.load_pairing(self.cfg)


class PairingLoopTest(PairingTestBase):
    def setUp(self):
        PairingTestBase.setUp(self)
        self.hub = FakeHub()
        self.p = self.make(self.hub)

    def test_shows_code(self):
        self.hub.open_results = [claim()]
        with self.assertLogs("ocremote", "INFO") as logs:
            self.assertIsNone(self.p.step())
        self.assertEqual(self.mr.scripts, [CODE_LINES])
        self.assertEqual(self.hub.opens[0][1:], (None, agent.VERSION))
        self.assertIn("pairing code ABCD-EFGH: enter it at %s (expires in 600s)" % ADD_URL, logs.output[0])
        self.assertNotIn(SECRET, "\n".join(logs.output))
        path = hubclient.pairing_path(self.cfg)
        self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)
        with open(path) as f:
            raw = f.read()
        self.assertNotIn(SECRET, raw)
        d = json.loads(raw)
        self.assertEqual((d["code"], d["add_url"], d["claim_id"]), ("ABCD-EFGH", ADD_URL, CLAIM_A))
        self.assertAlmostEqual(d["expires_at"], time.time() + 600, delta=5)
        self.assertEqual(self.p.next_wake(), 1003)   # polls every poll_interval

    def test_no_add_url_falls_back_to_hub_url(self):
        self.hub.open_results = [claim(add_url=None)]
        with self.assertLogs("ocremote", "INFO"):
            self.p.step()
        self.assertIn('RESPOND TYPE=command MSG="action:prompt_text Enter it at https://hub.example.com"',
                      self.mr.scripts[0])

    def test_waiting_then_paired(self):
        self.hub.open_results = [claim()]
        self.hub.poll_results = [{"status": "waiting"}, paired()]
        with self.assertLogs("ocremote", "INFO") as logs:
            self.p.step()
            self.now[0] += 1
            self.assertIsNone(self.p.step())            # not due yet
            self.assertEqual(self.hub.polls, [])
            self.now[0] += 2
            self.assertIsNone(self.p.step())            # waiting
            self.assertEqual(self.hub.polls, [(CLAIM_A, SECRET)])
            self.now[0] += 3
            self.assertEqual(self.p.step(), PAIRED)
        creds = config.load_credentials(self.cfg)
        self.assertEqual(creds, {"device_id": DEVICE_ID, "device_secret": DEV_SECRET,
                                 "mqtt_url": "wss://b.example.com/mqtt", "topic_prefix": "ocr/v1",
                                 "workspace": "Bob's Lab", "hub_url": "https://hub.example.com"})
        self.assertEqual(stat.S_IMODE(os.stat(self.cfg.credentials_path).st_mode), 0o600)
        self.assertIsNone(self.pairing_file())
        self.assertFalse(os.path.exists(hubclient.pairing_path(self.cfg)))
        self.assertEqual(self.mr.scripts, [CODE_LINES, PAIRED_LINES])
        self.assertNotIn(DEV_SECRET, "\n".join(logs.output))
        gate = agent.evaluate_gate(self.env)        # next: a normal session for the same hub
        self.assertFalse(gate.pair)
        self.assertEqual(gate.creds["device_id"], DEVICE_ID)

    def test_expired_on_hub_opens_new_claim(self):
        self.hub.open_results = [claim(), claim(code="WXYZ-2345", claim_id=CLAIM_B)]
        self.hub.poll_results = [ClaimExpired("gone", status=404)]
        with self.assertLogs("ocremote", "INFO"):
            self.p.step()
            self.now[0] += 3
            self.assertIsNone(self.p.step())
        self.assertEqual(len(self.hub.opens), 2)
        self.assertEqual(self.mr.scripts[1][0], "M117 Pair: WXYZ-2345")
        self.assertIn('RESPOND TYPE=command MSG="action:prompt_text Pairing code: WXYZ-2345"', self.mr.scripts[1])
        self.assertEqual(self.pairing_file()["code"], "WXYZ-2345")
        self.assertEqual(self.p.claim["claim_id"], CLAIM_B)

    def test_expired_locally_with_hub_down_clears_the_screen(self):
        self.hub.open_results = [claim(life=60), HubError("cannot reach the hub"), claim(code="WXYZ-2345")]
        self.hub.poll_results = [ClaimExpired("gone", status=404)]     # the last poll of the old code
        with self.assertLogs("ocremote", "INFO"):
            self.p.step()
            self.now[0] += 60
            self.assertIsNone(self.p.step())
        self.assertEqual(self.mr.scripts[-1], CLOSE_LINES)
        self.assertIsNone(self.pairing_file())
        self.assertIsNone(self.p.claim)
        self.now[0] += 5
        with self.assertLogs("ocremote", "INFO"):
            self.p.step()
        self.assertEqual(self.mr.scripts[-1][0], "M117 Pair: WXYZ-2345")

    def test_code_entered_in_its_last_second_still_pairs(self):
        """The last regular poll said waiting, the user attached right after; the poll past expiry collects it."""
        self.hub.open_results = [claim(life=60)]
        self.hub.poll_results = [{"status": "waiting"}, paired()]
        with self.assertLogs("ocremote", "INFO"):
            self.p.step()
            self.now[0] = 1059
            self.assertIsNone(self.p.step())
            self.now[0] = 1062                            # expired locally; next poll due
            self.assertEqual(self.p.step(), PAIRED)
        self.assertEqual(len(self.hub.opens), 1)
        self.assertEqual(config.load_credentials(self.cfg)["device_id"], DEVICE_ID)

    def test_expired_code_is_polled_once_more_before_a_new_one(self):
        self.hub.open_results = [claim(life=60), claim(code="WXYZ-2345", claim_id=CLAIM_B)]
        self.hub.poll_results = [ClaimExpired("gone", status=404)]
        with self.assertLogs("ocremote", "INFO"):
            self.p.step()
            self.now[0] = 1060
            self.p.step()
        self.assertEqual(self.hub.polls, [(CLAIM_A, SECRET)])
        self.assertEqual(self.p.claim["claim_id"], CLAIM_B)

    def test_expired_code_hub_unreachable_keeps_polling_then_pairs(self):
        self.hub.open_results = [claim(life=60)]
        self.hub.poll_results = [HubError("cannot reach the hub"), paired()]
        with self.assertLogs("ocremote", "INFO"):
            self.p.step()
            self.now[0] = 1060
            self.assertIsNone(self.p.step())
            self.assertEqual(self.p.claim["claim_id"], CLAIM_A)        # kept: it may have been attached
            self.assertEqual(self.mr.scripts[-1], CLOSE_LINES)          # but the dead code is off the screen
            self.assertEqual(self.p.next_wake(), min(self.p.retry_at, self.p.watcher.next_check))
            self.now[0] = self.p.retry_at
            self.assertEqual(self.p.step(), PAIRED)
        self.assertEqual(len(self.hub.opens), 1)

    def test_expired_code_given_up_after_the_last_poll_window(self):
        self.hub.open_results = [claim(life=60), claim(code="WXYZ-2345", claim_id=CLAIM_B)]
        self.hub.poll_results = [HubError("cannot reach the hub")] * 20
        with self.assertLogs("ocremote", "INFO"):
            self.p.step()
            self.now[0] = 1060
            while self.p.claim["claim_id"] == CLAIM_A:
                self.assertLess(self.now[0], 1060 + agent.LAST_POLL_WINDOW_S + 61)
                self.p.step()
                self.now[0] = max(self.p.retry_at, self.p.next_poll)
        self.assertGreaterEqual(self.now[0], 1060 + agent.LAST_POLL_WINDOW_S)
        self.assertEqual(len(self.hub.opens), 2)

    def test_hub_still_waiting_after_local_expiry_keeps_the_code(self):
        """Clocks differ: the hub still takes the code, so it stays until the hub says it expired."""
        self.hub.open_results = [claim(life=60), claim(code="WXYZ-2345", claim_id=CLAIM_B)]
        self.hub.poll_results = [{"status": "waiting"}, ClaimExpired("gone", status=404)]
        with self.assertLogs("ocremote", "INFO"):
            self.p.step()
            self.now[0] = 1060
            self.p.step()
            self.assertEqual(self.p.claim["claim_id"], CLAIM_A)
            self.assertEqual(self.mr.scripts, [CODE_LINES])
            self.now[0] = 1063
            self.p.step()
        self.assertEqual(self.p.claim["claim_id"], CLAIM_B)

    def test_network_errors_back_off_and_keep_the_code(self):
        self.hub.open_results = [claim()]
        self.hub.poll_results = [HubError("cannot reach the hub")] * 6 + [{"status": "waiting"}]
        with self.assertLogs("ocremote", "INFO"):
            self.p.step()
            delays = []
            self.now[0] += 3
            for _ in range(6):
                self.p.step()
                delays.append(self.p.retry_at - self.now[0])
                self.now[0] = self.p.retry_at
            self.p.step()
        self.assertEqual(delays, [5, 10, 20, 40, 60, 60])
        self.assertEqual(len(self.hub.opens), 1)          # same code throughout
        self.assertEqual(self.mr.scripts, [CODE_LINES])
        self.assertEqual(self.pairing_file()["code"], "ABCD-EFGH")
        self.assertEqual(self.p.retry_at, 0.0)            # success resets

    def test_rate_limited_waits_60s(self):
        self.hub.open_results = [HubError("slow down", status=429), claim()]
        with self.assertLogs("ocremote", "WARNING"):
            self.p.step()
        self.assertEqual(self.p.retry_at, 1060)
        self.now[0] += 59
        self.p.step()
        self.assertEqual(len(self.hub.opens), 1)
        self.now[0] += 1
        with self.assertLogs("ocremote", "INFO"):
            self.p.step()
        self.assertEqual(self.mr.scripts, [CODE_LINES])
        self.hub.poll_results = [HubError("slow down", status=429)]
        self.now[0] += 3
        with self.assertLogs("ocremote", "WARNING"):
            self.p.step()
        self.assertEqual(self.p.retry_at, self.now[0] + 60)

    def test_display_retried_on_next_poll_when_klippy_down(self):
        self.mr.down = True
        self.hub.open_results = [claim()]
        self.hub.poll_results = [{"status": "waiting"}, {"status": "waiting"}, {"status": "waiting"}]
        with self.assertLogs("ocremote", "INFO") as logs:
            self.p.step()
            self.now[0] += 3
            self.p.step()
        self.assertEqual(self.mr.scripts, [])
        self.assertEqual(sum("cannot show the pairing code" in line for line in logs.output), 1)  # once
        self.mr.down = False
        self.now[0] += 3
        self.p.step()
        self.assertEqual(self.mr.scripts, [CODE_LINES])
        self.now[0] += 3
        self.p.step()
        self.assertEqual(self.mr.scripts, [CODE_LINES])   # shown once per code

    def test_disabled_mid_loop_stops_and_closes_prompt(self):
        self.hub.open_results = [claim()]
        self.hub.poll_results = [{"status": "waiting"}]
        with self.assertLogs("ocremote", "INFO"):
            self.p.step()
        self.conf("enabled: false\nhub_url: https://hub.example.com\n")
        self.now[0] += 31
        with self.assertLogs("ocremote", "INFO"):
            self.assertEqual(self.p.step(), CHANGED)
        self.assertEqual(self.mr.scripts, [CODE_LINES, CLOSE_LINES])
        self.assertIsNone(self.pairing_file())
        self.assertEqual(self.hub.polls, [])

    def test_unrelated_change_keeps_the_code(self):
        self.hub.open_results = [claim()]
        self.hub.poll_results = [{"status": "waiting"}]
        with self.assertLogs("ocremote", "INFO"):
            self.p.step()
        self.conf("enabled: true\nhub_url: https://hub.example.com\nmax_bed_temp: 110\n")
        self.now[0] += 31
        self.assertIsNone(self.p.step())
        self.assertEqual(len(self.hub.opens), 1)
        self.assertEqual(self.mr.scripts, [CODE_LINES])

    def test_hub_changed_mid_loop_restarts(self):
        self.hub.open_results = [claim()]
        with self.assertLogs("ocremote", "INFO"):
            self.p.step()
        self.conf("enabled: true\nhub_url: https://other.example.com\n")
        self.now[0] += 31
        with self.assertLogs("ocremote", "INFO"):
            self.assertEqual(self.p.step(), CHANGED)
        self.assertEqual(self.mr.scripts[-1], CLOSE_LINES)

    def test_sigterm_stops_and_closes_prompt(self):
        self.hub.open_results = [claim()]
        with self.assertLogs("ocremote", "INFO"):
            self.p.step()
        self.stop.set()
        self.assertEqual(self.p.step(), STOP)
        self.assertEqual(self.mr.scripts, [CODE_LINES, CLOSE_LINES])
        self.assertIsNone(self.pairing_file())

    def test_stop_before_anything_shown_sends_nothing(self):
        self.stop.set()
        self.assertEqual(self.p.run(), STOP)
        self.assertEqual(self.mr.scripts, [])
        self.assertEqual(self.hub.opens, [])


class PairingGcodeTest(unittest.TestCase):
    """pairing_gcode is the injection boundary: hub strings end up inside RESPOND MSG="..."."""

    EVIL = ['ABCD-EFGH\nRUN_SHELL_COMMAND CMD=x', 'ABCD-EFGH"', 'ABCD-EFGH;', 'abcd-efgh', 'ABCD-EFGH ',
            "ABCD-EFGΗ", None, 5]

    def test_exact_lines(self):
        self.assertEqual(pairing_gcode("code", code="ABCD-EFGH", add_url=ADD_URL), CODE_LINES)
        self.assertEqual(pairing_gcode("paired", workspace="Bob's Lab"), PAIRED_LINES)
        self.assertEqual(pairing_gcode("close"), CLOSE_LINES)

    def test_bad_code_refused(self):
        for code in self.EVIL:
            with self.assertRaises(ValueError, msg=code):
                pairing_gcode("code", code=code, add_url=ADD_URL)

    def test_bad_add_url_dropped(self):
        for url in ('https://h/x"\nRUN_SHELL_COMMAND', "https://h/x;RUN_SHELL_COMMAND", 'https://h/"',
                    "https://h/RUN_SHELL_COMMAND", "https://h/run_shell_command?x", "https://h/x#y",
                    "https://h/x|RESPOND", "https://h/a\\b", "https://h/" + "a" * 200, "ftp://h/x"):
            lines = pairing_gcode("code", code="ABCD-EFGH", add_url=url)
            self.assertIn('RESPOND TYPE=command MSG="action:prompt_text Enter it in your hub under Add printer"',
                          lines, url)
            assert_safe(self, [lines])

    def test_bad_workspace_sanitized_or_dropped(self):
        cases = {'Lab";\nRUN_SHELL_COMMAND CMD=rm': "Added to your hub",
                 "Lab\n\"x\";y": "Added to Labxy",
                 "RUN_SHELL_COMMAND": "Added to your hub",
                 'evil" MSG="x': "Added to evil MSGx",
                 "\n\n": "Added to your hub",
                 None: "Added to your hub"}
        for ws, text in cases.items():
            lines = pairing_gcode("paired", workspace=ws)
            self.assertEqual(lines[1], 'RESPOND TYPE=command MSG="action:prompt_text %s"' % text, ws)
            assert_safe(self, [lines])


class _HubHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    claim_body = {}
    poll_body = {}

    def log_message(self, *a):
        pass

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        self.rfile.read(length)
        body = self.claim_body if self.path == "/api/v1/devices/claims" else self.poll_body
        data = json.dumps(body).encode()
        self.send_response(201 if self.path == "/api/v1/devices/claims" else 200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


class HostileHubTest(PairingTestBase):
    """A real HubClient against a hub that returns hostile strings: no gcode may carry them."""

    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), _HubHandler)
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()
        cls.url = "http://127.0.0.1:%d" % cls.server.server_address[1]

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def setUp(self):
        PairingTestBase.setUp(self)
        self.conf("enabled: true\nhub_url: %s\nallow_insecure_http: true\n" % self.url)
        self.p = self.make(HubClient(self.url, None, timeout=5, allow_http=True))

    def body(self, **over):
        b = dict(claim(), **over)
        del b["hub_offset_s"]
        return b

    def test_hostile_code_never_displayed(self):
        for code in ('ABCD-EFGH\nRUN_SHELL_COMMAND CMD=x', 'ABCD-EFGH";RUN_SHELL_COMMAND', "ABCD-EFGH\n"):
            _HubHandler.claim_body = self.body(code=code)
            self.p.retry_at = 0.0
            with self.assertLogs("ocremote", "WARNING") as logs:
                self.assertIsNone(self.p.step())
            self.assertIn("malformed code", logs.output[0])
        self.assertEqual(self.mr.scripts, [])
        self.assertIsNone(self.pairing_file())

    def test_hostile_add_url_and_workspace(self):
        _HubHandler.claim_body = self.body(add_url='https://h/a";\nRUN_SHELL_COMMAND CMD=x;')
        _HubHandler.poll_body = dict(paired(), workspace='W";\nRUN_SHELL_COMMAND CMD=x ;"')
        with self.assertLogs("ocremote", "INFO"):
            self.p.step()
            self.now[0] += 3
            self.assertEqual(self.p.step(), PAIRED)
        self.assertEqual(len(self.mr.scripts), 2)
        self.assertIn('RESPOND TYPE=command MSG="action:prompt_text Enter it at %s"' % self.url,
                      self.mr.scripts[0])
        self.assertIn('RESPOND TYPE=command MSG="action:prompt_text Added to your hub"', self.mr.scripts[1])
        assert_safe(self, self.mr.scripts)
        self.assertEqual(config.load_credentials(self.cfg)["workspace"], "WRUN_SHELL_COMMAND CMDx")


if __name__ == "__main__":
    unittest.main()
