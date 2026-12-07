import unittest

from ocremote import status as st


def raw_base(**ps):
    p = {"state": "standby", "filename": "", "print_duration": 0.0, "total_duration": 0.0,
         "message": "", "info": {"current_layer": None, "total_layer": None}}
    p.update(ps)
    return {
        "webhooks": {"state": "ready", "state_message": "Printer is ready"},
        "print_stats": p,
        "virtual_sdcard": {"progress": 0.0},
        "display_status": {"progress": 0.0},
        "extruder": {"temperature": 25.04, "target": 0.0},
        "heater_bed": {"temperature": 24.96, "target": 0.0},
        "temperature_sensor chamber": {"temperature": 30.25},
        "fan": {"speed": 0.5},
    }


Q = {"state": "ready", "jobs": [{"job_id": "1", "filename": "a.gcode"}]}


def build(raw, klippy="ready"):
    return st.build_status(raw, Q, 1234, "1.0.0", 100, klippy)


class BuildStatusTest(unittest.TestCase):
    def test_standby(self):
        s = build(raw_base())
        self.assertEqual(s["state"], "standby")
        self.assertEqual(s["klippy"], "ready")
        self.assertIsNone(s["job"])
        self.assertEqual(s["temps"]["extruder"], {"actual": 25.0, "target": 0.0})
        self.assertEqual(s["temps"]["temperature_sensor chamber"], {"actual": 30.2})
        self.assertEqual(s["fans"], {"fan": 0.5})
        self.assertEqual(s["queue"], Q)
        self.assertEqual(s["storage"], {"free_mb": 1234})
        self.assertEqual(s["agent"], {"version": "1.0.0", "uptime_s": 100})

    def test_printing_with_layers(self):
        raw = raw_base(state="printing", filename="remote/b.gcode", print_duration=100.0,
                       total_duration=110.0, info={"current_layer": 12, "total_layer": 240})
        raw["display_status"]["progress"] = 0.25
        raw["virtual_sdcard"]["progress"] = 0.9
        j = build(raw)["job"]
        self.assertEqual(j["filename"], "remote/b.gcode")
        self.assertEqual(j["progress"], 0.25)
        self.assertEqual(j["eta_s"], 300)
        self.assertEqual(j["layer"], {"current": 12, "total": 240})
        self.assertEqual(j["print_duration_s"], 100.0)

    def test_progress_falls_back_to_sdcard_and_eta_null(self):
        raw = raw_base(state="printing", filename="a.gcode", print_duration=5.0)
        raw["display_status"] = {"progress": None}
        raw["virtual_sdcard"]["progress"] = 0.005
        j = build(raw)["job"]
        self.assertEqual(j["progress"], 0.005)
        self.assertIsNone(j["eta_s"])
        self.assertIsNone(j["layer"])
        raw["virtual_sdcard"]["progress"] = 0.5
        self.assertEqual(build(raw)["job"]["progress"], 0.5)

    def test_layer_requires_ints(self):
        raw = raw_base(state="printing", filename="a", info={"current_layer": 3, "total_layer": None})
        self.assertIsNone(build(raw)["job"]["layer"])

    def test_paused(self):
        s = build(raw_base(state="paused", filename="a.gcode"))
        self.assertEqual(s["state"], "paused")
        self.assertEqual(s["job"]["filename"], "a.gcode")

    def test_complete_keeps_job(self):
        raw = raw_base(state="complete", filename="a.gcode", print_duration=50.0)
        raw["display_status"]["progress"] = 1.0
        s = build(raw)
        self.assertEqual(s["state"], "complete")
        self.assertEqual(s["job"]["progress"], 1.0)
        self.assertEqual(s["job"]["eta_s"], 0)

    def test_klippy_shutdown(self):
        raw = raw_base()
        raw["webhooks"] = {"state": "shutdown", "state_message": "MCU shutdown"}
        s = build(raw, "shutdown")
        self.assertEqual(s["state"], "offline_klippy")
        self.assertEqual(s["klippy"], "shutdown")
        self.assertEqual(s["message"], "MCU shutdown")
        self.assertIsNone(s["job"])

    def test_moonraker_down(self):
        s = build({}, None)
        self.assertEqual(s["state"], "offline_klippy")
        self.assertEqual(s["klippy"], "disconnected")
        self.assertIsNone(s["job"])
        self.assertEqual(s["temps"], {})
        self.assertEqual(s["fans"], {})

    def test_message_truncated(self):
        s = build(raw_base(message="x" * 500))
        self.assertEqual(len(s["message"]), 200)


