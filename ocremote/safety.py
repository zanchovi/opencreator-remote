"""Local safety policy (PROTOCOL.md 5.2 step 2/6/7, 5.3, 5.4). Pure functions, no I/O except reading the given file."""
import io
import math
import os
import re
import zipfile
import zlib
from fnmatch import fnmatchcase

from ocremote.protocol import CommandError, E_BAD_REQUEST  # noqa: F401

ALLOWED_EXT = (".gcode", ".gco", ".g", ".3mf")
HEATER_RE = re.compile(r"^[a-z0-9_ ]{1,40}$")
ALWAYS_BLOCKED = ("RUN_SHELL_COMMAND", "SAVE_CONFIG", "FIRMWARE_RESTART", "RESTART", "SET_KINEMATIC_POSITION",
                  "SAVE_VARIABLE", "SET_GCODE_VARIABLE")
MAX_LINE = 4096
# Macros known to reach a shell on OpenCreator, blocked even before Klipper's config has been read.
STATIC_BLOCKED_MACROS = ("OC_UPDATE",)

_dynamic_blocked = frozenset(STATIC_BLOCKED_MACROS)
_MACRO_WORD = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


def shell_macros(settings):
    """Names (upper case) of gcode macros that reach RUN_SHELL_COMMAND, directly or through other macros.
    `settings` is Klipper's configfile.settings ({"gcode_macro name": {"gcode": "..."}, ...}). Any word in a
    macro body that names a shell-reaching macro taints it (a deliberate over-approximation)."""
    bodies = {}
    for section, opts in (settings or {}).items():
        if isinstance(section, str) and section.lower().startswith("gcode_macro ") and isinstance(opts, dict):
            name = section[len("gcode_macro "):].strip().upper()
            words = set(w.upper() for w in _MACRO_WORD.findall(str(opts.get("gcode", ""))))
            bodies[name] = words
    tainted = set(n for n, words in bodies.items() if "RUN_SHELL_COMMAND" in words)
    changed = True
    while changed:
        changed = False
        for n, words in bodies.items():
            if n not in tainted and words & tainted:
                tainted.add(n)
                changed = True
    return tainted


def set_dynamic_blocked(names):
    """Replace the set of macro names blocked on top of ALWAYS_BLOCKED (called by the agent when Klipper is ready)."""
    global _dynamic_blocked
    _dynamic_blocked = frozenset(set(n.upper() for n in names) | set(STATIC_BLOCKED_MACROS))


class UnsafeGcode(Exception):
    def __init__(self, line_no, command, reason):
        Exception.__init__(self, "line %d: %s (%s)" % (line_no, command, reason))
        self.line_no = line_no
        self.command = command
        self.reason = reason


_NAME_OK = re.compile(r"[A-Za-z0-9._ -]+")
_EXTRUDER_RE = re.compile(r"extruder[0-9]*")
_LINE_SPLIT = re.compile(r"[\r\n]")
_LETTER_CMD = re.compile(r"([GMTgmt])0*([0-9]+)")
_LINENO = re.compile(r"N[0-9]+\s+", re.I)
_NUM = r"[-+]?(?:[0-9_]+\.?[0-9_]*|\.[0-9_]+)(?:E[-+]?[0-9_]+)?|[-+]?(?:NAN|INF(?:INITY)?)"
_PARAM = re.compile(r"([A-Z])\s*=?\s*(" + _NUM + ")")
_KV = re.compile(r"([A-Za-z_]+)\s*=\s*(\"[^\"]*\"|'[^']*'|\S+)")
# command -> (cfg attribute, parameter letters to check)
_HEAT_CMDS = {
    "M104": ("max_extruder_temp", "S"), "M109": ("max_extruder_temp", "SR"),
    "M140": ("max_bed_temp", "S"), "M190": ("max_bed_temp", "SR"),
    "M141": ("max_chamber_temp", "S"), "M191": ("max_chamber_temp", "SR"),
}
_KIND_ATTR = {"extruder": "max_extruder_temp", "bed": "max_bed_temp", "chamber": "max_chamber_temp"}


