import json
import unittest
from unittest import mock

from ocremote import commands
from ocremote.commands import Dispatcher
from ocremote.moonraker import MoonrakerError
from ocremote.protocol import CommandError, E_BAD_REQUEST
from ocremote.safety import UnsafeGcode
from ocremote.status import Snapshot


class Cfg(object):
    allow_gcode = False
    allow_remote_print = True
    remote_heat_timeout_min = 30


class FakeMoon(object):
    def __init__(self):
        self.calls = []
        self.files = set(["a.gcode", "b.gcode"])
        self.fail = None
        self.boom = None

    def _rec(self, name, *args):
        self.calls.append((name,) + args)
        if self.fail:
            raise MoonrakerError(self.fail)
        if self.boom:
            raise self.boom

    def pause(self): self._rec("pause")
    def resume(self): self._rec("resume")
    def cancel(self): self._rec("cancel")
    def start_print(self, f): self._rec("start_print", f)
    def emergency_stop(self): self._rec("estop")
    def gcode(self, s): self._rec("gcode", s)
    def queue_add(self, f): self._rec("queue_add", f)
    def queue_remove(self, j): self._rec("queue_remove", j)
    def queue_start(self): self._rec("queue_start")
    def queue_pause(self): self._rec("queue_pause")

    def queue_status(self):
        self._rec("queue_status")
        return {"state": "ready", "jobs": []}

    def list_files(self, path):
        self._rec("list_files", path)
        return [{"path": "a.gcode", "size": 1, "modified": 2}]

    def file_exists(self, rel):
        return rel in self.files


class FakeDownloader(object):
    def start(self, req_id, data):
        return {"accepted": True}


def fake_validate(heater, target, object_list, cfg):
    if heater not in object_list:
        raise CommandError(E_BAD_REQUEST, "unknown heater")
    if target > 300:
        raise CommandError(E_BAD_REQUEST, "too hot")
    return heater, float(target)


class Base(unittest.TestCase):
    def setUp(self):
        self.cfg = Cfg()
        self.moon = FakeMoon()
        self.snap = Snapshot(status={"state": "standby"}, object_list=["extruder", "heater_bed"], door_open=False)
        self.now = 1000000.0
        self.mono = [0.0]
        self.out = []
        self.refreshed = []
        self.d = Dispatcher(self.cfg, self.moon, FakeDownloader(), lambda: self.snap, self.out.append,
                            lambda: self.now, lambda: self.refreshed.append(1), clock=lambda: self.mono[0])
        p = mock.patch.object(commands.safety, "validate_temp", fake_validate)
        p.start()
        self.addCleanup(p.stop)
        self.n = 0

    def msg(self, type_, data=None, id_=None, ts=None, v=1):
        self.n += 1
        return {"v": v, "id": id_ or "id%d" % self.n, "ts": int(self.now * 1000) if ts is None else ts,
                "type": type_, "data": {} if data is None else data}

    def send(self, type_, data=None, advance=True, **kw):
        m = self.msg(type_, data, **kw)
        self.d.handle(json.dumps(m).encode())
        if advance:
            self.mono[0] += 1.0   # stay under the rate limit
        return m, self.out[-1]["data"]

    def ok(self, type_, data=None):
        n = len(self.out)
        m, r = self.send(type_, data)
        self.assertEqual(len(self.out), n + 1)
        self.assertEqual(r["req_id"], m["id"])
        self.assertTrue(r["ok"], r)
        return r["result"]

    def err(self, type_, data=None, code=None, **kw):
        n = len(self.out)
        m, r = self.send(type_, data, **kw)
        self.assertEqual(len(self.out), n + 1)
        self.assertFalse(r["ok"], r)
        if code:
            self.assertEqual(r["error"]["code"], code, r)
        return r["error"]


