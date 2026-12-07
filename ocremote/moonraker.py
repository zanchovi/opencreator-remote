"""Moonraker HTTP client (stdlib only). Every file operation uses the Moonraker root `gcodes`.
Strings go to Moonraker only as URL-encoded query parameters or JSON bodies (PROTOCOL.md 5.3)."""

import http.client
import json
import os
import urllib.error
import urllib.parse
import urllib.request
import uuid

_ROOT = "gcodes"
_CHUNK = 64 * 1024
# Moonraker answers an upload only after processing it (3MF repack, metadata), which can take minutes on the printer.
UPLOAD_TIMEOUT = 600.0
_MAX_FILES = 500
_MB = 1024 * 1024


class MoonrakerError(Exception):
    """A Moonraker call failed. `message` is Moonraker's error message (or the transport error)."""

    def __init__(self, message, status=None):
        Exception.__init__(self, message)
        self.message = str(message)[:500]
        self.status = status


def _safe_relpath(path, allow_empty=False):
    """Validate a path relative to the gcodes root; returns it unchanged or raises MoonrakerError."""
    if not isinstance(path, str):
        raise MoonrakerError("invalid path")
    if path == "":
        if allow_empty:
            return path
        raise MoonrakerError("empty path")
    if path.startswith("/") or "\\" in path or "\x00" in path:
        raise MoonrakerError("invalid path")
    if ".." in path.split("/"):
        raise MoonrakerError("invalid path")
    return path


def _error_from(status, raw):
    """Build a MoonrakerError from a non-2xx response body."""
    msg = "HTTP %d" % status
    try:
        err = json.loads(raw.decode("utf-8", "replace")).get("error")
        if isinstance(err, dict) and err.get("message"):
            msg = str(err["message"])
        elif isinstance(err, str) and err:
            msg = err
    except (ValueError, AttributeError):
        pass
    return MoonrakerError(msg, status)


def _parse_result(raw, status):
    try:
        data = json.loads(raw.decode("utf-8")) if raw else {}
    except ValueError:
        raise MoonrakerError("invalid JSON from Moonraker", status)
    if not isinstance(data, dict):
        raise MoonrakerError("unexpected response from Moonraker", status)
    return data.get("result")


