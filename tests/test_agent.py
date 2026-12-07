import json
import logging
import os
import shutil
import tempfile
import threading
import time
import unittest
from unittest import mock

from ocremote import agent, config, protocol
from ocremote.agent import (Backoff, FileWatcher, Poller, Publisher, evaluate_gate, parse_mqtt_url,
                            parse_token, poll_interval, refresh_delay)
from ocremote.hubclient import HubError, Unauthorized
from ocremote.moonraker import MoonrakerError


class MqttUrlTest(unittest.TestCase):
    def test_secure(self):
        u = parse_mqtt_url("mqtts://broker.example.com")
        self.assertEqual((u.transport, u.host, u.port, u.tls), ("tcp", "broker.example.com", 8883, True))
        self.assertEqual(parse_mqtt_url("mqtts://b:1234").port, 1234)
        w = parse_mqtt_url("wss://b.example.com")
        self.assertEqual((w.transport, w.port, w.path, w.tls), ("websockets", 443, "/mqtt", True))
        self.assertEqual(parse_mqtt_url("wss://b:8443/ws/mqtt").path, "/ws/mqtt")

    def test_insecure_needs_flag(self):
        for url in ("mqtt://b", "ws://b/mqtt"):
            with self.assertRaises(ValueError):
                parse_mqtt_url(url)
        self.assertEqual(parse_mqtt_url("mqtt://b", True).port, 1883)
        self.assertEqual(parse_mqtt_url("ws://b", True)[:4], ("websockets", "b", 80, "/mqtt"))

    def test_rejects(self):
        for url in ("", "http://b", "mqtts://", "mqtts://u:p@b", "mqtts://b/x", "wss://b/mqtt?x=1",
                    "mqtts://b:notaport"):
            with self.assertRaises(ValueError, msg=url):
                parse_mqtt_url(url, True)


class GateTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.env = {"OC_CONFIG_DIR": os.path.join(self.tmp, "c"), "OC_PLUGIN_DATA": os.path.join(self.tmp, "d")}
        os.makedirs(self.env["OC_CONFIG_DIR"])

    def tearDown(self):
        shutil.rmtree(self.tmp)

    def conf(self, text):
        with open(os.path.join(self.env["OC_CONFIG_DIR"], "remote.conf"), "w") as f:
            f.write("[remote]\n" + text)

    def pair(self, **extra):
        cfg = config.load(self.env)
        d = {"device_id": "01jdev", "device_secret": "s"}
        d.update(extra)
        config.save_credentials(cfg, d)

    def test_missing_conf_is_disabled(self):
        self.assertIn("disabled", evaluate_gate(self.env).reason)

    def test_disabled(self):
        self.conf("enabled: false\nhub_url: https://h\n")
        self.pair()
        self.assertIn("disabled", evaluate_gate(self.env).reason)

    def test_broken_conf(self):
        self.conf("enabled: maybe\n")
        self.assertIn("invalid", evaluate_gate(self.env).reason)

    def test_no_hub_url(self):
        self.conf("enabled: true\n")
        self.assertIn("hub_url", evaluate_gate(self.env).reason)

    def test_unpaired_pairs(self):
        self.conf("enabled: true\nhub_url: https://h\n")
        g = evaluate_gate(self.env)
        self.assertIsNone(g.reason)
        self.assertTrue(g.pair)
        self.assertIsNone(g.creds)
        self.assertIsNotNone(g.hub)

    def test_ok(self):
        self.conf("enabled: true\nhub_url: https://h\n")
        self.pair(hub_url="https://h/")
        g = evaluate_gate(self.env)
        self.assertIsNone(g.reason)
        self.assertFalse(g.pair)
        self.assertEqual(g.creds["device_id"], "01jdev")
        self.assertIsNotNone(g.hub)

    def test_hub_url_changed_after_pairing(self):
        self.conf("enabled: true\nhub_url: https://other.example\n")
        self.pair(hub_url="https://h")
        with self.assertLogs("ocremote", "WARNING") as logs:
            g = evaluate_gate(self.env)
        self.assertIn("paired with", logs.output[0])
        self.assertTrue(g.pair)
        self.assertIsNone(g.creds)       # the device secret is never handed to the new hub

    def test_http_hub_needs_allow(self):
        self.conf("enabled: true\nhub_url: http://h\n")
        self.pair()
        self.assertIn("https", evaluate_gate(self.env).reason)
        self.conf("enabled: true\nhub_url: http://h\nallow_insecure_http: true\n")
        self.assertIsNone(evaluate_gate(self.env).reason)

    def test_bad_mqtt_url_override(self):
        self.conf("enabled: true\nhub_url: https://h\nmqtt_url: mqtt://b\n")
        self.pair()
        self.assertIn("mqtt_url", evaluate_gate(self.env).reason)

    def test_bad_device_id(self):
        self.conf("enabled: true\nhub_url: https://h\n")
        self.pair(device_id="a/#")
        with self.assertLogs("ocremote", "WARNING"):
            g = evaluate_gate(self.env)
        self.assertTrue(g.pair)
        self.assertIsNone(g.creds)

    def test_disabled_or_broken_never_pairs(self):
        self.conf("enabled: false\nhub_url: https://h\n")
        self.assertFalse(evaluate_gate(self.env).pair)
        self.conf("enabled: true\nhub_url: http://h\n")
        self.assertFalse(evaluate_gate(self.env).pair)


