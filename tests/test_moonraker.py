import email.parser
import email.policy
import json
import os
import tempfile
import threading
import unittest
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from ocremote.moonraker import Moonraker, MoonrakerError


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def _send(self, status, payload):
        body = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _handle(self):
        u = urllib.parse.urlsplit(self.path)
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length) if length else b""
        srv = self.server
        rec = {"method": self.command, "path": u.path, "query": urllib.parse.parse_qs(u.query),
               "raw_path": self.path, "headers": self.headers, "body": body}
        srv.requests.append(rec)
        if u.path == "/server/files/upload":
            return self._upload(rec)
        route = srv.routes.get((self.command, u.path))
        if route is None:
            return self._send(404, {"error": {"code": 404, "message": "Not Found"}})
        status, payload = route(rec) if callable(route) else route
        self._send(status, payload)

    def _upload(self, rec):
        ctype = rec["headers"]["Content-Type"]
        msg = email.parser.BytesParser(policy=email.policy.HTTP).parsebytes(
            b"Content-Type: " + ctype.encode() + b"\r\n\r\n" + rec["body"])
        fields = {}
        for part in msg.iter_parts():
            fields[part.get_param("name", header="content-disposition")] = (
                part.get_filename(), part.get_payload(decode=True))
        self.server.uploads.append(fields)
        if self.server.upload_status != 200:
            return self._send(self.server.upload_status, {"error": {"code": 400, "message": "nope"}})
        name = fields["file"][0]
        stored = self.server.upload_rename(name)
        self._send(201, {"item": {"path": "%s/%s" % (fields["path"][1].decode(), stored),
                                  "root": "gcodes"}, "action": "create_file"})

    do_GET = do_POST = do_DELETE = _handle