class Moonraker(object):
    def __init__(self, base_url, timeout=10.0):
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        # Moonraker is local: never go through an environment proxy.
        self._opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    # -- generic --------------------------------------------------------------
    def _request(self, method, path, params=None, body=None):
        url = self.base_url + path
        if params:
            url += "?" + urllib.parse.urlencode(params)
        data = None
        headers = {"Accept": "application/json"}
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        elif method == "POST":
            data = b""
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with self._opener.open(req, timeout=self.timeout) as resp:
                raw = resp.read()
                status = resp.status
        except urllib.error.HTTPError as e:
            try:
                raw = e.read()
            except Exception:
                raw = b""
            finally:
                e.close()
            raise _error_from(e.code, raw)
        except (urllib.error.URLError, OSError, http.client.HTTPException, ValueError) as e:
            reason = getattr(e, "reason", e)
            raise MoonrakerError("moonraker unreachable: %s" % (reason,))
        return _parse_result(raw, status)

    def get(self, path, params=None):
        """GET base_url+path?params; returns the JSON `result`. Raises MoonrakerError."""
        return self._request("GET", path, params)

    def post(self, path, params=None, body=None):
        """POST with params as query string and optional JSON body; returns `result`."""
        return self._request("POST", path, params, body)

    def _delete(self, path, params=None):
        return self._request("DELETE", path, params)

    # -- printer --------------------------------------------------------------
    def object_list(self):
        """List of Klipper object names (GET /printer/objects/list)."""
        res = self.get("/printer/objects/list")
        objs = res.get("objects") if isinstance(res, dict) else None
        if not isinstance(objs, list):
            raise MoonrakerError("unexpected objects/list response")
        return objs

    def query(self, objects):
        """objects: {name: None (all fields) | [fields]} -> {name: {field: value}} (POST /printer/objects/query)."""
        res = self.post("/printer/objects/query", body={"objects": objects})
        status = res.get("status") if isinstance(res, dict) else None
        if not isinstance(status, dict):
            raise MoonrakerError("unexpected objects/query response")
        return status

    def server_info(self):
        """GET /server/info -> dict (includes klippy_state)."""
        res = self.get("/server/info")
        if not isinstance(res, dict):
            raise MoonrakerError("unexpected server/info response")
        return res

    def pause(self):
        self.post("/printer/print/pause")

    def resume(self):
        self.post("/printer/print/resume")

    def cancel(self):
        self.post("/printer/print/cancel")

    def start_print(self, filename):
        """POST /printer/print/start?filename=<relpath under gcodes>."""
        self.post("/printer/print/start", params={"filename": _safe_relpath(filename)})

    def emergency_stop(self):
        self.post("/printer/emergency_stop")

    def gcode(self, script):
        """POST /printer/gcode/script with JSON body {"script": script}."""
        self.post("/printer/gcode/script", body={"script": script})

    # -- job queue ------------------------------------------------------------
    def queue_status(self):
        """-> {"state": str, "jobs": [{"job_id", "filename"}]} (GET /server/job_queue/status, trimmed)."""
        res = self.get("/server/job_queue/status")
        if not isinstance(res, dict):
            raise MoonrakerError("unexpected job_queue/status response")
        jobs = []
        for j in res.get("queued_jobs") or []:
            if isinstance(j, dict):
                jobs.append({"job_id": str(j.get("job_id", "")), "filename": str(j.get("filename", ""))})
        return {"state": str(res.get("queue_state", "ready")), "jobs": jobs}

    def queue_add(self, filenames):
        names = [_safe_relpath(f) for f in filenames]
        if not names:
            raise MoonrakerError("no filenames")
        self.post("/server/job_queue/job", body={"filenames": names})

    def queue_remove(self, job_ids):
        ids = [str(i) for i in job_ids]
        if not ids or any(not i or "," in i for i in ids):
            raise MoonrakerError("invalid job ids")
        self._delete("/server/job_queue/job", params={"job_ids": ",".join(ids)})

    def queue_start(self):
        self.post("/server/job_queue/start")

    def queue_pause(self):
        self.post("/server/job_queue/pause")

    # -- files ----------------------------------------------------------------
    def list_files(self, path=""):
        """Files under gcodes/<path> (path is "" or "remote"), newest first, at most 500:
        [{"path": relpath under gcodes, "size": int, "modified": float}]."""
        _safe_relpath(path, allow_empty=True)
        res = self.get("/server/files/list", params={"root": _ROOT})
        if not isinstance(res, list):
            raise MoonrakerError("unexpected files/list response")
        prefix = path.rstrip("/") + "/" if path else ""
        out = []
        for f in res:
            if not isinstance(f, dict) or not isinstance(f.get("path"), str):
                continue
            if prefix and not f["path"].startswith(prefix):
                continue
            try:
                out.append({"path": f["path"], "size": int(f.get("size") or 0),
                            "modified": float(f.get("modified") or 0.0)})
            except (TypeError, ValueError):
                continue
        out.sort(key=lambda f: f["modified"], reverse=True)
        return out[:_MAX_FILES]

    def file_exists(self, relpath):
        _safe_relpath(relpath)
        try:
            self.get("/server/files/metadata", params={"filename": relpath})
        except MoonrakerError as e:
            if e.status == 404:
                return False
            raise
        return True

    def delete_file(self, relpath):
        """DELETE /server/files/gcodes/<relpath>."""
        _safe_relpath(relpath)
        self._delete("/server/files/%s/%s" % (_ROOT, urllib.parse.quote(relpath, safe="/")))

    def disk_free_mb(self):
        """Free MB of the gcodes root, from GET /server/files/directory?path=gcodes disk_usage."""
        res = self.get("/server/files/directory", params={"path": _ROOT, "extended": "false"})
        try:
            return int(res["disk_usage"]["free"]) // _MB
        except (KeyError, TypeError, ValueError):
            raise MoonrakerError("disk_usage missing from files/directory response")

    def upload(self, local_path, filename, path="remote"):
        """Streamed multipart POST /server/files/upload (root=gcodes, path=path), never reading the
        whole file into memory. Returns the stored relpath Moonraker reports (`item.path`), which
        may differ from filename (.3mf becomes .ufp on OpenCreator)."""
        _safe_relpath(path, allow_empty=True)
        if (not isinstance(filename, str) or not filename or "/" in filename or "\\" in filename
                or filename in (".", "..") or any(ord(c) < 32 for c in filename)):
            raise MoonrakerError("invalid filename")
        boundary = "----ocremote" + uuid.uuid4().hex
        pre = []
        for name, value in (("root", _ROOT), ("path", path)):
            pre.append('--%s\r\nContent-Disposition: form-data; name="%s"\r\n\r\n%s\r\n'
                       % (boundary, name, value))
        pre.append('--%s\r\nContent-Disposition: form-data; name="file"; filename="%s"\r\n'
                   'Content-Type: application/octet-stream\r\n\r\n'
                   % (boundary, filename.replace('"', "%22")))
        head = "".join(pre).encode("utf-8")
        tail = ("\r\n--%s--\r\n" % boundary).encode("ascii")

        try:
            fh = open(local_path, "rb")
        except OSError as e:
            raise MoonrakerError("cannot open file: %s" % (e.strerror or e))
        with fh:
            size = os.fstat(fh.fileno()).st_size
            total = len(head) + size + len(tail)

            parts = urllib.parse.urlsplit(self.base_url)
            if parts.scheme == "https":
                conn = http.client.HTTPSConnection(parts.hostname, parts.port, timeout=max(self.timeout, UPLOAD_TIMEOUT))
            elif parts.scheme == "http":
                conn = http.client.HTTPConnection(parts.hostname, parts.port, timeout=max(self.timeout, UPLOAD_TIMEOUT))
            else:
                raise MoonrakerError("unsupported base_url scheme")
            try:
                conn.putrequest("POST", (parts.path or "") + "/server/files/upload")
                conn.putheader("Content-Type", "multipart/form-data; boundary=" + boundary)
                conn.putheader("Content-Length", str(total))
                conn.putheader("Accept", "application/json")
                conn.endheaders()
                conn.send(head)
                sent = 0
                while True:
                    chunk = fh.read(_CHUNK)
                    if not chunk:
                        break
                    sent += len(chunk)
                    if sent > size:
                        raise MoonrakerError("file changed during upload")
                    conn.send(chunk)
                if sent != size:
                    raise MoonrakerError("file changed during upload")
                conn.send(tail)
                resp = conn.getresponse()
                raw = resp.read()
                status = resp.status
            except MoonrakerError:
                raise
            except (OSError, http.client.HTTPException) as e:
                raise MoonrakerError("upload failed: %s" % (e,))
            finally:
                conn.close()
        if not 200 <= status < 300:
            raise _error_from(status, raw)
        try:
            data = json.loads(raw.decode("utf-8"))
            item_path = data["item"]["path"]
        except (ValueError, KeyError, TypeError, AttributeError):
            raise MoonrakerError("unexpected upload response", status)
        if not isinstance(item_path, str) or not item_path:
            raise MoonrakerError("unexpected upload response", status)
        return item_path