class TimingTest(unittest.TestCase):
    def test_refresh_delay(self):
        self.assertEqual(refresh_delay(3600), 2880)
        self.assertEqual(refresh_delay(50), 40)
        self.assertEqual(refresh_delay(1), 30)       # floor
        self.assertEqual(refresh_delay(None), 30)

    def test_backoff(self):
        b = Backoff()
        self.assertEqual([b.next() for _ in range(8)], [5, 10, 20, 40, 80, 160, 300, 300])
        b.reset()
        self.assertEqual(b.next(), 5)

    def test_poll_interval(self):
        self.assertEqual(poll_interval({"state": "printing"}), 2)
        self.assertEqual(poll_interval({"state": "paused"}), 2)
        self.assertEqual(poll_interval({"state": "standby"}), 30)
        self.assertEqual(poll_interval({}), 30)
        self.assertEqual(poll_interval(None), 30)

    def test_parse_token(self):
        creds = {"device_id": "01jdev", "device_secret": "s"}
        t = parse_token({"token": "jwt", "expires_in": 3600, "hub_offset_s": 2.5}, creds)
        self.assertEqual((t.username, t.client_id, t.topic_prefix, t.hub_offset), ("01jdev", "dev-01jdev", "ocr/v1", 2.5))
        self.assertFalse(hasattr(t, "status"))
        for bad in ({}, {"token": "j"}, {"token": "j", "expires_in": 0}, {"token": "j", "expires_in": 9,
                                                                         "topic_prefix": "a/#"}):
            with self.assertRaises(HubError):
                parse_token(bad, creds)


class FileWatcherTest(unittest.TestCase):
    def test_changes(self):
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp)
        p = os.path.join(tmp, "remote.conf")
        now = [0.0]
        w = FileWatcher([p, os.path.join(tmp, "missing")], interval=30, clock=lambda: now[0])
        with open(p, "w") as f:
            f.write("x")
        self.assertFalse(w.changed())          # not due yet
        now[0] = 31
        self.assertTrue(w.changed())           # created
        now[0] = 62
        self.assertFalse(w.changed())          # reported once
        with open(p, "w") as f:
            f.write("xy")
        self.assertTrue(w.changed(force=True))
        os.remove(p)
        self.assertTrue(w.changed(force=True))

    def test_set_interval(self):
        now = [0.0]
        w = FileWatcher([], interval=30, clock=lambda: now[0])
        w.set_interval(3)
        self.assertEqual((w.interval, w.next_check), (3, 3))     # a shorter interval brings the check forward
        w.set_interval(30)
        self.assertEqual((w.interval, w.next_check), (30, 3))


class _Info(object):
    rc = 0


