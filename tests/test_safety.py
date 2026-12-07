import math
import os
import tempfile
import unittest
import zipfile

from ocremote import safety
from ocremote.protocol import CommandError
from ocremote.safety import UnsafeGcode


class Cfg(object):
    max_extruder_temp = 300.0
    max_bed_temp = 120.0
    max_chamber_temp = 70.0
    blocked_gcode = ("M112",)


CFG = Cfg()


def bad(text, cfg=CFG):
    try:
        safety.scan_text(text, cfg)
    except UnsafeGcode as e:
        return e
    raise AssertionError("not rejected: %r" % text)


class SanitizeTests(unittest.TestCase):
    def test_table(self):
        ok = {"a.gcode": "a.gcode", "A B-c_1.GCODE": "A B-c_1.GCODE", "x.3MF": "x.3MF", "x.g": "x.g",
              "x.gco": "x.gco", "../x.gcode": "x.gcode", "a/b.gcode": "b.gcode",
              "C:\\dir\\y.gcode": "y.gcode", "x.gcode  ": "x.gcode"}
        for k, v in ok.items():
            self.assertEqual(safety.sanitize_filename(k), v, k)
        for k in ["x.gcode.sh", ".hidden.gcode", " x.gcode", "", "a/", "..", "x.txt", "x", "a" * 116 + ".g" + "cod",
                  "a" * 115 + ".gcode", u"caf\u00e9.gcode", "x\n.gcode", "x.gcode\n", "a;b.gcode", "a$b.gcode",
                  u"\uff41.gcode", None, 5]:
            with self.assertRaises(ValueError, msg=repr(k)):
                safety.sanitize_filename(k)

    def test_length_boundary(self):
        self.assertEqual(len(safety.sanitize_filename("a" * 114 + ".gcode")), 120)
        with self.assertRaises(ValueError):
            safety.sanitize_filename("a" * 115 + ".gcode")
        self.assertEqual(len("a" * 121), 121)
        with self.assertRaises(ValueError):
            safety.sanitize_filename("a" * 121)


class HeaterTests(unittest.TestCase):
    def test_kind(self):
        self.assertEqual(safety.heater_kind("extruder"), "extruder")
        self.assertEqual(safety.heater_kind("extruder1"), "extruder")
        self.assertEqual(safety.heater_kind("heater_bed"), "bed")
        self.assertEqual(safety.heater_kind("heater_generic chamber"), "chamber")
        for n in ["extruder_x", "heater_generic", "heater_generic ", "temperature_sensor x", "fan", "", None]:
            self.assertIsNone(safety.heater_kind(n), n)

    def test_max(self):
        self.assertEqual(safety.heater_max("extruder", CFG), 300.0)
        self.assertEqual(safety.heater_max("heater_bed", CFG), 120.0)
        self.assertEqual(safety.heater_max("heater_generic c", CFG), 70.0)
        self.assertIsNone(safety.heater_max("fan", CFG))

    def test_validate(self):
        objs = ["extruder", "heater_bed", "heater_generic chamber", "temperature_sensor x"]
        self.assertEqual(safety.validate_temp("extruder", 210, objs, CFG), ("extruder", 210.0))
        self.assertIsInstance(safety.validate_temp("extruder", 210, objs, CFG)[1], float)
        self.assertEqual(safety.validate_temp("heater_bed", 120, objs, CFG), ("heater_bed", 120.0))
        self.assertEqual(safety.validate_temp("heater_bed", 0, objs, CFG)[1], 0.0)
        self.assertEqual(safety.validate_temp("heater_generic chamber", 70.0, objs, CFG)[1], 70.0)
        cases = [("extruder", True), ("extruder", False), ("extruder", float("nan")), ("extruder", float("inf")),
                 ("extruder", -1), ("extruder", 300.1), ("extruder", "200"), ("extruder", None),
                 ("extruder", 10 ** 400), ("extruder1", 10), ("heater_bed", 121),
                 ("heater_generic chamber", 71), ("temperature_sensor x", 10), ("Extruder", 10),
                 ("extruder\n", 10), (None, 10), (5, 10), ("", 10)]
        for h, t in cases:
            with self.assertRaises(CommandError, msg=repr((h, t))):
                safety.validate_temp(h, t, objs + ["extruder1\n", "Extruder"], CFG)
        with self.assertRaises(CommandError):
            safety.validate_temp("heater_generic chamber", 10, ["heater_bed"], CFG)
        self.assertTrue(math.isnan(float("nan")))


