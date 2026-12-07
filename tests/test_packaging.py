"""Packaging checks: manifest, shell syntax, install idempotence, default config."""
import glob
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
# The OpenCreator plugin manager (opencreator-fs/fs/usr/data/opencreator/plugin-manager), used to validate the
# manifest with the real loader. Point OC_PLUGIN_MANAGER at it; the test is skipped when it isn't available.
MANAGER = os.environ.get("OC_PLUGIN_MANAGER", "")


def shell_files():
    files = glob.glob(os.path.join(ROOT, "bin", "*.sh"))
    files += glob.glob(os.path.join(ROOT, "scripts", "*.sh"))
    files.append(os.path.join(ROOT, "bin", "oc-remote"))
    return files


class PackagingTest(unittest.TestCase):
    def manifest(self):
        with open(os.path.join(ROOT, "opencreator-plugin.json")) as f:
            return json.load(f)

    def test_manifest_with_plugin_manager(self):
        if not os.path.isdir(MANAGER):
            self.skipTest("plugin manager not available")
        sys.path.insert(0, MANAGER)
        try:
            import oc_plugin
            m = oc_plugin.load_manifest(ROOT)
        finally:
            sys.path.remove(MANAGER)
        self.assertEqual(m["id"], "remote")
        self.assertEqual(m["restart"], [])

    def test_referenced_files_exist(self):
        m = self.manifest()
        refs = [i["exec"] for i in m["startup"]] + list(m["scripts"].values())
        self.assertTrue(refs)
        for rel in refs:
            self.assertTrue(os.path.isfile(os.path.join(ROOT, rel)), rel)

    def test_shell_syntax(self):
        for path in shell_files():
            r = subprocess.run(["sh", "-n", path], stderr=subprocess.PIPE, universal_newlines=True)
            self.assertEqual(r.returncode, 0, "%s: %s" % (path, r.stderr))

    def test_install_idempotent(self):
        with tempfile.TemporaryDirectory() as tmp:
            conf_dir = os.path.join(tmp, "config")
            data = os.path.join(tmp, "data")
            env = dict(os.environ, OC_PLUGIN_DIR=ROOT, OC_CONFIG_DIR=conf_dir, OC_PLUGIN_DATA=data)
            script = os.path.join(ROOT, "scripts", "install.sh")
            conf = os.path.join(conf_dir, "remote.conf")
            r = subprocess.run(["sh", script], env=env, stdout=subprocess.PIPE,
                               stderr=subprocess.STDOUT, universal_newlines=True)
            self.assertEqual(r.returncode, 0, r.stdout)
            self.assertTrue(os.path.isfile(conf))
            self.assertEqual(os.stat(data).st_mode & 0o777, 0o700)
            with open(conf, "w") as f:
                f.write("# user edit\n")
            r = subprocess.run(["sh", script], env=env, stdout=subprocess.PIPE,
                               stderr=subprocess.STDOUT, universal_newlines=True)
            self.assertEqual(r.returncode, 0, r.stdout)
            with open(conf) as f:
                self.assertEqual(f.read(), "# user edit\n")

    def test_example_config_is_disabled(self):
        sys.path.insert(0, ROOT)
        try:
            from ocremote import config
        finally:
            sys.path.remove(ROOT)
        with tempfile.TemporaryDirectory() as tmp:
            shutil.copy(os.path.join(ROOT, "remote.conf.example"), os.path.join(tmp, "remote.conf"))
            c = config.load({"OC_CONFIG_DIR": tmp})
        self.assertFalse(c.enabled)


if __name__ == "__main__":
    unittest.main()