class QuerySpecTest(unittest.TestCase):
    OBJS = ["webhooks", "print_stats", "extruder", "extruder1", "extruder_stepper x", "heater_bed",
            "heater_generic chamber", "temperature_sensor mcu", "fan", "gcode_button door", "toolhead"]

    def test_spec(self):
        spec = st.query_spec(self.OBJS)
        self.assertEqual(spec["extruder"], ["temperature", "target"])
        self.assertIn("extruder1", spec)
        self.assertNotIn("extruder_stepper x", spec)
        self.assertNotIn("toolhead", spec)
        self.assertEqual(spec["temperature_sensor mcu"], ["temperature"])
        self.assertEqual(spec["fan"], ["speed"])
        self.assertEqual(spec["heater_generic chamber"], ["temperature", "target"])
        self.assertNotIn("gcode_button door", spec)
        self.assertIn("progress", spec["display_status"])

    def test_door(self):
        self.assertIsNone(st.query_spec(self.OBJS, "gcode_button door")["gcode_button door"])
        self.assertNotIn("gcode_button nope", st.query_spec(self.OBJS, "gcode_button nope"))


class DoorTest(unittest.TestCase):
    def test_none_cases(self):
        self.assertIsNone(st.door_is_open({}, ""))
        self.assertIsNone(st.door_is_open({}, "gcode_button door"))
        self.assertIsNone(st.door_is_open({"output_pin door": {"value": 1}}, "output_pin door"))

    def test_filament_sensors(self):
        for kind in ("filament_switch_sensor", "filament_motion_sensor"):
            n = kind + " door"
            self.assertTrue(st.door_is_open({n: {"filament_detected": False}}, n))
            self.assertFalse(st.door_is_open({n: {"filament_detected": True}}, n))

    def test_gcode_button(self):
        self.assertTrue(st.door_is_open({"gcode_button d": {"state": "RELEASED"}}, "gcode_button d"))
        self.assertFalse(st.door_is_open({"gcode_button d": {"state": "PRESSED"}}, "gcode_button d"))


def S(state, filename="", klippy="ready", message="", pd=0.0):
    job = {"filename": filename, "print_duration_s": pd} if filename else None
    return {"state": state, "klippy": klippy, "message": message, "job": job}


class EventTrackerTest(unittest.TestCase):
    def test_first_feed_silent(self):
        t = st.EventTracker()
        self.assertEqual(t.feed(S("printing", "a")), [])

    def test_full_print(self):
        t = st.EventTracker()
        t.feed(S("standby"))
        self.assertEqual(t.feed(S("printing", "a")), [("print.started", {"filename": "a"})])
        self.assertEqual(t.feed(S("printing", "a")), [])
        self.assertEqual(t.feed(S("paused", "a")), [])
        self.assertEqual(t.feed(S("printing", "a")), [])
        ev = t.feed(S("complete", "a", pd=60.0))
        self.assertEqual(ev, [("print.finished", {"filename": "a", "result": "complete",
                                                  "print_duration_s": 60.0, "message": ""})])
        self.assertEqual(t.feed(S("standby")), [])

    def test_cancelled_and_error(self):
        t = st.EventTracker()
        t.feed(S("printing", "a"))
        ev = t.feed(S("cancelled", "a"))
        self.assertEqual(ev[0][1]["result"], "cancelled")
        t.feed(S("printing", "b"))
        ev = t.feed(S("error", "b", message="boom"))
        self.assertEqual(ev[0][1]["result"], "error")
        self.assertEqual(ev[0][1]["message"], "boom")

    def test_standby_with_different_filename(self):
        t = st.EventTracker()
        t.feed(S("printing", "a", pd=5.0))
        ev = t.feed(S("standby"))
        self.assertEqual(len(ev), 1)
        self.assertEqual(ev[0][0], "print.finished")
        self.assertEqual(ev[0][1]["filename"], "a")

    def test_started_from_complete(self):
        t = st.EventTracker()
        t.feed(S("complete", "a"))
        self.assertEqual(t.feed(S("printing", "b")), [("print.started", {"filename": "b"})])

    def test_klippy_transitions(self):
        t = st.EventTracker()
        t.feed(S("standby"))
        self.assertEqual(t.feed(S("offline_klippy", klippy="shutdown")),
                         [("klippy.state", {"klippy": "shutdown"})])
        self.assertEqual(t.feed(S("offline_klippy", klippy="shutdown")), [])
        self.assertEqual(t.feed(S("standby")), [("klippy.state", {"klippy": "ready"})])

    def test_outage_during_print_is_not_a_new_start(self):
        t = st.EventTracker()
        t.feed(S("printing", "a"))
        self.assertEqual([e[0] for e in t.feed(S("offline_klippy", klippy="disconnected"))], ["klippy.state"])
        ev = t.feed(S("printing", "a"))
        self.assertEqual([e[0] for e in ev], ["klippy.state"])


if __name__ == "__main__":
    unittest.main()
