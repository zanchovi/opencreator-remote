import hashlib
import http.server
import io
import json
import os
import shutil
import tempfile
import threading
import time
import unittest
from unittest import mock

from ocremote import download, netpolicy, safety
from ocremote.download import Downloader
from ocremote.moonraker import MoonrakerError
from ocremote.protocol import CommandError, EV_DOWNLOAD_FINISHED, EV_DOWNLOAD_PROGRESS
from ocremote.status import Snapshot

SECRET = "X-Amz-Signature=SECRETSIG"
BODY = b"G28\nG1 X10 Y10\n" * 3000          # ~45 KB
BODY_SHA = hashlib.sha256(BODY).hexdigest()
KB = 1024


# -- fakes ----------------------------------------------------------------------

class Cfg(object):
    def __init__(self, tmp_dir, **kw):
        self.allow_remote_download = True
        self.allow_remote_print = True
        self.allow_insecure_http = True
        self.download_allow_hosts = ("files.invalid",)
        self.hub_url = "https://hub.example"
        self.max_download_mb = 10
        self.max_remote_storage_mb = 100
        self.tmp_dir = tmp_dir
        self.__dict__.update(kw)

    def ca_bundle(self):
        return None


class FakeMoonraker(object):
    def __init__(self):
        self.files = {}          # relpath -> (size, modified)
        self.jobs = []
        self.free_mb = 10000
        self.uploads = []        # (filename, path, sha256 of content)
        self.queued = []
        self.started = []
        self.deleted = []
        self.upload_error = None
        self.start_error = None

    def list_files(self, path=""):
        assert path == "remote"
        items = [{"path": p, "size": s, "modified": m} for p, (s, m) in self.files.items()]
        return sorted(items, key=lambda f: -f["modified"])

    def queue_status(self):
        return {"state": "ready", "jobs": [{"job_id": str(i), "filename": f} for i, f in enumerate(self.jobs)]}

    def delete_file(self, relpath):
        self.deleted.append(relpath)
        del self.files[relpath]

    def disk_free_mb(self):
        return self.free_mb

    def upload(self, local_path, filename, path="remote"):
        if self.upload_error is not None:
            raise self.upload_error
        with open(local_path, "rb") as f:
            data = f.read()
        rel = "%s/%s" % (path, filename)
        if rel.endswith(".3mf"):
            rel = rel[:-4] + ".ufp"
        self.uploads.append((filename, rel, hashlib.sha256(data).hexdigest()))
        self.files[rel] = (len(data), time.time())
        return rel

    def queue_add(self, filenames):
        self.queued.extend(filenames)

    def start_print(self, relpath):
        if self.start_error is not None:
            raise self.start_error
        self.started.append(relpath)


def fake_sanitize(name):
    name = os.path.basename(name)
    if not name or not name.lower().endswith((".gcode", ".gco", ".g", ".3mf")) or "/" in name or ".." in name:
        raise ValueError("bad name")
    return name


def door_gate(snap):
    if snap.door_open:
        raise CommandError("busy", "door open")


# -- server ---------------------------------------------------------------------

class _Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def do_GET(self):
        route = self.path.split("?", 1)[0]
        self.server.requests.append(route)
        fn = self.server.routes[route]
        try:
            fn(self)
        except (BrokenPipeError, ConnectionResetError):    # the client aborted on purpose
            self.close_connection = True

    def log_message(self, *args):
        pass


def body_route(body, length=None, chunked=False, hold=None, pause=0.0):
    def handler(h):
        if hold is not None:
            hold.wait(10)
        h.send_response(200)
        if chunked:
            h.send_header("Transfer-Encoding", "chunked")
        else:
            h.send_header("Content-Length", str(len(body) if length is None else length))
        h.send_header("Connection", "close")
        h.end_headers()
        for i in range(0, len(body), 8 * KB):
            part = body[i:i + 8 * KB]
            if chunked:
                h.wfile.write(b"%x\r\n%s\r\n" % (len(part), part))
            else:
                h.wfile.write(part)
            h.wfile.flush()
            if pause:
                time.sleep(pause)
        if chunked:
            h.wfile.write(b"0\r\n\r\n")
        h.close_connection = True
    return handler