def sanitize_filename(name):
    """Basename only, [A-Za-z0-9._ -], one of ALLOWED_EXT (case-insensitive), 1..120 chars,
    not starting with '.' or ' '. Returns the clean name; raises ValueError."""
    if not isinstance(name, str):
        raise ValueError("filename must be a string")
    base = os.path.basename(name.replace("\\", "/")).rstrip(" ")
    if not base or len(base) > 120:
        raise ValueError("bad filename length")
    if base[0] in ". ":
        raise ValueError("filename must not start with '.' or space")
    if not _NAME_OK.fullmatch(base):
        raise ValueError("filename has disallowed characters")
    if not base.lower().endswith(ALLOWED_EXT):
        raise ValueError("file type not allowed")
    return base


def heater_kind(name):
    """'extruder' for extruder*, 'bed' for heater_bed, 'chamber' for 'heater_generic <x>', else None."""
    if not isinstance(name, str):
        return None
    if _EXTRUDER_RE.fullmatch(name):
        return "extruder"
    if name == "heater_bed":
        return "bed"
    if name.startswith("heater_generic ") and name[len("heater_generic "):].strip():
        return "chamber"
    return None


def heater_max(name, cfg):
    """Max target for a heater name per cfg, or None if remote control of it isn't allowed."""
    kind = heater_kind(name)
    if kind is None:
        return None
    return getattr(cfg, _KIND_ATTR[kind])


def validate_temp(heater, target, object_list, cfg):
    """temp.set validation (5.3). Returns (heater, float target). Raises CommandError(E_BAD_REQUEST)."""
    if not isinstance(heater, str) or not HEATER_RE.fullmatch(heater):
        raise CommandError(E_BAD_REQUEST, "invalid heater name")
    if heater not in object_list:
        raise CommandError(E_BAD_REQUEST, "unknown heater: %s" % heater)
    limit = heater_max(heater, cfg)
    if limit is None:
        raise CommandError(E_BAD_REQUEST, "heater not allowed for remote control: %s" % heater)
    if isinstance(target, bool) or not isinstance(target, (int, float)):
        raise CommandError(E_BAD_REQUEST, "target must be a number")
    try:
        t = float(target)
    except OverflowError:
        raise CommandError(E_BAD_REQUEST, "target out of range")
    if not math.isfinite(t):
        raise CommandError(E_BAD_REQUEST, "target must be finite")
    if t < 0:
        raise CommandError(E_BAD_REQUEST, "target must be >= 0")
    if t > limit:
        raise CommandError(E_BAD_REQUEST, "target %.1f exceeds the maximum %.1f for %s" % (t, limit, heater))
    return heater, t


def _num(text, line_no, cmd):
    try:
        v = float(text.replace("_", ""))
    except ValueError:
        raise UnsafeGcode(line_no, cmd, "unparseable number")
    if not math.isfinite(v):
        raise UnsafeGcode(line_no, cmd, "non-finite temperature")
    return v


def _check_segment(seg, line_no, cfg, blocked):
    seg = seg.split(";", 1)[0].strip()
    if not seg:
        return
    m = _LINENO.match(seg)
    if m:
        seg = seg[m.end():]
    m = _LETTER_CMD.match(seg)
    if m:
        cmd = m.group(1).upper() + str(int(m.group(2)))
        rest = seg[m.end():]
    else:
        parts = seg.split(None, 1)
        cmd = parts[0].upper()
        rest = parts[1] if len(parts) > 1 else ""
    shown = cmd[:64]
    if cmd in blocked:
        raise UnsafeGcode(line_no, shown, "blocked command")
    heat = _HEAT_CMDS.get(cmd)
    if heat is not None:
        limit = getattr(cfg, heat[0])
        for key, val in _PARAM.findall(rest.upper()):
            if key in heat[1] and _num(val, line_no, shown) > limit:
                raise UnsafeGcode(line_no, shown, "%s%s exceeds maximum %g" % (key, val, limit))
    elif cmd == "SET_HEATER_TEMPERATURE":
        heaters, targets = [], []
        for key, val in _KV.findall(rest):
            key = key.upper()
            if len(val) >= 2 and val[0] in "\"'" and val[-1] == val[0]:
                val = val[1:-1]
            if key == "HEATER":
                heaters.append(val.strip().lower())
            elif key == "TARGET":
                targets.append(val.strip())
        if not heaters:
            raise UnsafeGcode(line_no, shown, "missing HEATER")
        limit = None
        for h in heaters:
            kind = "chamber" if h == "heater_generic" else heater_kind(h)  # unquoted 'heater_generic <x>'
            if kind is None:
                raise UnsafeGcode(line_no, shown, "heater not allowed")
            lim = getattr(cfg, _KIND_ATTR[kind])
            limit = lim if limit is None else min(limit, lim)
        for t in targets:
            if _num(t, line_no, shown) > limit:
                raise UnsafeGcode(line_no, shown, "TARGET exceeds maximum %g" % limit)


