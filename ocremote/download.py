"""job.download pipeline (PROTOCOL.md 5.2). One download at a time, in a worker thread."""
import errno
import hashlib
import hmac
import http.client
import os
import re
import socket
import ssl
import sys
import tempfile
import threading
import time
import traceback
from urllib.parse import urlsplit

from ocremote import netpolicy, safety
from ocremote.moonraker import MoonrakerError
from ocremote.protocol import (
    CommandError, D_BAD_RESPONSE, D_BLOCKED, D_CHECKSUM, D_EXPIRED, D_NO_SPACE, D_QUOTA, D_TOO_LARGE, D_UNSAFE, D_NOT_SLICED,
    E_BAD_REQUEST, E_BUSY, E_DISABLED, E_INTERNAL, E_MOONRAKER, EV_DOWNLOAD_FINISHED, EV_DOWNLOAD_PROGRESS,
)

MB = 1024 * 1024
CHUNK = 64 * 1024
READ_TIMEOUT_S = 30.0
PROGRESS_EVERY_S = 2.0
SPACE_MARGIN = 200 * MB
MAX_NAME = 120
MAX_SUFFIX = 99
ACTIONS = ("store", "queue", "print")
IDLE_STATES = ("standby", "complete", "cancelled")
REMOTE_DIR = "remote"
TMP_PREFIX = "dl-"
TMP_SUFFIX = ".part"
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_PRINTABLE_RE = re.compile(r"[^\x21-\x7e]")


class _Fail(Exception):
    """A download.finished error with a code and a generic message."""

    def __init__(self, code, message):
        Exception.__init__(self, message)
        self.code = code
        self.message = message


def _log(msg):
    sys.stderr.write("ocremote.download: %s\n" % msg)
    sys.stderr.flush()


def _is_int(v):
    return isinstance(v, int) and not isinstance(v, bool)