class ScanTests(unittest.TestCase):
    def test_allowed(self):
        for t in ["G28", "G1 X10 Y10 E1.5 F3000", "M104 S200", "M104 S200 ; S999", "; M104 S999", "M104 S300",
                  "M109 S210 T0", "m104 s200", "M104S200", "M140 S120", "M190 S60 R50", "M141 S70", "M191 S70",
                  "M104 S0", "SET_HEATER_TEMPERATURE HEATER=extruder TARGET=300",
                  "set_heater_temperature heater=heater_bed target=120", "", "   ", "\n\n",
                  'SET_HEATER_TEMPERATURE HEATER="heater_generic chamber" TARGET=70',
                  "SET_HEATER_TEMPERATURE HEATER=extruder", "M117 restart soon", "G1 X1 ; RESTART",
                  "M104 S200\r\nG1 X1\r\n", "N12 M104 S200"]:
            safety.scan_text(t, CFG)

    def test_blocked(self):
        for t in ["RUN_SHELL_COMMAND CMD=x", "run_shell_command cmd=x", "SAVE_CONFIG", "FIRMWARE_RESTART",
                  "RESTART", "SET_KINEMATIC_POSITION X=0", "SAVE_VARIABLE VARIABLE=a VALUE=1",
                  "SET_GCODE_VARIABLE MACRO=a VARIABLE=b VALUE=1", "M112", "m112", "  restart  ", "N5 RESTART",
                  "G1 X1\nRESTART"]:
            bad(t)
        self.assertEqual(bad("G1\nG1\nRESTART").line_no, 3)
        self.assertEqual(bad("RESTART").command, "RESTART")
        # RESTART as a word, not a prefix
        safety.scan_text("RESTART_FOO", CFG)

    def test_temps(self):
        for t in ["M104 S301", "M104S301", "m109 s500", "M109 S200 R301", "M140 S121", "M190 S121", "M190 S60 R130",
                  "M141 S71", "M191 S71", "M104 S999 T1", "M104 T1 S999", "M104 S1e3", "M104 S=999", "M104 S 999",
                  "M104 S nan", "M104 S inf", "M0104 S999", "M104 S100 S999",
                  "SET_HEATER_TEMPERATURE HEATER=extruder TARGET=301",
                  "SET_HEATER_TEMPERATURE HEATER=heater_bed TARGET=121",
                  'SET_HEATER_TEMPERATURE HEATER="heater_generic chamber" TARGET=71',
                  "SET_HEATER_TEMPERATURE HEATER=heater_generic chamber TARGET=71",
                  "SET_HEATER_TEMPERATURE HEATER=fan TARGET=1", "SET_HEATER_TEMPERATURE TARGET=1",
                  "SET_HEATER_TEMPERATURE HEATER=extruder TARGET=nan", "SET_HEATER_TEMPERATURE HEATER=extruder TARGET=x",
                  "set_heater_temperature heater=EXTRUDER target=999", "SET_HEATER_TEMPERATURE HEATER=extruder TARGET='999'",
                  "SET_HEATER_TEMPERATURE HEATER=extruder HEATER=heater_bed TARGET=200",
                  "SET_HEATER_TEMPERATURE HEATER=temperature_sensor_x TARGET=1",
                  "M104 S200\rM104 S999"]:
            bad(t)

    def test_cfg_limits(self):
        c = Cfg()
        c.max_extruder_temp = 250.0
        bad("M104 S251", c)
        safety.scan_text("M104 S250", c)

    def test_line_length(self):
        safety.scan_text("G1 " + "X" * (safety.MAX_LINE - 3), CFG)
        e = bad("G1 " + "X" * safety.MAX_LINE)
        self.assertEqual(e.line_no, 1)

    def test_crlf_and_bytes(self):
        safety.scan_lines([b"G28\r\n", b"M104 S200\r\n"], CFG)
        e = None
        try:
            safety.scan_lines([b"G28\r\n", b"M104 S999\r\n"], CFG, start_line=10)
        except UnsafeGcode as ex:
            e = ex
        self.assertEqual((e.line_no, e.command), (11, "M104"))
        safety.scan_lines([b"G1 X1 ;\xff\xfe\n", b"M117 \xff\n"], CFG)
        with self.assertRaises(UnsafeGcode):
            safety.scan_lines([b"RESTART\r\n"], CFG)