class _FakeClient(object):
    def __init__(self):
        self.sent = []

    def publish(self, topic, payload, qos=0, retain=False):
        self.sent.append((topic, payload, qos, retain))
        return _Info()


class PublisherTest(unittest.TestCase):
    def test_offline_drops_status_queues_events(self):
        p = Publisher(max_queued=3)
        p.configure("ocr/v1", "dev1")
        self.assertFalse(p.publish("status", b"s", 0, True))
        for i in range(5):
            p.publish("event", b"e%d" % i, 1, False, queue=True)
        self.assertEqual(p.queued, 3)
        c = _FakeClient()
        p.set_online(c)
        self.assertEqual([s[1] for s in c.sent], [b"e2", b"e3", b"e4"])   # oldest dropped, order kept
        self.assertEqual(c.sent[0][0], "ocr/v1/d/dev1/event")
        self.assertTrue(p.publish("status", b"s2", 0, True))
        self.assertEqual(c.sent[-1], ("ocr/v1/d/dev1/status", b"s2", 0, True))
        p.set_offline()
        self.assertFalse(p.publish("resp", b"r", 1, False, queue=True))
        self.assertEqual(p.queued, 1)


class _FakeMoonraker(object):
    def __init__(self):
        self.klippy = "startup"
        self.down = False
        self.calls = []

    def _c(self, name):
        self.calls.append(name)
        if self.down:
            raise MoonrakerError("connection refused")

    def server_info(self):
        self._c("server_info")
        return {"klippy_state": self.klippy}

    def object_list(self):
        self._c("object_list")
        return ["webhooks", "print_stats", "extruder", "heater_bed"]

    def query(self, objects):
        self._c("query:" + ",".join(sorted(objects)))
        if "configfile" in objects:
            return {"configfile": {"settings": {"gcode_macro evil": {"gcode": "RUN_SHELL_COMMAND CMD=x"}}}}
        return {"print_stats": {"state": "standby"}}

    def queue_status(self):
        self._c("queue_status")
        return {"state": "ready", "jobs": []}

    def disk_free_mb(self):
        self._c("disk_free_mb")
        return 1000


class _Cfg(object):
    door_sensor = ""


class PollerTest(unittest.TestCase):
    def setUp(self):
        self.now = [100.0]
        self.mr = _FakeMoonraker()
        self.statuses, self.events = [], []
        self.poller = Poller(_Cfg(), self.mr, self.statuses.append, lambda t, d: self.events.append((t, d)),
                             clock=lambda: self.now[0])

    def test_shell_macros_fetched_when_klippy_becomes_ready(self):
        with mock.patch.object(agent.safety, "set_dynamic_blocked") as sdb:
            self.poller.poll_once()                       # startup: no configfile query
            sdb.assert_not_called()
            self.mr.klippy = "ready"
            self.poller.poll_once()
            sdb.assert_called_once()
            self.assertIn("EVIL", set(sdb.call_args[0][0]))
            self.now[0] += 30
            self.poller.poll_once()                       # still ready, not due: no refetch
            self.assertEqual(sdb.call_count, 1)
            self.now[0] += 600
            self.poller.poll_once()                       # 10 min later
            self.assertEqual(sdb.call_count, 2)
            self.mr.klippy = "shutdown"
            self.poller.poll_once()
            self.mr.klippy = "ready"
            self.now[0] += 5
            self.poller.poll_once()                       # ready again
            self.assertEqual(sdb.call_count, 3)
        self.assertEqual(sum(1 for c in self.mr.calls if c == "query:configfile"), 3)

    def test_macro_failure_keeps_previous_set(self):
        self.mr.klippy = "ready"
        with mock.patch.object(agent.safety, "set_dynamic_blocked") as sdb, \
                mock.patch.object(self.mr, "query", side_effect=MoonrakerError("boom")), \
                self.assertLogs("ocremote", "WARNING"):
            self.poller.poll_once()
        sdb.assert_not_called()

    def test_ready_poll_publishes_status_and_snapshot(self):
        self.mr.klippy = "ready"
        st = self.poller.poll_once()
        self.assertEqual(st["state"], "standby")
        self.assertIs(self.statuses[-1], st)
        self.assertIn("extruder", self.poller.snapshot.object_list)
        self.assertIsNone(self.poller.snapshot.door_open)

    def test_moonraker_down_does_not_raise(self):
        self.mr.down = True
        with self.assertLogs("ocremote", "WARNING") as logs:
            st = self.poller.poll_once()
            self.poller.poll_once()
        self.assertEqual(st["state"], "offline_klippy")
        self.assertEqual(len(self.statuses), 2)
        self.assertEqual(len(logs.output), 1)       # logged once, not every poll

    def test_object_list_and_disk_cached(self):
        self.mr.klippy = "ready"
        self.poller.poll_once()
        self.now[0] += 2
        self.poller.poll_once()
        self.assertEqual(self.mr.calls.count("object_list"), 1)
        self.assertEqual(self.mr.calls.count("disk_free_mb"), 1)
        self.now[0] += 60
        self.poller.poll_once()
        self.assertEqual(self.mr.calls.count("object_list"), 2)
        self.assertEqual(self.mr.calls.count("disk_free_mb"), 2)


