import unittest

from ocremote import safety
from ocremote.config import Config


class ShellMacroTests(unittest.TestCase):
    def tearDown(self):
        safety.set_dynamic_blocked([])

    def test_transitive_taint(self):
        settings = {
            "gcode_macro oc_update": {"gcode": "\nRUN_SHELL_COMMAND CMD=oc_update"},
            "gcode_macro wrapper": {"gcode": "M117 hi\nOC_UPDATE"},
            "gcode_macro outer": {"gcode": "{% if x %}WRAPPER{% endif %}"},
            "gcode_macro safe": {"gcode": "G28\nM117 RUN_SHELL"},
            "printer": {"kinematics": "corexy"},
        }
        self.assertEqual(safety.shell_macros(settings), {"OC_UPDATE", "WRAPPER", "OUTER"})

    def test_dynamic_block_applies_to_scan(self):
        cfg = Config()
        safety.set_dynamic_blocked(["outer"])
        with self.assertRaises(safety.UnsafeGcode):
            safety.scan_text("G28\nouter", cfg)
        safety.scan_text("G28\nSAFE", cfg)

    def test_static_oc_update_always_blocked(self):
        with self.assertRaises(safety.UnsafeGcode):
            safety.scan_text("OC_UPDATE", Config())


if __name__ == "__main__":
    unittest.main()