def status_route(code, body=b"SECRET-ERROR-BODY"):
    def handler(h):
        h.send_response(code)
        if code in (301, 302, 307):
            h.send_header("Location", "http://169.254.169.254/latest")
        h.send_header("Content-Length", str(len(body)))
        h.end_headers()
        h.wfile.write(body)
    return handler


# -- tests ----------------------------------------------------------------------

class DownloadTest(unittest.TestCase):
    def setUp(self):
        self.base = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.base, True)
        self.tmp_dir = os.path.join(self.base, "data", "tmp")
        self.cfg = Cfg(self.tmp_dir)
        self.mr = FakeMoonraker()
        self.events = []
        self.finished = threading.Event()
        self.now = time.time()
        self.clock = None                      # optional callable overriding hub_now
        self.snap = Snapshot(status={"state": "standby", "job": None}, door_open=False)

        self.srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self.srv.daemon_threads = True
        self.srv.requests = []
        self.srv.routes = {"/file.gcode": body_route(BODY)}
        threading.Thread(target=self.srv.serve_forever, args=(0.05,), daemon=True).start()
        self.addCleanup(self.srv.server_close)
        self.addCleanup(self.srv.shutdown)
        self.port = self.srv.server_address[1]

        def resolve(host, port, cfg):
            assert host in cfg.download_allow_hosts, host
            return ["127.0.0.1"]
        self.scanned = []
        self.scan_error = None
        patches = [
            mock.patch.object(netpolicy, "resolve_allowed_all", resolve),
            mock.patch.object(safety, "sanitize_filename", fake_sanitize),
            mock.patch.object(safety, "scan_file", self._scan),
            mock.patch.object(safety, "scan_3mf", self._scan),
            mock.patch.object(safety, "threemf_gcode_size", lambda p: 1000),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        self.stderr = io.StringIO()
        p = mock.patch.object(download.sys, "stderr", self.stderr)
        p.start()
        self.addCleanup(p.stop)

    def _scan(self, path, cfg):
        with open(path, "rb") as f:
            self.scanned.append(hashlib.sha256(f.read()).hexdigest())
        if self.scan_error is not None:
            raise self.scan_error

    def hub_now(self):
        return self.clock() if self.clock else self.now

    def publish(self, type_, data):
        self.events.append((type_, json.loads(json.dumps(data))))
        if type_ == EV_DOWNLOAD_FINISHED:
            self.finished.set()

    def downloader(self):
        return Downloader(self.cfg, self.mr, self.publish, self.hub_now, lambda: self.snap, door_gate)

    def job(self, route="/file.gcode", **kw):
        d = {"url": "http://files.invalid:%d%s?%s&X-Amz-Expires=900" % (self.port, route, SECRET),
             "expires_at": int(self.now) + 600, "filename": "file.gcode", "size": len(BODY),
             "sha256": BODY_SHA, "action": "store"}
        d.update(kw)
        return d

    def run_job(self, data, d=None, req_id="r1"):
        d = d or self.downloader()
        self.assertEqual(d.start(req_id, data), {"accepted": True})
        self.assertTrue(self.finished.wait(15), "no download.finished")
        d._thread.join(5)
        self.assertFalse(d.busy)
        return self.finished_event()

    def finished_event(self):
        fin = [e for t, e in self.events if t == EV_DOWNLOAD_FINISHED]
        self.assertEqual(len(fin), 1, fin)
        return fin[0]

    def tearDown(self):
        # Temp files are always removed, and nothing leaks the signed query string.
        if os.path.isdir(self.tmp_dir):
            self.assertEqual(os.listdir(self.tmp_dir), [])
        dump = json.dumps(self.events) + self.stderr.getvalue()
        self.assertNotIn("SECRETSIG", dump)
        self.assertNotIn("SECRET-ERROR-BODY", dump)

    def assertError(self, fin, code, message=None):
        self.assertFalse(fin["ok"], fin)
        self.assertEqual(fin["error"]["code"], code, fin)
        if message is not None:
            self.assertEqual(fin["error"]["message"], message)

    # -- happy paths ------------------------------------------------------------
    def test_store(self):
        fin = self.run_job(self.job())
        self.assertEqual(fin, {"req_id": "r1", "filename": "file.gcode", "ok": True, "error": None,
                               "path": "remote/file.gcode"})
        self.assertEqual(self.mr.uploads, [("file.gcode", "remote/file.gcode", BODY_SHA)])
        self.assertEqual(self.scanned, [BODY_SHA])
        self.assertEqual((self.mr.queued, self.mr.started), ([], []))
        self.assertEqual(oct(os.stat(self.tmp_dir).st_mode & 0o777), "0o700")
        self.assertIn("http://files.invalid:%d/file.gcode" % self.port, self.stderr.getvalue())

    def test_queue(self):
        fin = self.run_job(self.job(action="queue"))
        self.assertTrue(fin["ok"])
        self.assertEqual(self.mr.queued, ["remote/file.gcode"])
        self.assertEqual(self.mr.started, [])

    def test_print_when_idle(self):
        for state in ("standby", "complete", "cancelled"):
            self.setUp_events()
            self.snap = Snapshot(status={"state": state, "job": None}, door_open=False)
            self.mr.files.clear()
            self.mr.started = []
            fin = self.run_job(self.job(action="print"))
            self.assertTrue(fin["ok"], fin)
            self.assertNotIn("queued_instead", fin)
            self.assertEqual(self.mr.started, ["remote/file.gcode"])
        self.assertEqual(self.mr.queued, [])

    def setUp_events(self):
        self.events = []
        self.finished.clear()

    def test_print_door_open_queues_instead(self):
        self.snap = Snapshot(status={"state": "standby", "job": None}, door_open=True)
        fin = self.run_job(self.job(action="print"))
        self.assertTrue(fin["ok"])
        self.assertTrue(fin["queued_instead"])
        self.assertEqual(self.mr.started, [])
        self.assertEqual(self.mr.queued, ["remote/file.gcode"])

    def test_print_while_printing_queues_instead(self):
        self.snap = Snapshot(status={"state": "printing", "job": {"filename": "x.gcode"}}, door_open=False)
        fin = self.run_job(self.job(action="print"))
        self.assertTrue(fin["ok"])
        self.assertTrue(fin["queued_instead"])
        self.assertEqual(self.mr.queued, ["remote/file.gcode"])

    def test_3mf_uses_returned_path(self):
        fin = self.run_job(self.job(filename="model.3mf", action="queue"))
        self.assertTrue(fin["ok"], fin)
        self.assertEqual(fin["path"], "remote/model.ufp")
        self.assertEqual(self.mr.queued, ["remote/model.ufp"])

    def test_chunked_response(self):
        self.srv.routes["/file.gcode"] = body_route(BODY, chunked=True)
        self.assertTrue(self.run_job(self.job())["ok"])

    def test_progress_events(self):
        self.srv.routes["/file.gcode"] = body_route(BODY, pause=0.01)
        with mock.patch.object(download, "PROGRESS_EVERY_S", 0.0):
            fin = self.run_job(self.job())
        self.assertTrue(fin["ok"])
        prog = [e for t, e in self.events if t == EV_DOWNLOAD_PROGRESS]
        self.assertTrue(prog)
        self.assertEqual(set(prog[0]), {"req_id", "filename", "received", "total"})
        self.assertEqual(prog[-1]["total"], len(BODY))
        self.assertEqual(self.events[-1][0], EV_DOWNLOAD_FINISHED)

    def test_progress_rate_limited(self):
        fin = self.run_job(self.job())
        self.assertTrue(fin["ok"])
        self.assertEqual([t for t, _ in self.events], [EV_DOWNLOAD_FINISHED])

    # -- transfer failures ------------------------------------------------------
    def test_checksum_mismatch(self):
        fin = self.run_job(self.job(sha256="0" * 64))
        self.assertError(fin, "checksum")
        self.assertEqual(self.mr.uploads, [])
        self.assertEqual(self.scanned, [])

    def test_oversize_content_length(self):
        self.srv.routes["/file.gcode"] = body_route(BODY + b"extra")
        fin = self.run_job(self.job())
        self.assertError(fin, "too_large")
        self.assertEqual(self.mr.uploads, [])

    def test_oversize_chunked(self):
        self.srv.routes["/file.gcode"] = body_route(BODY + b"extra", chunked=True)
        fin = self.run_job(self.job())
        self.assertError(fin, "too_large")
        self.assertEqual(self.mr.uploads, [])

    def test_short_response(self):
        self.srv.routes["/file.gcode"] = body_route(BODY[:1000], chunked=True)
        self.assertError(self.run_job(self.job()), "bad_response")

    def test_truncated_body(self):
        self.srv.routes["/file.gcode"] = body_route(BODY[:1000], length=len(BODY))
        self.assertError(self.run_job(self.job()), "bad_response")
        self.assertEqual(self.mr.uploads, [])

    def test_redirect_and_error_status(self):
        for code in (302, 404):
            self.setUp_events()
            self.srv.routes["/file.gcode"] = status_route(code)
            self.assertError(self.run_job(self.job()), "bad_response", "http %d" % code)
        self.assertEqual(self.srv.requests, ["/file.gcode", "/file.gcode"])

    def test_connection_refused(self):
        self.srv.shutdown()
        self.srv.server_close()
        fin = self.run_job(self.job())
        self.assertError(fin, "bad_response", "network error")

    def test_blocked_destination(self):
        def blocked(host, port, cfg):
            raise netpolicy.BlockedDestination("destination address not allowed")
        with mock.patch.object(netpolicy, "resolve_allowed_all", blocked):
            fin = self.run_job(self.job())
        self.assertError(fin, "blocked_destination", "destination address not allowed")
        self.assertEqual(self.srv.requests, [])

    def test_expired_before(self):
        d = self.downloader()
        with self.assertRaises(CommandError) as cm:
            d.start("r1", self.job(expires_at=int(self.now) - 1))
        self.assertEqual((cm.exception.code, cm.exception.message), ("bad_request", "expired"))
        self.assertEqual(self.events, [])
        self.assertFalse(d.busy)

    def test_expired_during(self):
        calls = []
        deadline = int(self.now) + 600

        def clock():
            calls.append(1)
            return deadline - 1 if len(calls) <= 2 else deadline + 1
        self.clock = clock
        self.srv.routes["/file.gcode"] = body_route(BODY * 4)
        fin = self.run_job(self.job(size=len(BODY) * 4, sha256=hashlib.sha256(BODY * 4).hexdigest()))
        self.assertError(fin, "expired")
        self.assertEqual(self.mr.uploads, [])

    # -- content ----------------------------------------------------------------
    def test_unsafe_gcode(self):
        self.scan_error = safety.UnsafeGcode(12, "RUN_SHELL_COMMAND", "blocked command")
        fin = self.run_job(self.job(action="print"))
        self.assertError(fin, "unsafe_gcode", "line 12: RUN_SHELL_COMMAND")
        self.assertEqual((self.mr.uploads, self.mr.started, self.mr.queued), ([], [], []))

    def test_3mf_gcode_too_large(self):
        with mock.patch.object(safety, "threemf_gcode_size", lambda p: 11 * 1024 * 1024):
            fin = self.run_job(self.job(filename="m.3mf"))
        self.assertError(fin, "too_large")
        self.assertEqual(self.scanned, [])

    def test_3mf_no_space_for_gcode(self):
        with mock.patch.object(safety, "threemf_gcode_size", lambda p: 9 * 1024 * 1024):
            self.mr.free_mb = 210
            fin = self.run_job(self.job(filename="m.3mf"))
        self.assertError(fin, "no_space")

    def test_invalid_3mf(self):
        def bad(p):
            raise ValueError("not a zip")
        with mock.patch.object(safety, "threemf_gcode_size", bad):
            self.assertError(self.run_job(self.job(filename="m.3mf")), "not_sliced")

    # -- quota and naming -------------------------------------------------------
    def test_quota_prunes_oldest_unprotected(self):
        self.cfg.max_remote_storage_mb = 1
        self.mr.files = {
            "remote/queued.gcode": (400 * KB, 1.0),      # oldest, but queued
            "remote/printing.gcode": (200 * KB, 2.0),    # printing
            "remote/old.gcode": (300 * KB, 3.0),
            "remote/newer.gcode": (100 * KB, 4.0),
        }
        self.mr.jobs = ["remote/queued.gcode"]
        self.snap = Snapshot(status={"state": "printing", "job": {"filename": "remote/printing.gcode"}})
        fin = self.run_job(self.job())       # 45 KB: 1000 + 45 > 1024 KB
        self.assertTrue(fin["ok"], fin)
        self.assertEqual(self.mr.deleted, ["remote/old.gcode"])

    def test_quota_never_prunes_protected(self):
        self.cfg.max_remote_storage_mb = 1
        self.mr.files = {"remote/queued.gcode": (600 * KB, 1.0), "remote/printing.gcode": (400 * KB, 2.0),
                         "remote/small.gcode": (10 * KB, 3.0)}
        self.mr.jobs = ["remote/queued.gcode"]
        self.snap = Snapshot(status={"state": "printing", "job": {"filename": "remote/printing.gcode"}})
        fin = self.run_job(self.job())
        self.assertError(fin, "quota")
        self.assertEqual(self.mr.deleted, [])     # pruning would not help, so nothing is deleted
        self.assertEqual(self.mr.uploads, [])

    def test_quota_file_bigger_than_quota(self):
        self.cfg.max_remote_storage_mb = 1
        self.cfg.max_download_mb = 5
        body = b"G1\n" * 400000
        self.srv.routes["/file.gcode"] = body_route(body)
        fin = self.run_job(self.job(size=len(body), sha256=hashlib.sha256(body).hexdigest()))
        self.assertError(fin, "quota")

    def test_name_collision(self):
        self.mr.files = {"remote/file.gcode": (1, 1.0), "remote/file-1.gcode": (1, 2.0)}
        fin = self.run_job(self.job())
        self.assertTrue(fin["ok"])
        self.assertEqual(fin["path"], "remote/file-2.gcode")
        self.assertEqual(self.mr.uploads[0][0], "file-2.gcode")

    def test_name_collision_3mf_with_ufp(self):
        self.mr.files = {"remote/model.ufp": (1, 1.0)}
        fin = self.run_job(self.job(filename="model.3mf"))
        self.assertEqual(fin["path"], "remote/model-1.ufp")

    def test_no_free_name(self):
        self.mr.files = {"remote/file.gcode": (1, 1.0)}
        self.mr.files.update(("remote/file-%d.gcode" % i, (1, 1.0)) for i in range(1, 100))
        self.assertError(self.run_job(self.job()), "quota", "no free filename")

    # -- moonraker / internal ---------------------------------------------------
    def test_moonraker_error(self):
        self.mr.upload_error = MoonrakerError("upload failed", 500)
        self.assertError(self.run_job(self.job()), "moonraker", "upload failed")

    def test_start_print_error_keeps_path(self):
        self.mr.start_error = MoonrakerError("Printer busy", 400)
        fin = self.run_job(self.job(action="print"))
        self.assertError(fin, "moonraker", "Printer busy")
        self.assertEqual(fin["path"], "remote/file.gcode")

    def test_internal_error_redacts_url(self):
        self.mr.upload_error = RuntimeError("boom " + self.job()["url"])
        fin = self.run_job(self.job())
        self.assertError(fin, "internal", "internal error")
        self.assertIn("Traceback", self.stderr.getvalue())
        self.assertIn("RuntimeError", self.stderr.getvalue())

    def test_publish_failure_still_releases(self):
        def bad_publish(t, data):
            self.events.append((t, data))
            if t == EV_DOWNLOAD_FINISHED:
                self.finished.set()
            raise RuntimeError("mqtt down")
        d = Downloader(self.cfg, self.mr, bad_publish, self.hub_now, lambda: self.snap, door_gate)
        d.start("r1", self.job())
        self.assertTrue(self.finished.wait(15))
        d._thread.join(5)
        self.assertFalse(d.busy)
        self.assertEqual(len([1 for t, _ in self.events if t == EV_DOWNLOAD_FINISHED]), 1)

    # -- synchronous checks -----------------------------------------------------
    def test_busy_when_running(self):
        hold = threading.Event()
        self.srv.routes["/file.gcode"] = body_route(BODY, hold=hold)
        d = self.downloader()
        d.start("r1", self.job())
        self.assertTrue(d.busy)
        with self.assertRaises(CommandError) as cm:
            d.start("r2", self.job())
        self.assertEqual(cm.exception.code, "busy")
        hold.set()
        self.assertTrue(self.finished.wait(15))
        d._thread.join(5)
        self.assertFalse(d.busy)
        fin = self.finished_event()
        self.assertEqual((fin["req_id"], fin["ok"]), ("r1", True))
        # Free again: a second download is accepted.
        self.setUp_events()
        self.mr.files.clear()
        self.assertTrue(self.run_job(self.job(), d=d, req_id="r3")["ok"])

    def test_no_space(self):
        self.mr.free_mb = 200      # < 2 * size + 200 MB
        d = self.downloader()
        with self.assertRaises(CommandError) as cm:
            d.start("r1", self.job())
        self.assertEqual(cm.exception.code, "busy")
        self.assertFalse(d.busy)

    def test_no_space_tmp_filesystem(self):
        d = self.downloader()

        class St(object):
            f_bavail, f_frsize = 10, 4096
        with mock.patch.object(download.os, "statvfs", lambda p: St()):
            with self.assertRaises(CommandError) as cm:
                d.start("r1", self.job())
        self.assertEqual(cm.exception.code, "busy")
        self.assertFalse(d.busy)

    def test_disabled(self):
        self.cfg.allow_remote_download = False
        with self.assertRaises(CommandError) as cm:
            self.downloader().start("r1", self.job())
        self.assertEqual(cm.exception.code, "disabled")
        self.cfg.allow_remote_download = True
        self.cfg.allow_remote_print = False
        with self.assertRaises(CommandError) as cm:
            self.downloader().start("r1", self.job(action="print"))
        self.assertEqual(cm.exception.code, "disabled")
        self.assertEqual(self.events, [])

    def test_bad_requests(self):
        d = self.downloader()
        cases = [
            {"url": 5}, {"url": "http://files.invalid/" + "a" * 4096}, {"url": "ftp://files.invalid/x.gcode"},
            {"url": "http://u:p@files.invalid/x.gcode"},
            {"expires_at": float(self.now + 600)}, {"expires_at": True}, {"expires_at": "1"},
            {"filename": None}, {"filename": "evil.sh"}, {"filename": "../x.txt"},
            {"size": 0}, {"size": -1}, {"size": True}, {"size": 1.5}, {"size": 10 * 1024 * 1024 + 1},
            {"sha256": BODY_SHA.upper()}, {"sha256": BODY_SHA[:63]}, {"sha256": 1},
            {"action": "run"}, {"action": None},
        ]
        for patch in cases:
            with self.subTest(patch=patch):
                with self.assertRaises(CommandError) as cm:
                    d.start("r1", self.job(**patch))
                self.assertEqual(cm.exception.code, "bad_request")
                self.assertNotIn("SECRETSIG", cm.exception.message)
        with self.assertRaises(CommandError):
            d.start("r1", "not a dict")
        self.cfg.allow_insecure_http = False
        with self.assertRaises(CommandError) as cm:
            d.start("r1", self.job())
        self.assertEqual(cm.exception.code, "bad_request")
        self.assertFalse(d.busy)
        self.assertEqual(self.events, [])
        self.assertEqual(self.srv.requests, [])

    def test_stale_temp_files_cleaned(self):
        os.makedirs(self.tmp_dir)
        for name in ("dl-abc.part", "dl-def.part"):
            open(os.path.join(self.tmp_dir, name), "wb").close()
        self.downloader()
        self.assertEqual(os.listdir(self.tmp_dir), [])

    def test_exactly_one_finished_per_start(self):
        d = self.downloader()
        for i, kw in enumerate([{}, {"sha256": "1" * 64}, {"action": "queue"}]):
            self.setUp_events()
            self.mr.files.clear()
            fin = self.run_job(self.job(**kw), d=d, req_id="r%d" % i)
            self.assertEqual(fin["req_id"], "r%d" % i)


if __name__ == "__main__":
    unittest.main()