def scan_lines(lines, cfg, start_line=1):
    """Scan an iterable of bytes lines (5.4). Raises UnsafeGcode on the first violation."""
    blocked = set(ALWAYS_BLOCKED)
    blocked.update(w.upper() for w in cfg.blocked_gcode)
    blocked.update(_dynamic_blocked)
    line_no = start_line - 1
    for raw in lines:
        line_no += 1
        if len(raw.rstrip(b"\r\n")) > MAX_LINE:
            raise UnsafeGcode(line_no, "", "line longer than %d bytes" % MAX_LINE)
        text = raw.decode("utf-8", errors="replace")
        # a bare CR may separate commands for some parsers: scan each piece
        for seg in _LINE_SPLIT.split(text):
            _check_segment(seg, line_no, cfg, blocked)


def _iter_lines(f):
    """Yield lines from a binary file object without ever buffering more than MAX_LINE+3 bytes.
    An over-long line comes back as an over-long chunk, which scan_lines rejects."""
    while True:
        chunk = f.readline(MAX_LINE + 3)
        if not chunk:
            return
        yield chunk


def scan_text(script, cfg):
    """Scan a gcode command string (the `gcode` command)."""
    scan_lines(script.encode("utf-8", errors="replace").split(b"\n"), cfg)


def scan_file(path, cfg):
    """Stream-scan a plain gcode file."""
    with open(path, "rb") as f:
        scan_lines(_iter_lines(f), cfg)


def _is_gcode_member(name):
    return fnmatchcase(name.replace("\\", "/").lstrip("/").lower(), "metadata/*.gcode")


def _gcode_members(zf):
    return [i for i in zf.infolist() if _is_gcode_member(i.filename)]


def threemf_gcode_size(path):
    """Total uncompressed size of Metadata/*.gcode members, from the central directory only.
    Raises ValueError if it isn't a valid zip or has no Metadata/*.gcode member."""
    try:
        with zipfile.ZipFile(path) as zf:
            members = _gcode_members(zf)
    except zipfile.BadZipFile as e:
        raise ValueError("not a valid 3mf/zip: %s" % e)
    if not members:
        raise ValueError("3mf has no Metadata/*.gcode")
    return sum(i.file_size for i in members)


def scan_3mf(path, cfg):
    """Stream-scan every Metadata/*.gcode member of a 3MF (zip), decompressing incrementally."""
    try:
        with zipfile.ZipFile(path) as zf:
            members = _gcode_members(zf)
            if not members:
                raise ValueError("3mf has no Metadata/*.gcode")
            for info in members:
                try:
                    with zf.open(info) as raw, io.BufferedReader(raw) as f:
                        scan_lines(_iter_lines(f), cfg)
                except UnsafeGcode as e:
                    raise UnsafeGcode(e.line_no, e.command, "%s in %s" % (e.reason, info.filename[:80]))
    except (zipfile.BadZipFile, zlib.error, EOFError, RuntimeError, NotImplementedError) as e:
        raise ValueError("unreadable 3mf: %s" % e)
