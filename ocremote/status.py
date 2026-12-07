"""Status snapshot (PROTOCOL.md section 3) and event detection (section 4). Pure; no I/O."""

import re

_EXTRUDER_RE = re.compile(r"^extruder\d*$")
_STATES = ("standby", "printing", "paused", "complete", "cancelled", "error")
_RESULTS = ("complete", "cancelled", "error")


class Snapshot(object):
    """What the poller last saw. Shared read-only with the command dispatcher."""

    def __init__(self, status=None, raw=None, object_list=None, door_open=None):
        self.status = status or {}            # section 3 data dict
        self.raw = raw or {}                  # {object name: fields} from the last query
        self.object_list = object_list or []  # Klipper object names
        self.door_open = door_open            # True/False, or None when no door_sensor


def query_spec(object_list, door_sensor=""):
    """{object: fields|None} to query: webhooks, print_stats, virtual_sdcard, display_status, every
    extruder*, heater_bed, heater_generic *, temperature_sensor *, fan, and door_sensor if set and present."""
    spec = {
        "webhooks": ["state", "state_message"],
        "print_stats": ["state", "filename", "print_duration", "total_duration", "message", "info"],
        "virtual_sdcard": ["progress"],
        "display_status": ["progress"],
        "fan": ["speed"],
    }
    for name in object_list:
        if _EXTRUDER_RE.match(name) or name == "heater_bed" or name.startswith("heater_generic "):
            spec[name] = ["temperature", "target"]
        elif name.startswith("temperature_sensor "):
            spec[name] = ["temperature"]
    if door_sensor and door_sensor in object_list:
        spec[door_sensor] = None
    return spec


def _num(v, default=0.0):
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return default
    return float(v)


def _is_int(v):
    return isinstance(v, int) and not isinstance(v, bool)


def build_status(raw, queue, free_mb, agent_version, uptime_s, klippy_state):
    """Section 3 status dict from a query result. `queue` is Moonraker.queue_status()."""
    raw = raw or {}
    ps = raw.get("print_stats") or {}
    webhooks = raw.get("webhooks") or {}
    filename = ps.get("filename") or ""

    if klippy_state != "ready":
        state = "offline_klippy"
        klippy = klippy_state or "disconnected"
        message = webhooks.get("state_message") or ps.get("message") or ""
    else:
        klippy = "ready"
        ps_state = ps.get("state")
        state = ps_state if ps_state in _STATES else ("error" if ps_state else "standby")
        message = ps.get("message") or ""

    job = None
    if not (state in ("standby", "offline_klippy") and not filename):
        display = raw.get("display_status") or {}
        sdcard = raw.get("virtual_sdcard") or {}
        progress = display.get("progress")
        if progress is None:
            progress = sdcard.get("progress")
        progress = min(1.0, max(0.0, _num(progress)))
        duration = _num(ps.get("print_duration"))
        eta = None
        if progress > 0.01:
            eta = max(0, int(round(duration / progress - duration)))
        info = ps.get("info") or {}
        layer = None
        if isinstance(info, dict) and _is_int(info.get("current_layer")) and _is_int(info.get("total_layer")):
            layer = {"current": info["current_layer"], "total": info["total_layer"]}
        job = {
            "filename": filename,
            "progress": round(progress, 4),
            "print_duration_s": round(duration, 1),
            "total_duration_s": round(_num(ps.get("total_duration")), 1),
            "eta_s": eta,
            "layer": layer,
        }

    temps = {}
    for name, fields in raw.items():
        if not isinstance(fields, dict) or not isinstance(fields.get("temperature"), (int, float)):
            continue
        if _EXTRUDER_RE.match(name) or name == "heater_bed" or name.startswith("heater_generic "):
            temps[name] = {"actual": round(_num(fields["temperature"]), 1),
                           "target": round(_num(fields.get("target")), 1)}
        elif name.startswith("temperature_sensor "):
            temps[name] = {"actual": round(_num(fields["temperature"]), 1)}

    fans = {}
    fan = raw.get("fan")
    if isinstance(fan, dict) and isinstance(fan.get("speed"), (int, float)):
        fans["fan"] = round(_num(fan["speed"]), 3)

    queue = queue or {}
    return {
        "state": state,
        "message": str(message)[:200],
        "klippy": klippy,
        "job": job,
        "temps": temps,
        "fans": fans,
        "queue": {"state": queue.get("state") or "ready", "jobs": list(queue.get("jobs") or [])},
        "storage": {"free_mb": free_mb},
        "agent": {"version": agent_version, "uptime_s": uptime_s},
    }


def door_is_open(raw, door_sensor):
    """None when door_sensor is empty or absent from raw. Otherwise True when the door is open:
    `filament_switch_sensor x` / `filament_motion_sensor x` -> open when filament_detected is False
    (switch closed = door closed); `gcode_button x` -> open when state == "RELEASED";
    any other object type -> None."""
    if not door_sensor or door_sensor not in (raw or {}):
        return None
    fields = raw[door_sensor] or {}
    kind = door_sensor.split(" ", 1)[0]
    if kind in ("filament_switch_sensor", "filament_motion_sensor"):
        detected = fields.get("filament_detected")
        return (not detected) if isinstance(detected, bool) else None
    if kind == "gcode_button":
        st = fields.get("state")
        return (str(st).upper() == "RELEASED") if st is not None else None
    return None


def is_printing(status):
    """True when state is printing or paused."""
    return status.get("state") in ("printing", "paused")


class EventTracker(object):
    """Feed successive status dicts; get back the section 4 events they imply."""

    def __init__(self):
        self._last = None        # last status that was not offline_klippy (print tracking)
        self._klippy = None
        self._seen = False

    def feed(self, status):
        """-> list of (type, data) for print.started / print.finished / klippy.state transitions."""
        events = []
        klippy = status.get("klippy")
        if self._seen and klippy != self._klippy and klippy is not None:
            events.append(("klippy.state", {"klippy": klippy}))
        self._seen = True
        self._klippy = klippy

        # A Klippy outage is not a print transition; compare against the last live status.
        if status.get("state") == "offline_klippy" and self._last is not None:
            return events
        prev, self._last = self._last, status
        if prev is None:
            return events

        state = status.get("state")
        job = status.get("job") or {}
        prev_job = prev.get("job") or {}
        if state == "printing" and not is_printing(prev):
            events.append(("print.started", {"filename": job.get("filename", "")}))
        elif is_printing(prev):
            result = None
            if state in _RESULTS:
                result = state
            elif state == "standby" and job.get("filename", "") != prev_job.get("filename", ""):
                result = "cancelled"  # went idle without a terminal state: treat as aborted
            if result:
                src = job or prev_job
                events.append(("print.finished", {
                    "filename": src.get("filename", ""),
                    "result": result,
                    "print_duration_s": src.get("print_duration_s", 0.0),
                    "message": status.get("message", ""),
                }))
        return events