class TestBasics(Base):
    def test_ping(self):
        self.assertEqual(self.ok("ping"), {"pong": True})

    def test_status_refresh(self):
        self.ok("status.refresh")
        self.assertEqual(self.refreshed, [1])

    def test_pause_resume_cancel_estop(self):
        for t, c in (("print.pause", "pause"), ("print.resume", "resume"), ("print.cancel", "cancel"),
                     ("estop", "estop"), ("queue.pause", "queue_pause")):
            self.ok(t)
            self.assertEqual(self.moon.calls[-1], (c,))

    def test_files_list(self):
        self.assertEqual(self.ok("files.list", {"path": "remote"})["files"][0]["path"], "a.gcode")
        self.assertEqual(self.moon.calls[-1], ("list_files", "remote"))
        self.ok("files.list", {"path": ""})
        self.err("files.list", {"path": "../x"}, "bad_request")
        self.err("files.list", {"path": 3}, "bad_request")

    def test_queue_list_remove_add(self):
        self.assertEqual(self.ok("queue.list")["state"], "ready")
        self.ok("queue.remove", {"job_ids": ["1", "2"]})
        self.ok("queue.add", {"filenames": ["a.gcode", "b.gcode"]})
        self.assertEqual(self.moon.calls[-1], ("queue_add", ["a.gcode", "b.gcode"]))
        self.err("queue.add", {"filenames": ["a.gcode", "nope.gcode"]}, "not_found")

    def test_job_download(self):
        self.assertEqual(self.ok("job.download", {"url": "x"}), {"accepted": True})

    def test_retained_ignored(self):
        self.d.handle(json.dumps(self.msg("ping")).encode(), retained=True)
        self.assertEqual(self.out, [])

    def test_unparseable_dropped_silently(self):
        self.d.handle(b"not json")
        self.d.handle(b'{"id": 5}')
        self.assertEqual(self.out, [])

    def test_bad_envelope_with_id_gets_bad_request(self):
        self.d.handle(json.dumps({"id": "abc", "type": "ping"}).encode())  # no ts
        self.assertEqual(self.out[-1]["data"]["error"]["code"], "bad_request")
        self.assertEqual(self.out[-1]["data"]["req_id"], "abc")

    def test_unknown_type_and_version(self):
        self.err("nope", code="unsupported")
        self.err("ping", v=2, code="unsupported")

    def test_stale(self):
        self.err("ping", ts=int(self.now * 1000) - 301000, code="stale")
        self.err("ping", ts=int(self.now * 1000) + 301000, code="stale")
        self.ok("ping")

    def test_estop_exempt_from_stale(self):
        self.send("estop", ts=1)
        self.assertTrue(self.out[-1]["data"]["ok"])
        self.assertIn(("estop",), self.moon.calls)

    def test_duplicate_returns_same_resp(self):
        m, r = self.send("ping", id_="same")
        n = len(self.out)
        self.d.handle(json.dumps(m).encode())
        self.assertEqual(len(self.out), n + 1)
        self.assertEqual(self.out[-1], self.out[-2])

    def test_duplicate_does_not_rerun(self):
        m, _ = self.send("print.pause")
        self.mono[0] += 1
        self.d.handle(json.dumps(m).encode())
        self.assertEqual(self.moon.calls.count(("pause",)), 1)

    def test_dedupe_bounded(self):
        for i in range(commands.DEDUPE_SIZE + 5):
            self.send("ping", id_="p%d" % i)
        self.assertEqual(len(self.d._seen), commands.DEDUPE_SIZE)

    def test_rate_limit(self):
        for i in range(5):
            self.send("ping", advance=False)
        self.assertEqual(len(self.out), 5)
        self.send("ping", advance=False)   # 6th -> rate_limited
        self.assertEqual(self.out[-1]["data"]["error"]["code"], "rate_limited")
        self.assertEqual(len(self.out), 6)
        self.send("ping", advance=False)   # at most one reply per second
        self.assertEqual(len(self.out), 6)
        self.mono[0] += 1.1
        self.ok("ping")


class TestBadData(Base):
    def test_bad_types(self):
        self.err("print.start", {"filename": 5}, "bad_request")
        self.err("print.start", {}, "bad_request")
        self.err("print.start", {"filename": "../x.gcode"}, "bad_request")
        self.err("print.start", {"filename": "/etc/x.gcode"}, "bad_request")
        self.err("print.start", {"filename": "a/../b.gcode"}, "bad_request")
        self.err("print.start", {"filename": "a" * 256}, "bad_request")
        self.err("queue.add", {"filenames": "a.gcode"}, "bad_request")
        self.err("queue.add", {"filenames": []}, "bad_request")
        self.err("queue.add", {"filenames": ["a.gcode"] * 51}, "bad_request")
        self.err("queue.add", {"filenames": [1]}, "bad_request")
        self.err("queue.remove", {"job_ids": [1]}, "bad_request")
        self.err("queue.remove", {}, "bad_request")
        self.err("temp.set", {"heater": "extruder", "target": "hot"}, "bad_request")
        self.err("temp.set", {"heater": "extruder", "target": True}, "bad_request")
        self.err("temp.set", {"heater": 3, "target": 1}, "bad_request")
        self.err("gcode", {"script": 5}, "bad_request")
        self.err("gcode", {"script": "G28" * 400}, "bad_request")
        self.assertEqual(self.moon.calls, [])

    def test_data_not_dict(self):
        self.d.handle(json.dumps({"v": 1, "id": "x", "ts": int(self.now * 1000), "type": "ping", "data": []}).encode())
        self.assertEqual(self.out[-1]["data"]["error"]["code"], "bad_request")


class TestPrintStart(Base):
    def test_happy(self):
        self.ok("print.start", {"filename": "a.gcode"})
        self.assertEqual(self.moon.calls[-1], ("start_print", "a.gcode"))

    def test_disabled(self):
        self.cfg.allow_remote_print = False
        self.err("print.start", {"filename": "a.gcode"}, "disabled")

    def test_door(self):
        self.snap.door_open = True
        self.err("print.start", {"filename": "a.gcode"}, "busy")
        self.snap.door_open = None
        self.ok("print.start", {"filename": "a.gcode"})

    def test_busy_states(self):
        for st in ("printing", "paused", "error", "offline_klippy"):
            self.snap.status = {"state": st}
            self.err("print.start", {"filename": "a.gcode"}, "busy")
        for st in ("complete", "cancelled"):
            self.snap.status = {"state": st}
            self.ok("print.start", {"filename": "a.gcode"})

    def test_not_found(self):
        self.err("print.start", {"filename": "zzz.gcode"}, "not_found")


