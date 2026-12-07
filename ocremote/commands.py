"""Command dispatcher (PROTOCOL.md section 5): envelope checks, freshness, dedupe, rate limit, handlers."""
import collections
import logging
import threading
import time

from ocremote import safety
from ocremote.moonraker import MoonrakerError
from ocremote.protocol import (
    COMMANDS, CommandError, STALE_WINDOW_S, decode, resp_err, resp_ok,
    E_BAD_REQUEST, E_BUSY, E_DISABLED, E_INTERNAL, E_MOONRAKER, E_NOT_FOUND, E_RATE_LIMITED, E_STALE,
    E_UNSUPPORTED,
)
from ocremote.status import is_printing

log = logging.getLogger("ocremote.commands")

DEDUPE_SIZE = 1000
RATE_LIMIT = 5            # commands per rolling second
MAX_FILENAME = 255
MAX_LIST = 50
MAX_SCRIPT = 1000
IDLE_STATES = ("standby", "complete", "cancelled")


def _is_str_list(v):
    return isinstance(v, list) and 1 <= len(v) <= MAX_LIST and all(isinstance(x, str) for x in v)


def _check_filename(name):
    if not isinstance(name, str) or not 1 <= len(name) <= MAX_FILENAME or "\x00" in name:
        raise CommandError(E_BAD_REQUEST, "invalid filename")
    if name.startswith("/") or name.startswith("\\"):
        raise CommandError(E_BAD_REQUEST, "invalid filename")
    if ".." in name.replace("\\", "/").split("/"):
        raise CommandError(E_BAD_REQUEST, "invalid filename")
    return name


def _is_number(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool)