class Downloader(object):
    def __init__(self, cfg, moonraker, publish_event, hub_now, snapshot, start_gate):
        """publish_event(type, data); hub_now() -> hub-corrected unix seconds (float);
        snapshot() -> status.Snapshot; start_gate(snapshot) -> None or raises CommandError(E_BUSY) (door, 5.3)."""
        self.cfg = cfg
        self.moonraker = moonraker
        self.publish_event = publish_event
        self.hub_now = hub_now
        self.snapshot = snapshot
        self.start_gate = start_gate
        self._lock = threading.Lock()   # held from an accepted start() until download.finished is sent
        self._thread = None
        try:
            self._ensure_tmp_dir()
            self._clean_stale()
        except OSError as e:
            _log("temp dir setup failed: %s" % e.strerror)

    @property
    def busy(self):
        return self._lock.locked()

    def start(self, req_id, data):
        """Validate synchronously (steps 1-3, raising CommandError with E_DISABLED/E_BAD_REQUEST/E_BUSY),
        then run steps 4-11 in a daemon thread. Returns {"accepted": True}."""
        job = self._validate(data)
        if not self._lock.acquire(False):
            raise CommandError(E_BUSY, "a download is already running")
        try:
            self._check_space(job["size"])
            t = threading.Thread(target=self._run, args=(req_id, job), name="ocremote-download")
            t.daemon = True
            t.start()
        except BaseException:
            self._lock.release()
            raise
        self._thread = t
        return {"accepted": True}

    # -- steps 1-3 (synchronous) ----------------------------------------------
    def _validate(self, data):
        cfg = self.cfg
        if not cfg.allow_remote_download:
            raise CommandError(E_DISABLED, "remote download is disabled")
        if not isinstance(data, dict):
            raise CommandError(E_BAD_REQUEST, "data must be an object")
        action = data.get("action")
        if action not in ACTIONS:
            raise CommandError(E_BAD_REQUEST, "action must be store, queue or print")
        if action == "print" and not cfg.allow_remote_print:
            raise CommandError(E_DISABLED, "remote print is disabled")
        url = data.get("url")
        if not isinstance(url, str) or not 1 <= len(url) <= netpolicy.MAX_URL:
            raise CommandError(E_BAD_REQUEST, "url must be a string of at most %d chars" % netpolicy.MAX_URL)
        expires_at = data.get("expires_at")
        if not _is_int(expires_at):
            raise CommandError(E_BAD_REQUEST, "expires_at must be an integer")
        filename = data.get("filename")
        if not isinstance(filename, str):
            raise CommandError(E_BAD_REQUEST, "filename must be a string")
        size = data.get("size")
        max_bytes = cfg.max_download_mb * MB
        if not _is_int(size) or size < 1:
            raise CommandError(E_BAD_REQUEST, "size must be a positive integer")
        if size > max_bytes:
            raise CommandError(E_BAD_REQUEST, "size exceeds max_download_mb")
        sha256 = data.get("sha256")
        if not isinstance(sha256, str) or not _SHA256_RE.match(sha256):
            raise CommandError(E_BAD_REQUEST, "sha256 must be 64 lowercase hex chars")
        if self.hub_now() > expires_at:
            raise CommandError(E_BAD_REQUEST, "expired")
        try:
            netpolicy.check_url(url, cfg)
        except netpolicy.BlockedDestination as e:
            raise CommandError(E_BAD_REQUEST, str(e))
        try:
            name = safety.sanitize_filename(filename)
        except ValueError:
            raise CommandError(E_BAD_REQUEST, "invalid filename")
        return {"url": url, "expires_at": expires_at, "filename": name, "size": size, "sha256": sha256,
                "action": action}

    def _check_space(self, nbytes):
        """busy unless both the temp filesystem and Moonraker's gcodes root have 2 x nbytes + 200 MB free."""
        need = 2 * nbytes + SPACE_MARGIN
        try:
            self._ensure_tmp_dir()
            tmp_free = self._tmp_free_bytes()
        except OSError:
            raise CommandError(E_INTERNAL, "temp directory unavailable")
        try:
            dest_free = int(self.moonraker.disk_free_mb()) * MB
        except MoonrakerError as e:
            raise CommandError(E_MOONRAKER, e.message)
        if tmp_free < need or dest_free < need:
            raise CommandError(E_BUSY, "not enough free space")

    # -- steps 4-11 (worker thread) -------------------------------------------
    def _run(self, req_id, job):
        result = {"req_id": req_id, "filename": job["filename"], "ok": False, "error": None}
        tmp_path = None
        try:
            try:
                fd, tmp_path = tempfile.mkstemp(prefix=TMP_PREFIX, suffix=TMP_SUFFIX, dir=self.cfg.tmp_dir)
            except OSError:
                raise _Fail(E_INTERNAL, "cannot create temp file")
            with os.fdopen(fd, "wb") as out:
                self._fetch(req_id, job, out)
            self._check_content(job, tmp_path)
            self._make_room(job["size"])
            name = self._free_name(job["filename"])
            path = self.moonraker.upload(tmp_path, name, path=REMOTE_DIR)
            if not isinstance(path, str) or not path:
                raise _Fail(E_MOONRAKER, "upload returned no path")
            result["path"] = path
            self._do_action(job["action"], path, result)
            result["ok"] = True
        except _Fail as e:
            result["error"] = {"code": e.code, "message": e.message}
        except netpolicy.BlockedDestination as e:
            result["error"] = {"code": D_BLOCKED, "message": str(e)}
        except netpolicy.BadResponse as e:
            result["error"] = {"code": D_BAD_RESPONSE, "message": str(e)}
        except safety.UnsafeGcode as e:
            result["error"] = {"code": D_UNSAFE, "message": "line %d: %s" % (e.line_no, _clean(e.command, 64))}
        except MoonrakerError as e:
            result["error"] = {"code": E_MOONRAKER, "message": e.message}
        except Exception:
            self._log_traceback(job["url"])
            result["error"] = {"code": E_INTERNAL, "message": "internal error"}
        finally:
            try:
                if tmp_path is not None:
                    self._remove(tmp_path)
                if not result["ok"]:
                    if result["error"] is None:
                        result["error"] = {"code": E_INTERNAL, "message": "internal error"}
                    _log("download %s failed: %s" % (netpolicy.redact(job["url"]), result["error"]["code"]))
                try:
                    self.publish_event(EV_DOWNLOAD_FINISHED, result)
                except Exception as e:
                    _log("publishing %s failed: %s" % (EV_DOWNLOAD_FINISHED, type(e).__name__))
            finally:
                self._lock.release()

    def _fetch(self, req_id, job, out):
        """Steps 4-6 (transfer part): stream into `out`, hashing as we go."""
        url, size, expires_at = job["url"], job["size"], job["expires_at"]
        _log("downloading %s (%d bytes)" % (netpolicy.redact(url), size))
        digest = hashlib.sha256()
        received = 0
        try:
            resp = netpolicy.open_get(url, self.cfg, timeout=READ_TIMEOUT_S)
        except _TRANSPORT_ERRORS as e:
            raise _Fail(D_BAD_RESPONSE, _transport_message(e))
        try:
            length = resp.getheader("Content-Length")
            if length is not None:
                try:
                    length = int(length.strip())
                except ValueError:
                    raise _Fail(D_BAD_RESPONSE, "invalid content-length")
                if length > size:
                    raise _Fail(D_TOO_LARGE, "response is larger than the declared size")
                if length < size:
                    raise _Fail(D_BAD_RESPONSE, "response is shorter than the declared size")
            last_progress = time.monotonic()
            while received < size:
                if self.hub_now() > expires_at:
                    raise _Fail(D_EXPIRED, "url expired during download")
                chunk = self._read(resp, min(CHUNK, size - received))
                if not chunk:
                    raise _Fail(D_BAD_RESPONSE, "response ended early")
                try:
                    out.write(chunk)
                except OSError as e:
                    raise _write_fail(e)
                digest.update(chunk)
                received += len(chunk)
                now = time.monotonic()
                if now - last_progress >= PROGRESS_EVERY_S:
                    last_progress = now
                    self._progress(req_id, job["filename"], received, size)
            if length is None and self._read(resp, 1):
                raise _Fail(D_TOO_LARGE, "response is larger than the declared size")
        finally:
            resp.close()
        try:
            out.flush()
            os.fsync(out.fileno())
        except OSError as e:
            raise _write_fail(e)
        if not hmac.compare_digest(digest.hexdigest(), job["sha256"]):
            raise _Fail(D_CHECKSUM, "sha256 mismatch")

    @staticmethod
    def _read(resp, n):
        try:
            return resp.read(n)
        except _TRANSPORT_ERRORS as e:
            raise _Fail(D_BAD_RESPONSE, _transport_message(e))

    def _progress(self, req_id, filename, received, total):
        try:
            self.publish_event(EV_DOWNLOAD_PROGRESS, {"req_id": req_id, "filename": filename,
                                                      "received": received, "total": total})
        except Exception as e:
            _log("publishing %s failed: %s" % (EV_DOWNLOAD_PROGRESS, type(e).__name__))

    def _check_content(self, job, tmp_path):
        """Steps 6-7: 3MF size and space checks, then the gcode safety scan."""
        if job["filename"].lower().endswith(".3mf"):
            try:
                gcode_size = safety.threemf_gcode_size(tmp_path)
            except ValueError:
                raise _Fail(D_NOT_SLICED, "the 3MF has no sliced G-code (Metadata/*.gcode)")
            if not _is_int(gcode_size) or gcode_size < 0:
                raise _Fail(E_INTERNAL, "invalid 3MF gcode size")
            if gcode_size > self.cfg.max_download_mb * MB:
                raise _Fail(D_TOO_LARGE, "3MF gcode exceeds max_download_mb")
            need = 2 * gcode_size + SPACE_MARGIN
            if self._tmp_free_bytes() < need or int(self.moonraker.disk_free_mb()) * MB < need:
                raise _Fail(D_NO_SPACE, "not enough free space for the 3MF gcode")
            safety.scan_3mf(tmp_path, self.cfg)
        else:
            safety.scan_file(tmp_path, self.cfg)

    def _make_room(self, nbytes):
        """Step 8: prune the oldest unprotected files in remote/ so nbytes fits under max_remote_storage_mb.
        Deletes nothing unless pruning is enough."""
        limit = self.cfg.max_remote_storage_mb * MB
        if nbytes > limit:
            raise _Fail(D_QUOTA, "file is larger than max_remote_storage_mb")
        files = self._remote_files()
        total = sum(f["size"] for f in files)
        if total + nbytes <= limit:
            return
        protected = set()
        queue = self.moonraker.queue_status()
        if not isinstance(queue, dict):
            raise _Fail(E_MOONRAKER, "invalid job queue status")
        for j in queue.get("jobs") or ():
            if isinstance(j, dict) and isinstance(j.get("filename"), str):
                protected.add(_norm(j["filename"]))
        status = getattr(self.snapshot(), "status", None) or {}
        printing = (status.get("job") or {}).get("filename")
        if isinstance(printing, str):
            protected.add(_norm(printing))
        candidates = sorted((f for f in files if _norm(f["path"]) not in protected), key=lambda f: f["modified"])
        victims = []
        for f in candidates:
            if total + nbytes <= limit:
                break
            victims.append(f)
            total -= f["size"]
        if total + nbytes > limit:
            raise _Fail(D_QUOTA, "not enough room under max_remote_storage_mb")
        for f in victims:
            _log("quota: deleting %s" % f["path"])
            self.moonraker.delete_file(f["path"])

    def _remote_files(self):
        """list_files("remote"), keeping only well-formed entries that are really under remote/."""
        out = []
        for f in self.moonraker.list_files(REMOTE_DIR) or ():
            if not isinstance(f, dict):
                continue
            path, size, modified = f.get("path"), f.get("size"), f.get("modified")
            if not isinstance(path, str) or not _norm(path).startswith(REMOTE_DIR + "/") or ".." in path.split("/"):
                continue
            if not _is_int(size) or size < 0:
                continue
            if not isinstance(modified, (int, float)) or isinstance(modified, bool):
                modified = 0.0
            out.append({"path": _norm(path), "size": size, "modified": modified})
        return out

    def _free_name(self, filename):
        """Step 9: filename, or filename with -1..-99 before the extension, that is not taken in remote/."""
        taken = set(f["path"] for f in self._remote_files())
        stem, ext = os.path.splitext(filename)
        is_3mf = ext.lower() == ".3mf"
        for i in range(MAX_SUFFIX + 1):
            suffix = "" if i == 0 else "-%d" % i
            cand_stem = stem[:MAX_NAME - len(ext) - len(suffix)] + suffix
            cand = cand_stem + ext
            names = [cand]
            if is_3mf:      # OpenCreator converts the upload to .ufp; don't clobber an existing one
                names.append(cand_stem + ".ufp")
            if not any("%s/%s" % (REMOTE_DIR, n) in taken for n in names):
                return cand
        raise _Fail(D_QUOTA, "no free filename")

    def _do_action(self, action, path, result):
        """Step 10."""
        if action == "queue":
            self.moonraker.queue_add([path])
        elif action == "print":
            snap = self.snapshot()
            idle = True
            try:
                self.start_gate(snap)
            except CommandError as e:
                if e.code != E_BUSY:
                    raise
                idle = False
            status = getattr(snap, "status", None) or {}
            if idle and status.get("state") in IDLE_STATES:
                self.moonraker.start_print(path)
            else:
                self.moonraker.queue_add([path])
                result["queued_instead"] = True

    # -- temp files -----------------------------------------------------------
    def _ensure_tmp_dir(self):
        os.makedirs(self.cfg.tmp_dir, mode=0o700, exist_ok=True)
        os.chmod(self.cfg.tmp_dir, 0o700)

    def _tmp_free_bytes(self):
        st = os.statvfs(self.cfg.tmp_dir)
        return st.f_bavail * st.f_frsize

    def _clean_stale(self):
        for name in os.listdir(self.cfg.tmp_dir):
            if name.startswith(TMP_PREFIX) and name.endswith(TMP_SUFFIX):
                path = os.path.join(self.cfg.tmp_dir, name)
                if os.path.isfile(path) and not os.path.islink(path):
                    self._remove(path)

    @staticmethod
    def _remove(path):
        try:
            os.remove(path)
        except FileNotFoundError:
            pass
        except OSError as e:
            _log("removing temp file failed: %s" % e.strerror)

    @staticmethod
    def _log_traceback(url):
        text = traceback.format_exc()
        try:
            parts = urlsplit(url)
            for secret in (url, parts.query, parts.fragment):
                if secret:
                    text = text.replace(secret, "<redacted>")
        except ValueError:
            pass
        _log("unexpected error for %s:\n%s" % (netpolicy.redact(url), text.rstrip()))


def _norm(path):
    return path.lstrip("/")


def _clean(text, limit):
    return _PRINTABLE_RE.sub("?", str(text))[:limit]


# ssl.SSLError (including certificate verification failures) and socket.timeout are OSErrors.
_TRANSPORT_ERRORS = (OSError, http.client.HTTPException)


def _transport_message(e):
    if isinstance(e, ssl.CertificateError):
        return "tls certificate verification failed"
    if isinstance(e, ssl.SSLError):
        return "tls error"
    if isinstance(e, socket.timeout):
        return "timed out"
    if isinstance(e, socket.gaierror):
        return "cannot resolve host"
    if isinstance(e, http.client.HTTPException):
        return "malformed response"
    return "network error"


def _write_fail(e):
    if e.errno in (errno.ENOSPC, errno.EDQUOT):
        return _Fail(D_NO_SPACE, "temp filesystem is full")
    return _Fail(E_INTERNAL, "cannot write temp file")