class _FakeHub(object):
    def __init__(self, responses):
        self.responses = list(responses)

    def token(self, device_id, secret):
        r = self.responses.pop(0)
        if isinstance(r, Exception):
            raise r
        return r


class SessionRefreshTest(unittest.TestCase):
    def make(self, responses):
        cfg = config.Config()
        gate = agent.Gate(cfg, {"device_id": "01jdev", "device_secret": "s"}, _FakeHub(responses), None)
        self.now = [1000.0]
        s = agent.Session(gate, mock.Mock(), threading.Event(), threading.Event(), clock=lambda: self.now[0])
        s._start_components = mock.Mock(side_effect=lambda: setattr(s, "dispatcher", object()))
        s._drop_link = mock.Mock()
        return s

    def tok(self):
        return {"token": "j", "expires_in": 3600, "hub_offset_s": 1.0}

    def test_first_token_starts_components_and_schedules_refresh(self):
        s = self.make([self.tok()])
        self.assertIsNone(s._refresh_token())
        s._start_components.assert_called_once_with()
        self.assertEqual(s.next_fetch, 1000 + 2880)
        s._drop_link.assert_not_called()
        self.assertAlmostEqual(s.hub_now(), time.time() + 1.0, delta=1)

    def test_refresh_at_80_percent_reconnects(self):
        s = self.make([self.tok(), self.tok()])
        s._refresh_token()
        s.link_running, s.conn_refresh_at = True, 1000 + 2880
        self.now[0] = 3880
        s._refresh_token()
        s._drop_link.assert_called_once_with()

    def test_unauthorized_and_backoff(self):
        s = self.make([HubError("down"), HubError("down"), Unauthorized("no", 401)])
        with self.assertLogs("ocremote", "WARNING") as logs:
            self.assertIsNone(s._refresh_token())
            self.assertEqual(s.hub_retry_at, 1005)
            self.assertIsNone(s._refresh_token())
            self.assertEqual(s.hub_retry_at, 1010)
            self.assertEqual(s._refresh_token(), agent.UNAUTHORIZED)
        self.assertIn("unpaired or revoked", logs.output[-1])


class IdleTest(unittest.TestCase):
    def test_disabled_idles_without_network(self):
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp)
        env = {"OC_CONFIG_DIR": tmp, "OC_PLUGIN_DATA": tmp}
        stop, wake = threading.Event(), threading.Event()
        with mock.patch.object(agent, "Session") as session, self.assertLogs("ocremote", "INFO") as logs:
            t = threading.Thread(target=agent.run, args=(env, stop, wake))
            t.start()
            time.sleep(0.3)
            stop.set()
            wake.set()
            t.join(5)
        self.assertFalse(t.is_alive())
        session.assert_not_called()
        self.assertEqual(len(logs.output), 1)
        self.assertIn("disabled", logs.output[0])