class Dispatcher(object):
    def __init__(self, cfg, moonraker, downloader, snapshot, publish_resp, hub_now, request_status,
                 clock=time.monotonic):
        """snapshot() -> status.Snapshot; publish_resp(msg_dict); hub_now() -> hub-corrected unix seconds;
        request_status() asks the poller to publish status now."""
        self.cfg = cfg
        self.moonraker = moonraker
        self.downloader = downloader
        self.snapshot = snapshot
        self.publish_resp = publish_resp
        self.hub_now = hub_now
        self.request_status = request_status
        self._clock = clock
        self._lock = threading.Lock()
        self._seen = collections.OrderedDict()   # command id -> response message sent
        self._recent = collections.deque()       # clock() of recently accepted-for-processing commands
        self._last_limited = None                # clock() of the last rate_limited reply
        self._heat = {}                          # heater -> monotonic deadline

    # -- entry point ------------------------------------------------------------------------

    def handle(self, payload, retained=False):
        """Called from the MQTT thread for each cmd message. Never raises."""
        try:
            self._handle(payload, retained)
        except Exception:
            log.exception("command handling failed")

    def _ts(self):
        return int(self.hub_now() * 1000)

    def _handle(self, payload, retained):
        if retained:
            return
        try:
            msg = decode(payload)
        except CommandError as e:
            req_id = self._salvage_id(payload)
            if req_id is None:
                log.warning("dropping unparseable command")
                return
            self._publish(resp_err(req_id, e.code, e.message, self._ts()))
            return
        req_id = msg["id"]

        now = self._clock()
        with self._lock:
            while self._recent and now - self._recent[0] >= 1.0:
                self._recent.popleft()
            limited = len(self._recent) >= RATE_LIMIT
            if limited:
                send_limited = self._last_limited is None or now - self._last_limited >= 1.0
                if send_limited:
                    self._last_limited = now
            else:
                self._recent.append(now)
            dup = None if limited else self._seen.get(req_id)
        if limited:
            if send_limited:
                self._publish(resp_err(req_id, E_RATE_LIMITED, "too many commands", self._ts()))
            return
        if dup is not None:
            self._publish(dup, store=False)
            return

        try:
            result = self._process(msg)
            out = resp_ok(req_id, result, self._ts())
        except CommandError as e:
            out = resp_err(req_id, e.code, e.message, self._ts())
        except MoonrakerError as e:
            out = resp_err(req_id, E_MOONRAKER, getattr(e, "message", None) or str(e), self._ts())
        except safety.UnsafeGcode as e:
            out = resp_err(req_id, E_BAD_REQUEST,
                           "unsafe gcode: line %d: %s (%s)" % (e.line_no, e.command, e.reason), self._ts())
        except Exception:
            log.exception("unexpected error handling command %s", msg.get("type"))
            out = resp_err(req_id, E_INTERNAL, "internal error", self._ts())
        self._publish(out)

    @staticmethod
    def _salvage_id(payload):
        """The id of a malformed command if it is still readable, else None."""
        import json
        try:
            obj = json.loads(payload.decode("utf-8"))
        except Exception:
            return None
        if isinstance(obj, dict) and isinstance(obj.get("id"), str) and 1 <= len(obj["id"]) <= 64:
            return obj["id"]
        return None

    def _publish(self, out, store=True):
        if store:
            with self._lock:
                self._seen[out["data"]["req_id"]] = out
                while len(self._seen) > DEDUPE_SIZE:
                    self._seen.popitem(last=False)
        try:
            self.publish_resp(out)
        except Exception:
            log.exception("publishing resp failed")

    # -- checks and dispatch ----------------------------------------------------------------

    def _process(self, msg):
        typ = msg["type"]
        if msg.get("v") != 1:
            raise CommandError(E_UNSUPPORTED, "unsupported protocol version")
        if typ not in COMMANDS:
            raise CommandError(E_UNSUPPORTED, "unknown command type")
        if typ != "estop" and abs(self.hub_now() * 1000 - msg["ts"]) > STALE_WINDOW_S * 1000:
            raise CommandError(E_STALE, "command is stale")
        data = msg["data"]
        handler = getattr(self, "_cmd_" + typ.replace(".", "_"))
        return handler(msg, data) or {}

    def start_gate(self, snap):
        """Raise CommandError(E_BUSY, "door open") when snap.door_open is True. Used for print-starting commands."""
        if snap.door_open is True:
            raise CommandError(E_BUSY, "door open")

    # -- handlers ---------------------------------------------------------------------------

    def _cmd_ping(self, msg, data):
        return {"pong": True}

    def _cmd_status_refresh(self, msg, data):
        self.request_status()
        return {}

    def _cmd_print_pause(self, msg, data):
        self.moonraker.pause()

    def _cmd_print_resume(self, msg, data):
        self.moonraker.resume()

    def _cmd_print_cancel(self, msg, data):
        self.moonraker.cancel()

    def _cmd_print_start(self, msg, data):
        name = _check_filename(data.get("filename"))
        if not self.cfg.allow_remote_print:
            raise CommandError(E_DISABLED, "remote print is disabled")
        snap = self.snapshot()
        self.start_gate(snap)
        if snap.status.get("state") not in IDLE_STATES:
            raise CommandError(E_BUSY, "printer is %s" % snap.status.get("state"))
        if not self.moonraker.file_exists(name):
            raise CommandError(E_NOT_FOUND, "file not found")
        self.moonraker.start_print(name)

    def _cmd_files_list(self, msg, data):
        path = data.get("path", "")
        if path not in ("", "remote") or not isinstance(path, str):
            raise CommandError(E_BAD_REQUEST, "path must be '' or 'remote'")
        return {"files": self.moonraker.list_files(path)}

    def _cmd_queue_list(self, msg, data):
        return self.moonraker.queue_status()

    def _cmd_queue_add(self, msg, data):
        names = data.get("filenames")
        if not _is_str_list(names):
            raise CommandError(E_BAD_REQUEST, "filenames must be a list of 1..%d strings" % MAX_LIST)
        for n in names:
            _check_filename(n)
        for n in names:
            if not self.moonraker.file_exists(n):
                raise CommandError(E_NOT_FOUND, "file not found")
        self.moonraker.queue_add(names)

    def _cmd_queue_remove(self, msg, data):
        ids = data.get("job_ids")
        if not _is_str_list(ids):
            raise CommandError(E_BAD_REQUEST, "job_ids must be a list of 1..%d strings" % MAX_LIST)
        self.moonraker.queue_remove(ids)

    def _cmd_queue_start(self, msg, data):
        self.start_gate(self.snapshot())
        self.moonraker.queue_start()

    def _cmd_queue_pause(self, msg, data):
        self.moonraker.queue_pause()

    def _cmd_temp_set(self, msg, data):
        heater, target = data.get("heater"), data.get("target")
        if not isinstance(heater, str) or not _is_number(target):
            raise CommandError(E_BAD_REQUEST, "heater must be a string and target a number")
        snap = self.snapshot()
        heater, target = safety.validate_temp(heater, target, snap.object_list, self.cfg)
        if target > 0:
            self.start_gate(snap)
        self.moonraker.gcode("SET_HEATER_TEMPERATURE HEATER=%s TARGET=%.1f" % (heater, target))
        with self._lock:
            if target > 0 and not is_printing(snap.status):
                self._heat[heater] = self._clock() + self.cfg.remote_heat_timeout_min * 60.0
            elif target <= 0:
                self._heat.pop(heater, None)

    def _cmd_job_download(self, msg, data):
        return self.downloader.start(msg["id"], data)

    def _cmd_gcode(self, msg, data):
        script = data.get("script")
        if not isinstance(script, str) or not 1 <= len(script) <= MAX_SCRIPT:
            raise CommandError(E_BAD_REQUEST, "script must be a string of 1..%d chars" % MAX_SCRIPT)
        if not self.cfg.allow_gcode:
            raise CommandError(E_DISABLED, "gcode command is disabled")
        safety.scan_text(script, self.cfg)
        self.moonraker.gcode(script)

    def _cmd_estop(self, msg, data):
        self.moonraker.emergency_stop()

    # -- timers -----------------------------------------------------------------------------

    def tick(self):
        """Called about once a second by the agent: expires remote-heat timers (5.3)."""
        now = self._clock()
        with self._lock:
            expired = [h for h, t in self._heat.items() if t <= now]
            for h in expired:
                del self._heat[h]
        if not expired:
            return
        try:
            printing = is_printing(self.snapshot().status)
        except Exception:
            log.exception("snapshot failed in tick; will retry")
            with self._lock:
                for h in expired:
                    self._heat.setdefault(h, now)
            return
        if printing:
            return
        for h in expired:
            try:
                self.moonraker.gcode("SET_HEATER_TEMPERATURE HEATER=%s TARGET=0.0" % h)
                log.info("remote heat timeout: %s set to 0", h)
            except Exception:
                log.exception("remote heat timeout failed for %s", h)

    def close(self):
        with self._lock:
            self._heat.clear()
