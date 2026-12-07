"""remote.conf (PROTOCOL.md section 7) and credentials.json."""
import configparser
import json
import os

from ocremote import BUNDLED_CA

SYSTEM_CA = ("/opt/etc/ssl/certs/ca-certificates.crt", "/etc/ssl/certs/ca-certificates.crt")


class Config(object):
    """Parsed [remote] section. Attribute names match the keys in remote.conf."""

    enabled = False
    hub_url = ""
    mqtt_url = ""
    ca_file = ""
    allow_gcode = False
    allow_remote_print = True
    allow_remote_download = True
    allow_insecure_http = False
    download_allow_hosts = ()   # tuple of lowercase hostnames
    max_download_mb = 512
    max_remote_storage_mb = 2048
    max_extruder_temp = 300.0
    max_bed_temp = 120.0
    max_chamber_temp = 70.0
    remote_heat_timeout_min = 30
    door_sensor = ""            # Klipper object name, "" = no door check
    blocked_gcode = ()          # tuple of uppercase command words

    # Not in remote.conf: filled from the environment the plugin manager gives us.
    config_dir = ""             # OC_CONFIG_DIR
    data_dir = ""               # OC_PLUGIN_DATA
    moonraker_url = "http://127.0.0.1:7125"  # OC_MOONRAKER_URL

    @property
    def path(self):
        return os.path.join(self.config_dir, "remote.conf")

    @property
    def credentials_path(self):
        return os.path.join(self.data_dir, "credentials.json")

    @property
    def tmp_dir(self):
        return os.path.join(self.data_dir, "tmp")

    def ca_bundle(self):
        """The CA bundle to verify TLS with: ca_file, else a system bundle, else the shipped one."""
        if self.ca_file:
            return self.ca_file
        for path in SYSTEM_CA:
            if os.path.isfile(path):
                return path
        return BUNDLED_CA


_BOOL = ("enabled", "allow_gcode", "allow_remote_print", "allow_remote_download", "allow_insecure_http")
_INT = ("max_download_mb", "max_remote_storage_mb", "remote_heat_timeout_min")
_FLOAT = ("max_extruder_temp", "max_bed_temp", "max_chamber_temp")
_STR = ("hub_url", "mqtt_url", "ca_file", "door_sensor")


class ConfigError(Exception):
    pass


def load(env=None):
    """Read remote.conf from $OC_CONFIG_DIR. A missing file gives the defaults (enabled=False)."""
    env = os.environ if env is None else env
    c = Config()
    c.config_dir = env.get("OC_CONFIG_DIR", "/usr/data/opencreator/klipper/config")
    c.data_dir = env.get("OC_PLUGIN_DATA", "/usr/data/opencreator/plugins/.data/remote")
    c.moonraker_url = (env.get("OC_MOONRAKER_URL") or c.moonraker_url).rstrip("/")
    cp = configparser.ConfigParser(inline_comment_prefixes=(";", "#"))
    try:
        with open(c.path) as f:
            cp.read_file(f)
    except FileNotFoundError:
        return c
    except configparser.Error as e:
        raise ConfigError("remote.conf: %s" % e)
    if not cp.has_section("remote"):
        return c
    s = cp["remote"]
    try:
        for k in _BOOL:
            if s.get(k, "").strip():
                setattr(c, k, s.getboolean(k))
        for k in _INT:
            if s.get(k, "").strip():
                setattr(c, k, s.getint(k))
        for k in _FLOAT:
            if s.get(k, "").strip():
                setattr(c, k, s.getfloat(k))
    except ValueError as e:
        raise ConfigError("remote.conf: %s" % e)
    for k in _STR:
        setattr(c, k, s.get(k, "").strip())
    c.hub_url = c.hub_url.rstrip("/")
    c.download_allow_hosts = tuple(h.strip().lower() for h in s.get("download_allow_hosts", "").split(",") if h.strip())
    c.blocked_gcode = tuple(g.strip().upper() for g in s.get("blocked_gcode", "").split(",") if g.strip())
    return c


def set_keys(path, values):
    """Set keys in the [remote] section of remote.conf in place, keeping comments and other lines.
    Used by `oc-remote pair` (enabled, hub_url)."""
    try:
        with open(path) as f:
            lines = f.read().splitlines()
    except FileNotFoundError:
        lines = ["[remote]"]
    pending = dict(values)
    out, in_remote = [], False
    for line in lines:
        stripped = line.strip()
        if stripped.startswith("["):
            if in_remote:
                out.extend("%s: %s" % kv for kv in pending.items())
                pending = {}
            in_remote = stripped == "[remote]"
        elif in_remote and stripped and not stripped.startswith(("#", ";")):
            key = stripped.split(":", 1)[0].split("=", 1)[0].strip()
            if key in pending:
                line = "%s: %s" % (key, pending.pop(key))
        out.append(line)
    if pending:
        if not any(l.strip() == "[remote]" for l in out):
            out.append("[remote]")
        out.extend("%s: %s" % kv for kv in pending.items())
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        f.write("\n".join(out) + "\n")
    os.replace(tmp, path)


def load_credentials(c):
    """The pair response dict, or None when unpaired."""
    try:
        with open(c.credentials_path) as f:
            d = json.load(f)
    except (FileNotFoundError, ValueError):
        return None
    if not isinstance(d, dict) or not d.get("device_id") or not d.get("device_secret"):
        return None
    return d


def save_credentials(c, data):
    os.makedirs(c.data_dir, exist_ok=True)
    tmp = c.credentials_path + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(data, f)
    os.chmod(tmp, 0o600)
    os.replace(tmp, c.credentials_path)


def delete_credentials(c):
    try:
        os.remove(c.credentials_path)
    except FileNotFoundError:
        pass