class TestQueueStart(Base):
    def test_happy_and_door(self):
        self.ok("queue.start")
        self.assertEqual(self.moon.calls[-1], ("queue_start",))
        self.snap.door_open = True
        self.err("queue.start", code="busy")


class TestTemp(Base):
    def test_set_and_gate(self):
        self.ok("temp.set", {"heater": "extruder", "target": 210})
        self.assertEqual(self.moon.calls[-1], ("gcode", "SET_HEATER_TEMPERATURE HEATER=extruder TARGET=210.0"))

    def test_door_blocks_positive_not_zero(self):
        self.snap.door_open = True
        self.err("temp.set", {"heater": "extruder", "target": 210}, "busy")
        self.assertEqual(self.moon.calls, [])
        self.ok("temp.set", {"heater": "extruder", "target": 0})
        self.assertEqual(self.moon.calls[-1], ("gcode", "SET_HEATER_TEMPERATURE HEATER=extruder TARGET=0.0"))

    def test_limits_via_validate(self):
        self.err("temp.set", {"heater": "extruder", "target": 999}, "bad_request")
        self.err("temp.set", {"heater": "nozzle", "target": 10}, "bad_request")
        self.assertEqual(self.moon.calls, [])

    def test_timer_expires(self):
        self.ok("temp.set", {"heater": "extruder", "target": 200})
        self.ok("temp.set", {"heater": "heater_bed", "target": 60})
        base = self.mono[0]
        self.d.tick()
        self.assertEqual(len(self.moon.calls), 2)
        self.mono[0] = base + 30 * 60 + 10
        self.d.tick()
        sent = [c[1] for c in self.moon.calls[2:]]
        self.assertEqual(sorted(sent), ["SET_HEATER_TEMPERATURE HEATER=extruder TARGET=0.0",
                                        "SET_HEATER_TEMPERATURE HEATER=heater_bed TARGET=0.0"])
        self.d.tick()
        self.assertEqual(len(self.moon.calls), 4)   # timers dropped

    def test_timer_skipped_when_printing(self):
        self.ok("temp.set", {"heater": "extruder", "target": 200})
        self.snap.status = {"state": "printing"}
        self.mono[0] += 31 * 60
        self.d.tick()
        self.assertEqual(len(self.moon.calls), 1)
        self.snap.status = {"state": "standby"}
        self.mono[0] += 31 * 60
        self.d.tick()
        self.assertEqual(len(self.moon.calls), 1)   # timer was dropped, not deferred

    def test_zero_clears_timer(self):
        self.ok("temp.set", {"heater": "extruder", "target": 200})
        self.ok("temp.set", {"heater": "extruder", "target": 0})
        self.mono[0] += 31 * 60
        self.d.tick()
        self.assertEqual(len(self.moon.calls), 2)

    def test_no_timer_while_printing(self):
        self.snap.status = {"state": "printing"}
        self.ok("temp.set", {"heater": "extruder", "target": 200})
        self.snap.status = {"state": "standby"}
        self.mono[0] += 31 * 60
        self.d.tick()
        self.assertEqual(len(self.moon.calls), 1)

    def test_close_clears_timers(self):
        self.ok("temp.set", {"heater": "extruder", "target": 200})
        self.d.close()
        self.mono[0] += 31 * 60
        self.d.tick()
        self.assertEqual(len(self.moon.calls), 1)


class TestGcode(Base):
    def test_disabled(self):
        self.err("gcode", {"script": "G28"}, "disabled")
        self.assertEqual(self.moon.calls, [])

    def test_enabled(self):
        self.cfg.allow_gcode = True
        with mock.patch.object(commands.safety, "scan_text", lambda s, c: None):
            self.ok("gcode", {"script": "G28"})
        self.assertEqual(self.moon.calls[-1], ("gcode", "G28"))

    def test_unsafe(self):
        self.cfg.allow_gcode = True

        def scan(s, c):
            raise UnsafeGcode(1, "RESTART", "blocked")
        with mock.patch.object(commands.safety, "scan_text", scan):
            e = self.err("gcode", {"script": "RESTART"}, "bad_request")
        self.assertTrue(e["message"].startswith("unsafe gcode: "))
        self.assertEqual(self.moon.calls, [])


class TestErrors(Base):
    def test_moonraker_error(self):
        self.moon.fail = "klippy not ready"
        e = self.err("print.pause", code="moonraker")
        self.assertIn("klippy not ready", e["message"])

    def test_unexpected_is_internal(self):
        self.moon.boom = RuntimeError("secret detail")
        e = self.err("print.pause", code="internal")
        self.assertNotIn("secret", e["message"])

    def test_publish_failure_never_raises(self):
        def bad(_):
            raise IOError("down")
        self.d.publish_resp = bad
        self.d.handle(json.dumps(self.msg("ping")).encode())


if __name__ == "__main__":
    unittest.main()
