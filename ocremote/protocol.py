"""Wire contract: envelopes, topics, error codes. Source of truth: opencreator-remote-hub/docs/PROTOCOL.md."""
import json
import time
import uuid

PROTOCOL_VERSION = 1
MAX_PAYLOAD = 64 * 1024

# Topic leaves (PROTOCOL.md section 2).
CONN, STATUS, EVENT, CMD, RESP = "conn", "status", "event", "cmd", "resp"

# Command types (section 5).
COMMANDS = (
    "ping", "status.refresh", "print.pause", "print.resume", "print.cancel", "print.start",
    "files.list", "queue.list", "queue.add", "queue.remove", "queue.start", "queue.pause",
    "temp.set", "job.download", "gcode", "estop",
)

# Event types (section 4).
EV_PRINT_STARTED = "print.started"
EV_PRINT_FINISHED = "print.finished"
EV_DOWNLOAD_PROGRESS = "download.progress"
EV_DOWNLOAD_FINISHED = "download.finished"
EV_KLIPPY_STATE = "klippy.state"

# resp error codes (section 5.1).
E_STALE = "stale"
E_DUPLICATE = "duplicate"
E_BAD_REQUEST = "bad_request"
E_DISABLED = "disabled"
E_BUSY = "busy"
E_NOT_FOUND = "not_found"
E_UNSUPPORTED = "unsupported"
E_MOONRAKER = "moonraker"
E_INTERNAL = "internal"
E_RATE_LIMITED = "rate_limited"

# download.finished error codes (section 5.2).
D_EXPIRED = "expired"
D_BAD_RESPONSE = "bad_response"
D_BLOCKED = "blocked_destination"
D_TOO_LARGE = "too_large"
D_CHECKSUM = "checksum"
D_UNSAFE = "unsafe_gcode"
D_NOT_SLICED = "not_sliced"   # a .3mf with no plate G-code (a model/project file, not a sliced print)
D_QUOTA = "quota"
D_NO_SPACE = "no_space"

STALE_WINDOW_S = 300


class CommandError(Exception):
    """Raised by handlers; becomes a resp with ok=false."""

    def __init__(self, code, message=""):
        Exception.__init__(self, "%s: %s" % (code, message))
        self.code = code
        self.message = message[:500]


def topic(prefix, device_id, leaf):
    return "%s/d/%s/%s" % (prefix.rstrip("/"), device_id, leaf)


def now_ms():
    return int(time.time() * 1000)


def envelope(type_, data, ts_ms=None):
    """A message dict. ts_ms should be hub-corrected time when the caller has it."""
    return {"v": PROTOCOL_VERSION, "id": uuid.uuid4().hex, "ts": now_ms() if ts_ms is None else int(ts_ms),
            "type": type_, "data": data}


def encode(msg):
    return json.dumps(msg, separators=(",", ":"), allow_nan=False).encode("utf-8")


def decode(payload):
    """Parse a cmd payload. Raises CommandError(E_BAD_REQUEST) on anything malformed."""
    if len(payload) > MAX_PAYLOAD:
        raise CommandError(E_BAD_REQUEST, "payload too large")
    try:
        msg = json.loads(payload.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        raise CommandError(E_BAD_REQUEST, "not JSON")
    if not isinstance(msg, dict) or not isinstance(msg.get("id"), str) or not 1 <= len(msg["id"]) <= 64 \
            or not isinstance(msg.get("type"), str) or not isinstance(msg.get("ts"), int) \
            or not isinstance(msg.get("data", {}), dict):
        raise CommandError(E_BAD_REQUEST, "bad envelope")
    msg.setdefault("data", {})
    return msg


def resp_ok(req_id, result=None, ts_ms=None):
    return envelope("resp", {"req_id": req_id, "ok": True, "result": result or {}}, ts_ms)


def resp_err(req_id, code, message="", ts_ms=None):
    return envelope("resp", {"req_id": req_id, "ok": False, "error": {"code": code, "message": message[:500]}}, ts_ms)