class LinkSubscribeTest(unittest.TestCase):
    def test_always_subscribes_to_cmd(self):
        pub = Publisher()
        pub.configure("ocr/v1", "01jdev")
        link = agent.MqttLink(parse_mqtt_url("mqtts://b.example.com"), "dev-01jdev", None, pub,
                              lambda: None, lambda: None, lambda p, r: None, lambda: 0)
        client = mock.Mock()
        rc = mock.Mock(is_failure=False)
        link._handle_connect(client, None, None, rc, None)
        client.subscribe.assert_called_once_with("ocr/v1/d/01jdev/cmd", qos=1)


class RunLoopTest(unittest.TestCase):
    """agent.run(): 401 -> delete the stale credentials and pair again while enabled."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp)
        self.env = {"OC_CONFIG_DIR": os.path.join(self.tmp, "c"), "OC_PLUGIN_DATA": os.path.join(self.tmp, "d")}
        os.makedirs(self.env["OC_CONFIG_DIR"])
        self.conf("enabled: true\nhub_url: https://h\n")
        self.cfg = config.load(self.env)
        config.save_credentials(self.cfg, {"device_id": "01jdev", "device_secret": "s", "hub_url": "https://h"})
        self.stop, self.wake = threading.Event(), threading.Event()

    def conf(self, text):
        with open(os.path.join(self.env["OC_CONFIG_DIR"], "remote.conf"), "w") as f:
            f.write("[remote]\n" + text)

    def run_agent(self, session_result):
        calls = []

        def session(gate, *a):
            calls.append(("session", gate.creds["device_id"]))
            return mock.Mock(run=mock.Mock(return_value=session_result))

        def pairing(gate, *a):
            calls.append(("pairing", gate.cfg.hub_url))
            self.stop.set()
            return mock.Mock(run=mock.Mock(return_value=agent.STOP))

        with mock.patch.object(agent, "Session", side_effect=session), \
                mock.patch.object(agent, "Pairing", side_effect=pairing), \
                mock.patch.object(agent, "_wait_for_change", return_value=False) as wait, \
                self.assertLogs("ocremote", "INFO") as logs:
            agent.run(self.env, self.stop, self.wake)
        return calls, wait, "\n".join(logs.output)

    def test_401_deletes_credentials_and_pairs_again(self):
        calls, wait, logs = self.run_agent(agent.UNAUTHORIZED)
        self.assertEqual(calls, [("session", "01jdev"), ("pairing", "https://h")])
        self.assertIsNone(config.load_credentials(self.cfg))
        self.assertIn("unpaired or revoked", logs)
        wait.assert_not_called()

    def test_401_while_disabled_idles(self):
        def session(gate, *a):
            self.conf("enabled: false\nhub_url: https://h\n")   # disabled while the session ran
            return mock.Mock(run=mock.Mock(return_value=agent.UNAUTHORIZED))

        with mock.patch.object(agent, "Session", side_effect=session), mock.patch.object(agent, "Pairing") as p, \
                mock.patch.object(agent, "_wait_for_change", return_value=False) as wait, \
                self.assertLogs("ocremote", "INFO"):
            agent.run(self.env, self.stop, self.wake)
        p.assert_not_called()
        wait.assert_called_once()
        self.assertIsNotNone(config.load_credentials(self.cfg))

    def test_network_errors_never_delete_credentials(self):
        # A Session only returns UNAUTHORIZED on a 401; anything else (CHANGED here) keeps the credentials.
        n = [0]

        def session(gate, *a):
            n[0] += 1
            if n[0] == 2:
                self.stop.set()
            return mock.Mock(run=mock.Mock(return_value=agent.CHANGED))

        with mock.patch.object(agent, "Session", side_effect=session), mock.patch.object(agent, "Pairing") as p, \
                self.assertLogs("ocremote", "INFO"):
            agent.run(self.env, self.stop, self.wake)
        p.assert_not_called()
        self.assertIsNotNone(config.load_credentials(self.cfg))

    def test_watch_interval_3s_idle_and_pairing_30s_in_session(self):
        seen = []

        def session(gate, watcher, *a):
            seen.append(("session", watcher.interval))
            return mock.Mock(run=mock.Mock(return_value=agent.UNAUTHORIZED))

        def pairing(gate, watcher, *a):
            seen.append(("pairing", watcher.interval))
            self.stop.set()
            return mock.Mock(run=mock.Mock(return_value=agent.STOP))

        def wait(watcher, *a):
            seen.append(("idle", watcher.interval))
            self.conf("enabled: true\nhub_url: https://h\n")
            return True

        self.conf("enabled: false\nhub_url: https://h\n")
        with mock.patch.object(agent, "Session", side_effect=session), \
                mock.patch.object(agent, "Pairing", side_effect=pairing), \
                mock.patch.object(agent, "_wait_for_change", side_effect=wait), self.assertLogs("ocremote", "INFO"):
            agent.run(self.env, self.stop, self.wake)
        self.assertEqual(seen, [("idle", 3.0), ("session", 30.0), ("pairing", 3.0)])

    def test_idle_removes_stale_pairing_file(self):
        from ocremote import hubclient
        self.conf("enabled: false\nhub_url: https://h\n")
        hubclient.save_pairing(self.cfg, "ABCD-EFGH", time.time() + 600, None, None)
        with mock.patch.object(agent, "_wait_for_change", return_value=False), self.assertLogs("ocremote", "INFO"):
            agent.run(self.env, self.stop, self.wake)
        self.assertIsNone(hubclient.load_pairing(self.cfg))


@unittest.skipUnless(os.environ.get("OCR_TEST_BROKER"), "set OCR_TEST_BROKER=host:port to run")
class BrokerSmokeTest(unittest.TestCase):
    """Against a plain broker that allows anonymous mqtt:// (e.g. mosquitto in a container)."""

    def test_link_roundtrip(self):
        import paho.mqtt.client as mqtt
        host, port = os.environ["OCR_TEST_BROKER"].rsplit(":", 1)
        url = parse_mqtt_url("mqtt://%s:%s" % (host, port), allow_insecure=True)
        dev = "smoke%d" % int(time.time())
        pub = Publisher()
        pub.configure("ocr/test", dev)
        up, cmds = threading.Event(), []
        got_cmd = threading.Event()

        def on_cmd(payload, retained):
            cmds.append(payload)
            got_cmd.set()

        link = agent.MqttLink(url, "dev-" + dev, None, pub, up.set, lambda: None, on_cmd, lambda: time.time() * 1000)
        link.connect(dev, "unused")
        self.assertTrue(up.wait(10))
        pub.publish("status", protocol.encode({"type": "status"}), 0, True)

        seen = {}
        seen_ev = threading.Event()
        watcher = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id="watch-" + dev, protocol=mqtt.MQTTv5)

        def on_msg(c, u, m):
            seen.setdefault(m.topic.rsplit("/", 1)[1], []).append(json.loads(m.payload))
            if "conn" in seen and "status" in seen:
                seen_ev.set()

        watcher.on_message = on_msg
        watcher.connect(host, int(port))
        watcher.subscribe("ocr/test/d/%s/+" % dev, qos=1)
        watcher.loop_start()
        try:
            self.assertTrue(seen_ev.wait(10))
            self.assertTrue(seen["conn"][0]["data"]["online"])
            watcher.publish("ocr/test/d/%s/cmd" % dev, b'{"v":1}', qos=1)
            self.assertTrue(got_cmd.wait(10))
            link.disconnect(announce_offline=True)
            deadline = time.time() + 10
            while time.time() < deadline and seen["conn"][-1]["data"]["online"]:
                time.sleep(0.1)
            self.assertFalse(seen["conn"][-1]["data"]["online"])
        finally:
            watcher.publish("ocr/test/d/%s/conn" % dev, b"", retain=True)
            watcher.publish("ocr/test/d/%s/status" % dev, b"", retain=True).wait_for_publish(5)
            watcher.loop_stop()
            watcher.disconnect()


if __name__ == "__main__":
    logging.basicConfig()
    unittest.main()