class FileTests(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.addCleanup(lambda: __import__("shutil").rmtree(self.d, True))

    def p(self, name):
        return os.path.join(self.d, name)

    def write(self, name, data):
        with open(self.p(name), "wb") as f:
            f.write(data)
        return self.p(name)

    def test_scan_file(self):
        safety.scan_file(self.write("ok.gcode", b"G28\r\nM104 S200\r\nG1 X1\r\n"), CFG)
        with self.assertRaises(UnsafeGcode) as cm:
            safety.scan_file(self.write("b.gcode", b"G28\nG1 X1\nM104 S999\n"), CFG)
        self.assertEqual(cm.exception.line_no, 3)

    def test_scan_file_no_newlines_long(self):
        path = self.write("long.gcode", b"G1 " + b"X" * (3 * safety.MAX_LINE))
        with self.assertRaises(UnsafeGcode) as cm:
            safety.scan_file(path, CFG)
        self.assertEqual(cm.exception.line_no, 1)

    def make3mf(self, name, members):
        path = self.p(name)
        with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as z:
            for n, data in members:
                z.writestr(n, data)
        return path

    def test_3mf_safe(self):
        p = self.make3mf("s.3mf", [("3D/3dmodel.model", b"<m/>"), ("Metadata/plate_1.gcode", b"G28\nM104 S200\n"),
                                    ("metadata/Plate_2.GCODE", b"G1 X1\n")])
        safety.scan_3mf(p, CFG)
        self.assertEqual(safety.threemf_gcode_size(p), len(b"G28\nM104 S200\n") + len(b"G1 X1\n"))

    def test_3mf_unsafe(self):
        p = self.make3mf("u.3mf", [("Metadata/plate_1.gcode", b"G28\n"),
                                    ("Metadata/plate_2.gcode", b"G28\nG1 X1\r\nM140 S500\r\n")])
        with self.assertRaises(UnsafeGcode) as cm:
            safety.scan_3mf(p, CFG)
        self.assertEqual(cm.exception.line_no, 3)
        self.assertEqual(cm.exception.command, "M140")
        self.assertIn("plate_2.gcode", str(cm.exception))

    def test_3mf_none(self):
        p = self.make3mf("n.3mf", [("3D/3dmodel.model", b"<m/>"), ("Metadata/thumb.png", b"x"),
                                    ("Other/x.gcode", b"RESTART\n")])
        with self.assertRaises(ValueError):
            safety.threemf_gcode_size(p)
        with self.assertRaises(ValueError):
            safety.scan_3mf(p, CFG)

    def test_not_zip(self):
        p = self.write("x.3mf", b"not a zip at all")
        with self.assertRaises(ValueError):
            safety.threemf_gcode_size(p)
        with self.assertRaises(ValueError):
            safety.scan_3mf(p, CFG)


if __name__ == "__main__":
    unittest.main()