class MoonrakerTest(unittest.TestCase):
    def setUp(self):
        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self.srv.requests, self.srv.routes, self.srv.uploads = [], {}, []
        self.srv.upload_status = 200
        self.srv.upload_rename = lambda n: n
        threading.Thread(target=self.srv.serve_forever, args=(0.01,), daemon=True).start()
        self.mr = Moonraker("http://127.0.0.1:%d/" % self.srv.server_address[1], timeout=5)

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()

    def last(self):
        return self.srv.requests[-1]

    # -- JSON calls -----------------------------------------------------------
    def test_object_list_and_query(self):
        self.srv.routes[("GET", "/printer/objects/list")] = (200, {"result": {"objects": ["fan", "extruder"]}})
        self.assertEqual(self.mr.object_list(), ["fan", "extruder"])
        self.srv.routes[("POST", "/printer/objects/query")] = (
            200, {"result": {"status": {"fan": {"speed": 1.0}}, "eventtime": 1}})
        self.assertEqual(self.mr.query({"fan": ["speed"], "webhooks": None}), {"fan": {"speed": 1.0}})
        self.assertEqual(json.loads(self.last()["body"]), {"objects": {"fan": ["speed"], "webhooks": None}})
        self.assertEqual(self.last()["headers"]["Content-Type"], "application/json")

    def test_server_info_queue_and_control(self):
        self.srv.routes[("GET", "/server/info")] = (200, {"result": {"klippy_state": "ready"}})
        self.assertEqual(self.mr.server_info()["klippy_state"], "ready")
        self.srv.routes[("GET", "/server/job_queue/status")] = (200, {"result": {
            "queued_jobs": [{"job_id": "0001", "filename": "a.gcode", "time_added": 1}],
            "queue_state": "paused"}})
        self.assertEqual(self.mr.queue_status(),
                         {"state": "paused", "jobs": [{"job_id": "0001", "filename": "a.gcode"}]})
        ok = (200, {"result": "ok"})
        for p in ("pause", "resume", "cancel"):
            self.srv.routes[("POST", "/printer/print/" + p)] = ok
            getattr(self.mr, p)()
            self.assertEqual(self.last()["path"], "/printer/print/" + p)
        self.srv.routes[("POST", "/printer/emergency_stop")] = ok
        self.mr.emergency_stop()
        for p in ("start", "pause"):
            self.srv.routes[("POST", "/server/job_queue/" + p)] = ok
        self.mr.queue_start()
        self.mr.queue_pause()

    def test_start_print_encodes_filename(self):
        self.srv.routes[("POST", "/printer/print/start")] = (200, {"result": "ok"})
        name = "remote/my file & more=1.gcode"
        self.mr.start_print(name)
        self.assertEqual(self.last()["query"], {"filename": [name]})
        self.assertNotIn(" ", self.last()["raw_path"])
        self.assertNotIn("&more", self.last()["raw_path"])
        self.assertIn("%26", self.last()["raw_path"])

    def test_gcode_and_queue_bodies(self):
        self.srv.routes[("POST", "/printer/gcode/script")] = (200, {"result": "ok"})
        self.mr.gcode("G28\nM117 hi & there")
        self.assertEqual(json.loads(self.last()["body"]), {"script": "G28\nM117 hi & there"})
        self.srv.routes[("POST", "/server/job_queue/job")] = (200, {"result": {}})
        self.mr.queue_add(["a b.gcode", "remote/c&d.gcode"])
        self.assertEqual(json.loads(self.last()["body"]), {"filenames": ["a b.gcode", "remote/c&d.gcode"]})
        self.srv.routes[("DELETE", "/server/job_queue/job")] = (200, {"result": {}})
        self.mr.queue_remove(["1", "2"])
        self.assertEqual(self.last()["method"], "DELETE")
        self.assertEqual(self.last()["query"], {"job_ids": ["1,2"]})
        with self.assertRaises(MoonrakerError):
            self.mr.queue_remove(["1,2"])

    # -- errors ---------------------------------------------------------------
    def test_error_mapping(self):
        self.srv.routes[("POST", "/printer/print/pause")] = (
            400, {"error": {"code": 400, "message": "Klippy Disconnected"}})
        with self.assertRaises(MoonrakerError) as cm:
            self.mr.pause()
        self.assertEqual(cm.exception.status, 400)
        self.assertEqual(cm.exception.message, "Klippy Disconnected")
        with self.assertRaises(MoonrakerError) as cm:
            self.mr.get("/nope")
        self.assertEqual(cm.exception.status, 404)

    def test_non_json_error_and_bad_success(self):
        self.srv.routes[("GET", "/x")] = (500, "plain")
        with self.assertRaises(MoonrakerError) as cm:
            self.mr.get("/x")
        self.assertEqual(cm.exception.status, 500)
        with self.assertRaises(MoonrakerError):
            self.srv.routes[("GET", "/printer/objects/list")] = (200, {"result": {}})
            self.mr.object_list()

    def test_connection_refused(self):
        port = self.srv.server_address[1]
        self.srv.shutdown()
        self.srv.server_close()
        mr = Moonraker("http://127.0.0.1:%d" % port, timeout=1)
        with self.assertRaises(MoonrakerError) as cm:
            mr.server_info()
        self.assertIsNone(cm.exception.status)
        self.setUp()  # so tearDown has a live server to stop

    # -- path validation ------------------------------------------------------
    def test_path_rejection(self):
        n = len(self.srv.requests)
        for bad in ("../x.gcode", "a/../b", "/etc/passwd", "a/..", ".."):
            for fn in (self.mr.delete_file, self.mr.file_exists, self.mr.start_print):
                with self.assertRaises(MoonrakerError):
                    fn(bad)
            with self.assertRaises(MoonrakerError):
                self.mr.list_files(bad)
            with self.assertRaises(MoonrakerError):
                self.mr.queue_add([bad])
        self.assertEqual(len(self.srv.requests), n)

    def test_delete_file_quotes_path(self):
        self.srv.routes[("DELETE", "/server/files/gcodes/remote/a%20b%231.gcode")] = (200, {"result": {}})
        self.mr.delete_file("remote/a b#1.gcode")
        self.assertEqual(self.last()["method"], "DELETE")
        self.assertEqual(self.last()["raw_path"], "/server/files/gcodes/remote/a%20b%231.gcode")

    def test_file_exists(self):
        self.srv.routes[("GET", "/server/files/metadata")] = (200, {"result": {"filename": "a"}})
        self.assertTrue(self.mr.file_exists("a b&c.gcode"))
        self.assertEqual(self.last()["query"], {"filename": ["a b&c.gcode"]})
        self.srv.routes[("GET", "/server/files/metadata")] = (404, {"error": {"code": 404, "message": "x"}})
        self.assertFalse(self.mr.file_exists("a.gcode"))
        self.srv.routes[("GET", "/server/files/metadata")] = (500, {"error": {"code": 500, "message": "x"}})
        with self.assertRaises(MoonrakerError):
            self.mr.file_exists("a.gcode")

    # -- files ----------------------------------------------------------------
    def test_list_files_filter_sort_cap(self):
        files = [{"path": "old.gcode", "modified": 1.0, "size": 1},
                 {"path": "remote/a.gcode", "modified": 5.0, "size": 2},
                 {"path": "remote/b.gcode", "modified": 9.5, "size": 3},
                 {"path": "remote2/c.gcode", "modified": 99.0, "size": 4},
                 {"path": "top.gcode", "modified": 50.0, "size": 5, "permissions": "rw"}]
        self.srv.routes[("GET", "/server/files/list")] = (200, {"result": files})
        got = self.mr.list_files("remote")
        self.assertEqual([f["path"] for f in got], ["remote/b.gcode", "remote/a.gcode"])
        self.assertEqual(got[0], {"path": "remote/b.gcode", "size": 3, "modified": 9.5})
        self.assertEqual(self.last()["query"], {"root": ["gcodes"]})
        self.assertEqual([f["path"] for f in self.mr.list_files("")],
                         ["remote2/c.gcode", "top.gcode", "remote/b.gcode", "remote/a.gcode", "old.gcode"])
        self.srv.routes[("GET", "/server/files/list")] = (200, {"result": [
            {"path": "f%d.gcode" % i, "modified": float(i), "size": 1} for i in range(700)]})
        got = self.mr.list_files()
        self.assertEqual(len(got), 500)
        self.assertEqual(got[0]["path"], "f699.gcode")

    def test_disk_free_mb(self):
        self.srv.routes[("GET", "/server/files/directory")] = (200, {"result": {
            "disk_usage": {"total": 10 * 1024 ** 3, "used": 1024 ** 3, "free": 5 * 1024 ** 2 + 123}}})
        self.assertEqual(self.mr.disk_free_mb(), 5)
        self.assertEqual(self.last()["query"], {"path": ["gcodes"], "extended": ["false"]})
        self.srv.routes[("GET", "/server/files/directory")] = (200, {"result": {}})
        with self.assertRaises(MoonrakerError):
            self.mr.disk_free_mb()

    # -- upload ---------------------------------------------------------------
    def _tmpfile(self, data):
        fd, p = tempfile.mkstemp()
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        self.addCleanup(os.unlink, p)
        return p

    def test_streamed_upload_5mb(self):
        data = os.urandom(5 * 1024 * 1024 + 17)
        p = self._tmpfile(data)
        stored = self.mr.upload(p, "my model.gcode", "remote")
        self.assertEqual(stored, "remote/my model.gcode")
        up = self.srv.uploads[0]
        self.assertEqual(up["root"][1], b"gcodes")
        self.assertEqual(up["path"][1], b"remote")
        self.assertEqual(up["file"][0], "my model.gcode")
        self.assertEqual(up["file"][1], data)
        h = self.last()["headers"]
        self.assertEqual(int(h["Content-Length"]), len(self.last()["body"]))
        self.assertIsNone(h.get("Transfer-Encoding"))
        self.assertTrue(h["Content-Type"].startswith("multipart/form-data; boundary="))

    def test_upload_returns_item_path_as_is(self):
        self.srv.upload_rename = lambda n: n.replace(".3mf", ".ufp")
        self.assertEqual(self.mr.upload(self._tmpfile(b"zip"), "a.3mf"), "remote/a.ufp")

    def test_upload_empty_file_and_quote_in_name(self):
        self.assertEqual(self.mr.upload(self._tmpfile(b""), 'a"b.gcode', ""), '/a%22b.gcode')
        self.assertEqual(self.srv.uploads[0]["file"][1], b"")

    def test_upload_errors(self):
        p = self._tmpfile(b"x")
        self.srv.upload_status = 400
        with self.assertRaises(MoonrakerError) as cm:
            self.mr.upload(p, "a.gcode")
        self.assertEqual(cm.exception.status, 400)
        self.assertEqual(cm.exception.message, "nope")
        for bad_name in ("../a.gcode", "a/b.gcode", "", ".."):
            with self.assertRaises(MoonrakerError):
                self.mr.upload(p, bad_name)
        with self.assertRaises(MoonrakerError):
            self.mr.upload(p, "a.gcode", "../x")
        with self.assertRaises(MoonrakerError):
            self.mr.upload(p + ".missing", "a.gcode")


if __name__ == "__main__":
    unittest.main()
