"""The printer agent daemon: `python -m ocremote.agent` (PROTOCOL.md 1.3, 1.4, 2, 3, 7).

Idle (no outbound connections at all) unless remote.conf has `enabled: true` and a hub_url. Without
credentials for that hub it pairs: opens a claim and shows its code on the printer until the user enters
it in the hub. Once paired: fetch a device token from the hub, hold one MQTT connection to the broker,
poll Moonraker for status, and hand commands to the Dispatcher. Every reconnect and backoff decision is ours
(paho runs with reconnect_on_failure=False), so token refresh and TLS errors are handled in one place.
Never logs a token, device secret or URL query string."""
import collections
import logging
import os
import queue
import re
import signal
import socket
import ssl
import sys
import threading
import time
import urllib.parse

import ocremote  # noqa: F401  (puts ocremote/vendor on sys.path)
from ocremote import VERSION, config, hubclient, protocol, safety, status
from ocremote.commands import Dispatcher
from ocremote.download import Downloader
from ocremote.hubclient import ClaimExpired, HubClient, HubError, Unauthorized
from ocremote.moonraker import Moonraker, MoonrakerError

import paho.mqtt.client as mqtt
from paho.mqtt.packettypes import PacketTypes
from paho.mqtt.properties import Properties

log = logging.getLogger("ocremote")

BACKOFF_MIN_S = 5.0
BACKOFF_MAX_S = 300.0
WATCH_INTERVAL_S = 30.0       # remote.conf / credentials stat interval while a session runs
IDLE_WATCH_INTERVAL_S = 3.0   # ... while idle or pairing, so a saved remote.conf shows a code within seconds
PAIR_BACKOFF_MAX_S = 60.0     # pairing: network errors back off 5 s doubling to 60 s
RATE_LIMITED_WAIT_S = 60.0    # pairing: wait after a 429
CLAIM_MIN_LIFE_S = 10.0
CLAIM_MAX_LIFE_S = 3600.0
# The hub answers polls of an attached claim until 5 min past its expiry: after the code expires we keep polling it
# (a user may have entered it in its last seconds) until the hub says it is gone, at most this long.
LAST_POLL_WINDOW_S = 240.0
CRASH_RETRY_S = 30.0
MIN_REFRESH_S = 30.0
REFRESH_FRACTION = 0.8
STABLE_LINK_S = 60.0          # a connection that lasted this long resets the reconnect backoff
POLL_PRINTING_S = 2.0
POLL_IDLE_S = 30.0
MIN_PUBLISH_GAP_S = 1.0
OBJECT_LIST_TTL_S = 60.0
DISK_FREE_TTL_S = 60.0
MACROS_TTL_S = 600.0
MACROS_RETRY_S = 60.0
CMD_QUEUE_SIZE = 100
EVENT_QUEUE_SIZE = 50
KEEPALIVE_S = 60
CONNECT_TIMEOUT_S = 20.0
# Headroom over MAX_PAYLOAD for the topic and properties in the PUBLISH packet.
MAX_PACKET_SIZE = protocol.MAX_PAYLOAD + 4096

# Session and Pairing results.
STOP, CHANGED, UNAUTHORIZED, PAIRED = "stop", "changed", "unauthorized", "paired"

_DEVICE_ID = re.compile(r"^[0-9a-z]{1,64}$")
_STARTED = time.monotonic()


# -- small pure pieces (unit tested) ---------------------------------------------------------------

class MqttUrl(collections.namedtuple("MqttUrl", "transport host port path tls")):
    def describe(self):
        scheme = {("tcp", True): "mqtts", ("tcp", False): "mqtt",
                  ("websockets", True): "wss", ("websockets", False): "ws"}[(self.transport, self.tls)]
        host = "[%s]" % self.host if ":" in self.host else self.host
        return "%s://%s:%d%s" % (scheme, host, self.port, self.path if self.transport == "websockets" else "")


_SCHEMES = {
    "mqtts": ("tcp", True, 8883),
    "wss": ("websockets", True, 443),
    "mqtt": ("tcp", False, 1883),
    "ws": ("websockets", False, 80),
}


def parse_mqtt_url(url, allow_insecure=False):
    """mqtts://host[:8883], wss://host[:443][/path] (default /mqtt); mqtt:// and ws:// only when
    allow_insecure. Raises ValueError (message safe to log) on anything else."""
    u = urllib.parse.urlsplit((url or "").strip())
    scheme = u.scheme.lower()
    if scheme not in _SCHEMES:
        raise ValueError("unsupported mqtt_url scheme %r (use mqtts:// or wss://)" % scheme[:16])
    transport, tls, default_port = _SCHEMES[scheme]
    if not tls and not allow_insecure:
        raise ValueError("%s:// is unencrypted; it needs allow_insecure_http: true" % scheme)
    if u.username is not None or u.password is not None:
        raise ValueError("mqtt_url must not contain credentials")
    if u.query or u.fragment:
        raise ValueError("mqtt_url must not contain a query or fragment")
    host = u.hostname
    if not host:
        raise ValueError("mqtt_url has no host")
    try:
        port = u.port or default_port
    except ValueError:
        raise ValueError("mqtt_url has a bad port")
    if transport == "websockets":
        path = u.path or "/mqtt"
    else:
        if u.path not in ("", "/"):
            raise ValueError("%s:// URLs take no path" % scheme)
        path = ""
    return MqttUrl(transport, host, port, path, tls)


class Backoff(object):
    """5 s doubling to 5 min."""

    def __init__(self, lo=BACKOFF_MIN_S, hi=BACKOFF_MAX_S):
        self.lo, self.hi = lo, hi
        self._next = lo

    def next(self):
        d = self._next
        self._next = min(d * 2, self.hi)
        return d

    def reset(self):
        self._next = self.lo


def refresh_delay(expires_in):
    """Seconds after a token fetch to fetch again: 80 % of expires_in, floored at 30 s so a bogus
    expires_in can't make us hammer the hub."""
    try:
        life = float(expires_in)
    except (TypeError, ValueError):
        life = 0.0
    return max(MIN_REFRESH_S, REFRESH_FRACTION * life)


def poll_interval(st):
    return POLL_PRINTING_S if status.is_printing(st or {}) else POLL_IDLE_S


def _stamp(path):
    try:
        st = os.stat(path)
    except OSError:
        return None
    return (st.st_mtime_ns, st.st_size, st.st_ino)


class FileWatcher(object):
    """Notices changes to remote.conf / credentials.json by polling their stat every `interval` s."""

    def __init__(self, paths, interval=WATCH_INTERVAL_S, clock=time.monotonic):
        self.paths = tuple(paths)
        self.interval = interval
        self._clock = clock
        self._base = self._stamps()
        self.next_check = clock() + interval

    def _stamps(self):
        return tuple(_stamp(p) for p in self.paths)

    def due_in(self):
        return max(0.0, self.next_check - self._clock())

    def set_interval(self, interval):
        """Check every `interval` s from now on; a shorter interval also brings the next check forward."""
        self.interval = interval
        self.next_check = min(self.next_check, self._clock() + interval)

    def changed(self, force=False):
        """True (once) when a file changed since the last time this returned True. Checks the disk
        only when the interval has passed, unless force."""
        if not force and self._clock() < self.next_check:
            return False
        self.next_check = self._clock() + self.interval
        cur = self._stamps()
        if cur != self._base:
            self._base = cur
            return True
        return False


def _paths(env):
    """A Config with only the directories set, usable even when remote.conf can't be parsed.
    The defaults match config.load()."""
    c = config.Config()
    c.config_dir = env.get("OC_CONFIG_DIR", "/usr/data/opencreator/klipper/config")
    c.data_dir = env.get("OC_PLUGIN_DATA", "/usr/data/opencreator/plugins/.data/remote")
    return c


def watch_paths(env):
    """remote.conf and credentials.json."""
    c = _paths(env)
    return (c.path, c.credentials_path)


# pair: reason is None and there are no usable credentials for hub_url, so run Pairing, not Session.
Gate = collections.namedtuple("Gate", "cfg creds hub reason pair")
Gate.__new__.__defaults__ = (False,)


def _creds_for(cfg, creds):
    """True if credentials.json is well formed and was issued by cfg.hub_url."""
    if creds is None:
        return False
    if not isinstance(creds.get("device_id"), str) or not _DEVICE_ID.match(creds["device_id"]) \
            or not isinstance(creds.get("device_secret"), str):
        log.warning("credentials.json is malformed; pairing again")
        return False
    paired_hub = creds.get("hub_url")
    if isinstance(paired_hub, str) and paired_hub.rstrip("/") and paired_hub.rstrip("/") != cfg.hub_url:
        # remote.conf is editable from the web UI; never send the device secret to a hub it wasn't issued by.
        log.warning("hub_url in remote.conf is not the hub this printer was paired with; pairing with the new hub")
        return False
    return True


def evaluate_gate(env):
    """Decide whether the agent may run. reason is None to run (Pairing if pair, else Session),
    else a one-line reason to idle."""
    try:
        cfg = config.load(env)
    except config.ConfigError as e:
        return Gate(None, None, None, "remote.conf is invalid (%s)" % e)
    if not cfg.enabled:
        return Gate(cfg, None, None, "remote is disabled (enabled: false in remote.conf)")
    if not cfg.hub_url:
        return Gate(cfg, None, None, "no hub_url in remote.conf")
    if cfg.mqtt_url:
        try:
            parse_mqtt_url(cfg.mqtt_url, cfg.allow_insecure_http)
        except ValueError as e:
            return Gate(cfg, None, None, "mqtt_url in remote.conf: %s" % e)
    try:
        hub = HubClient(cfg.hub_url, cfg.ca_bundle(), allow_http=cfg.allow_insecure_http)
    except HubError as e:
        return Gate(cfg, None, None, str(e))
    except (OSError, ValueError) as e:   # unreadable ca_file (ssl.SSLError is an OSError)
        return Gate(cfg, None, None, "cannot load the CA bundle %s (%s)" % (cfg.ca_bundle(), e))
    creds = config.load_credentials(cfg)
    if not _creds_for(cfg, creds):
        return Gate(cfg, None, hub, None, True)
    return Gate(cfg, creds, hub, None)


Token = collections.namedtuple("Token", "token expires_in mqtt_url username client_id topic_prefix hub_offset")


def parse_token(body, creds):
    """The /devices/token body -> Token. Raises HubError on a response we can't use."""
    tok = body.get("token")
    if not isinstance(tok, str) or not tok:
        raise HubError("hub token response has no token")
    expires_in = body.get("expires_in")
    if isinstance(expires_in, bool) or not isinstance(expires_in, (int, float)) or expires_in <= 0:
        raise HubError("hub token response has no valid expires_in")
    device_id = creds["device_id"]
    prefix = body.get("topic_prefix") or creds.get("topic_prefix") or "ocr/v1"
    if not isinstance(prefix, str) or "+" in prefix or "#" in prefix:
        raise HubError("hub token response has a bad topic_prefix")
    return Token(tok, float(expires_in),
                 body.get("mqtt_url") or creds.get("mqtt_url") or "",
                 body.get("username") or device_id,
                 body.get("client_id") or "dev-" + device_id,
                 prefix, float(body.get("hub_offset_s") or 0.0))


class Publisher(object):
    """The one path every publish goes through. No-op while disconnected, except that events and
    resps (queue=True) are kept, up to EVENT_QUEUE_SIZE (oldest dropped), and flushed on reconnect."""

    def __init__(self, max_queued=EVENT_QUEUE_SIZE):
        self._lock = threading.Lock()
        self._client = None
        self._prefix = "ocr/v1"
        self._device_id = ""
        self._queue = collections.deque(maxlen=max_queued)

    def configure(self, prefix, device_id):
        with self._lock:
            self._prefix, self._device_id = prefix, device_id

    def topic(self, leaf):
        return protocol.topic(self._prefix, self._device_id, leaf)

    @property
    def online(self):
        return self._client is not None

    @property
    def queued(self):
        return len(self._queue)

    def set_online(self, client):
        with self._lock:
            self._client = client
            while self._queue:
                self._send(*self._queue.popleft())

    def set_offline(self):
        with self._lock:
            self._client = None

    def publish(self, leaf, payload, qos=0, retain=False, queue=False):
        with self._lock:
            if self._client is None:
                if queue:
                    self._queue.append((leaf, payload, qos, retain))
                return False
            return self._send(leaf, payload, qos, retain)

    def _send(self, leaf, payload, qos, retain):
        # paho's publish never blocks on the network, so holding our lock here is fine.
        try:
            info = self._client.publish(self.topic(leaf), payload, qos=qos, retain=retain)
        except (ValueError, TypeError) as e:
            log.warning("publish to %s failed: %s", leaf, e)
            return False
        return info.rc == mqtt.MQTT_ERR_SUCCESS


# -- Moonraker poller --------------------------------------------------------------------------------

class Poller(object):
    """Polls Moonraker, keeps the shared Snapshot, publishes status and events (PROTOCOL.md 3, 4)."""

    def __init__(self, cfg, moonraker, publish_status, publish_event, clock=time.monotonic):
        self.cfg = cfg
        self.mr = moonraker
        self.publish_status = publish_status
        self.publish_event = publish_event
        self._clock = clock
        self.snapshot = status.Snapshot()
        self.wake = threading.Event()
        self._stop = threading.Event()
        self._thread = None
        self._tracker = status.EventTracker()
        self._klippy = None
        self._mr_down = False
        self._objects, self._objects_at = None, None
        self._free_mb, self._free_at = None, None
        self._macros_due = None          # monotonic time the next configfile fetch is due
        self._last_status = {}

    def request(self):
        """request_status(): poll and publish now (still at most 1/s)."""
        self.wake.set()

    def start(self):
        self._thread = threading.Thread(target=self._run, name="ocr-poller", daemon=True)
        self._thread.start()

    def stop(self):
        self._stop.set()
        self.wake.set()

    def join(self, timeout=None):
        if self._thread:
            self._thread.join(timeout)

    def _run(self):
        last = None
        while not self._stop.is_set():
            if last is not None:
                gap = last + MIN_PUBLISH_GAP_S - self._clock()
                if gap > 0 and self._stop.wait(gap):
                    break
            self.wake.clear()
            try:
                self.poll_once()
            except Exception:
                log.exception("status poll failed")
            last = self._clock()
            self.wake.wait(poll_interval(self._last_status))

    def poll_once(self):
        now = self._clock()
        mr = self.mr
        try:
            klippy = mr.server_info().get("klippy_state")
            self._mr_down = False
        except (MoonrakerError, OSError, ValueError, AttributeError) as e:
            if not self._mr_down:
                log.warning("moonraker unavailable: %s", e)
            self._mr_down = True
            klippy = None
        became_ready = klippy == "ready" and self._klippy != "ready"
        if klippy == "ready":
            if became_ready or self._objects is None or now - self._objects_at >= OBJECT_LIST_TTL_S:
                try:
                    self._objects = list(mr.object_list())
                    self._objects_at = now
                except (MoonrakerError, OSError, ValueError, TypeError) as e:
                    log.warning("object list failed: %s", e)
            if became_ready or self._macros_due is None or now >= self._macros_due:
                self._refresh_shell_macros(now)
        raw = {}
        if klippy == "ready" and self._objects is not None:
            try:
                raw = mr.query(status.query_spec(self._objects, self.cfg.door_sensor)) or {}
            except (MoonrakerError, OSError, ValueError) as e:
                log.warning("object query failed: %s", e)
                raw = {}
        try:
            q = mr.queue_status()
        except (MoonrakerError, OSError, ValueError):
            q = None
        if self._free_at is None or now - self._free_at >= DISK_FREE_TTL_S:
            try:
                self._free_mb = mr.disk_free_mb()
            except (MoonrakerError, OSError, ValueError):
                self._free_mb = None
            self._free_at = now
        self._klippy = klippy
        st = status.build_status(raw, q, self._free_mb, VERSION, int(time.monotonic() - _STARTED), klippy)
        self.snapshot = status.Snapshot(st, raw, list(self._objects or []),
                                        status.door_is_open(raw, self.cfg.door_sensor))
        self._last_status = st
        self.publish_status(st)
        for ev_type, data in self._tracker.feed(st):
            self.publish_event(ev_type, data)
        return st

    def _refresh_shell_macros(self, now):
        """Block gcode macros that reach RUN_SHELL_COMMAND. The settings payload is large, so this
        runs when klippy becomes ready and then at most every 10 min; failures keep the previous set."""
        try:
            result = self.mr.query({"configfile": ["settings"]})
            names = safety.shell_macros(result["configfile"]["settings"])
            safety.set_dynamic_blocked(names)
            self._macros_due = now + MACROS_TTL_S
        except Exception as e:
            log.warning("could not read Klipper macros, keeping the previous blocklist: %s", e)
            self._macros_due = now + MACROS_RETRY_S


# -- MQTT link ------------------------------------------------------------------------------------------

class MqttLink(object):
    """One paho client. Connect, loop thread, will, conn online/offline. Reconnecting is the Session's job."""

    def __init__(self, url, client_id, ca_bundle, publisher, on_up, on_down, on_cmd, hub_ms):
        self.url = url
        self.client_id = client_id
        self.publisher = publisher
        self._on_up, self._on_down, self._on_cmd = on_up, on_down, on_cmd
        self._hub_ms = hub_ms
        self.auth_failed = False
        c = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=client_id, protocol=mqtt.MQTTv5,
                        transport=url.transport, reconnect_on_failure=False)
        if url.transport == "websockets":
            c.ws_set_options(path=url.path)
        if url.tls:
            c.tls_set(ca_certs=ca_bundle)   # verifies the certificate and hostname
        c.connect_timeout = CONNECT_TIMEOUT_S
        c.max_queued_messages_set(CMD_QUEUE_SIZE)
        c.on_connect = self._handle_connect
        c.on_disconnect = self._handle_disconnect
        c.on_message = self._handle_message
        self.client = c

    def _conn_payload(self, online):
        return protocol.encode(protocol.envelope(protocol.CONN, {"online": online, "agent_version": VERSION},
                                                 self._hub_ms()))

    def connect(self, username, token):
        """Blocking TCP/TLS/websocket connect plus CONNECT; then starts the loop thread. Raises OSError etc."""
        c = self.client
        self.auth_failed = False
        c.username_pw_set(username, token)
        c.will_set(self.publisher.topic(protocol.CONN), self._conn_payload(False), qos=1, retain=True)
        props = Properties(PacketTypes.CONNECT)
        props.MaximumPacketSize = MAX_PACKET_SIZE
        c.connect(self.url.host, self.url.port, keepalive=KEEPALIVE_S, clean_start=True, properties=props)
        c.loop_start()

    def stop_loop(self):
        self.publisher.set_offline()
        self.client.loop_stop()

    def disconnect(self, announce_offline):
        """Graceful: optionally publish conn offline (retained) first, then DISCONNECT and join the loop."""
        was_online = self.publisher.online
        self.publisher.set_offline()
        if announce_offline and was_online:
            try:
                info = self.client.publish(self.publisher.topic(protocol.CONN), self._conn_payload(False),
                                           qos=1, retain=True)
                info.wait_for_publish(3.0)
            except (RuntimeError, ValueError):
                pass
        self.client.disconnect()
        self.client.loop_stop()

    # paho callbacks: run on the network thread, must not block.
    def _handle_connect(self, client, userdata, flags, reason_code, properties):
        if reason_code.is_failure:
            log.warning("broker refused the connection: %s", reason_code)
            # bad credentials / not authorized / banned (revoked, PROTOCOL.md 1.5) / bad auth method
            if reason_code.value in (0x86, 0x87, 0x8A, 0x8C):
                self.auth_failed = True
            self._on_down()
            return
        log.info("connected to %s", self.url.describe())
        client.publish(self.publisher.topic(protocol.CONN), self._conn_payload(True), qos=1, retain=True)
        client.subscribe(self.publisher.topic(protocol.CMD), qos=1)
        self.publisher.set_online(client)
        self._on_up()

    def _handle_disconnect(self, client, userdata, flags, reason_code, properties):
        self.publisher.set_offline()
        log.info("disconnected from broker: %s", reason_code)
        self._on_down()

    def _handle_message(self, client, userdata, msg):
        if msg.topic != self.publisher.topic(protocol.CMD):
            return
        if len(msg.payload) > protocol.MAX_PAYLOAD:
            log.warning("dropped a %d byte cmd message (over the payload limit)", len(msg.payload))
            return
        self._on_cmd(msg.payload, bool(msg.retain))


# -- session ---------------------------------------------------------------------------------------------

class Session(object):
    """One enabled, paired run: token, MQTT link, poller, command worker, ticker. run() returns
    STOP (signal), CHANGED (remote.conf / credentials changed) or UNAUTHORIZED (401 from the hub)."""

    def __init__(self, gate, watcher, stop, wake, clock=time.monotonic):
        self.cfg, self.creds, self.hub = gate.cfg, gate.creds, gate.hub
        self.watcher = watcher
        self.stop = stop
        self.wake = wake
        self._clock = clock
        self.device_id = self.creds["device_id"]
        self.publisher = Publisher()
        self.hub_offset = 0.0
        self.tok = None
        self.tok_fetched_at = 0.0
        self.need_token = True
        self.next_fetch = 0.0
        self.hub_retry_at = 0.0
        self.hub_backoff = Backoff()
        self.link = None
        self.link_running = False
        self.link_up_since = None
        self.conn_refresh_at = 0.0
        self.conn_retry_at = 0.0
        self.conn_backoff = Backoff()
        self._dropped = threading.Event()
        self.cmd_queue = queue.Queue(CMD_QUEUE_SIZE)
        self._threads_stop = threading.Event()
        self._threads = []
        self._cmd_drop_logged = 0.0
        self.moonraker = self.poller = self.downloader = self.dispatcher = None

    # helpers handed to the other modules
    def hub_now(self):
        return time.time() + self.hub_offset

    def _hub_ms(self):
        return self.hub_now() * 1000.0

    def snapshot(self):
        return self.poller.snapshot if self.poller else status.Snapshot()

    def publish_status(self, st):
        self._publish(protocol.STATUS, protocol.envelope(protocol.STATUS, st, self._hub_ms()), 0, True, False)

    def publish_event(self, ev_type, data):
        self._publish(protocol.EVENT, protocol.envelope(ev_type, data, self._hub_ms()), 1, False, True)

    def publish_resp(self, msg):
        self._publish(protocol.RESP, msg, 1, False, True)

    def _publish(self, leaf, msg, qos, retain, queue_offline):
        try:
            payload = protocol.encode(msg)
        except (TypeError, ValueError) as e:
            log.warning("cannot encode %s message: %s", leaf, e)
            return
        self.publisher.publish(leaf, payload, qos, retain, queue_offline)

    def _start_gate(self, snap):
        return self.dispatcher.start_gate(snap)

    def request_status(self):
        if self.poller:
            self.poller.request()

    # link callbacks (network thread)
    def _on_up(self):
        self.link_up_since = self._clock()
        self.request_status()

    def _on_down(self):
        self._dropped.set()
        self.wake.set()

    def _on_cmd(self, payload, retained):
        try:
            self.cmd_queue.put_nowait((payload, retained))
        except queue.Full:
            now = self._clock()
            if now - self._cmd_drop_logged >= 10:
                self._cmd_drop_logged = now
                log.warning("command queue full, dropping commands")

    # main loop
    def run(self):
        try:
            return self._run()
        finally:
            self._teardown()

    def _run(self):
        while True:
            if self.stop.is_set():
                return STOP
            if self.watcher.changed():
                log.info("remote.conf or credentials changed; restarting")
                return CHANGED
            now = self._clock()
            if (self.need_token or now >= self.next_fetch) and now >= self.hub_retry_at:
                if self._refresh_token() == UNAUTHORIZED:
                    return UNAUTHORIZED
                now = self._clock()
            if self._dropped.is_set():
                self._handle_drop(now)
            if self.tok is not None and not self.need_token and not self.link_running \
                    and now >= self.conn_retry_at:
                self._connect()
            deadlines = [self.watcher.next_check, max(self.next_fetch, self.hub_retry_at)]
            if self.tok is not None and not self.link_running:
                deadlines.append(self.conn_retry_at)
            timeout = max(0.05, min(deadlines) - self._clock())
            self.wake.wait(timeout)
            self.wake.clear()

    def _refresh_token(self):
        now = self._clock()
        try:
            tok = parse_token(self.hub.token(self.creds["device_id"], self.creds["device_secret"]), self.creds)
        except Unauthorized:
            log.warning("hub rejected the device credentials: unpaired or revoked")
            return UNAUTHORIZED
        except HubError as e:
            delay = self.hub_backoff.next()
            self.hub_retry_at = now + delay
            hint = " (the clock may be unsynced)" if e.code == "tls" else ""
            log.warning("token request failed: %s%s; retrying in %ds", e, hint, delay)
            return None
        self.hub_backoff.reset()
        self.hub_retry_at = 0.0
        old = self.tok
        self.tok, self.tok_fetched_at, self.need_token = tok, now, False
        self.hub_offset = tok.hub_offset
        self.next_fetch = now + refresh_delay(tok.expires_in)
        if old is None:
            log.info("got a device token, hub clock offset %+.1fs", tok.hub_offset)
        if self.dispatcher is None:
            self._start_components()
        if self.link_running and now >= self.conn_refresh_at:
            log.info("reconnecting with a fresh token")
            self._drop_link()
            self.conn_retry_at = 0.0
        return None

    def _mqtt_url(self):
        return parse_mqtt_url(self.cfg.mqtt_url or self.tok.mqtt_url, self.cfg.allow_insecure_http)

    def _connect(self):
        now = self._clock()
        tok = self.tok
        try:
            url = self._mqtt_url()
        except ValueError as e:
            delay = self.conn_backoff.next()
            self.conn_retry_at = now + delay
            log.warning("cannot use the broker URL: %s; retrying in %ds", e, delay)
            return
        self.publisher.configure(tok.topic_prefix, self.device_id)
        if self.link is None or self.link.url != url or self.link.client_id != tok.client_id:
            self.link = MqttLink(url, tok.client_id, self.cfg.ca_bundle(), self.publisher,
                                 self._on_up, self._on_down, self._on_cmd, self._hub_ms)
        self._dropped.clear()
        self.link_up_since = None
        try:
            self.link.connect(tok.username, tok.token)
        except ssl.SSLError as e:
            delay = self.conn_backoff.next()
            self.conn_retry_at = now + delay
            log.warning("TLS error connecting to %s: %s (the clock may be unsynced); retrying in %ds",
                        url.describe(), e, delay)
            return
        except Exception as e:   # OSError, websocket handshake errors, ValueError
            delay = self.conn_backoff.next()
            self.conn_retry_at = now + delay
            log.warning("cannot connect to %s: %s; retrying in %ds", url.describe(), e, delay)
            return
        self.link_running = True
        self.conn_refresh_at = self.tok_fetched_at + refresh_delay(tok.expires_in)

    def _handle_drop(self, now):
        if self.link_running:
            self.link.stop_loop()
            self.link_running = False
        self._dropped.clear()
        if self.link_up_since is not None and now - self.link_up_since >= STABLE_LINK_S:
            self.conn_backoff.reset()
        self.link_up_since = None
        if self.link is not None and self.link.auth_failed:
            self.need_token = True
        delay = self.conn_backoff.next()
        self.conn_retry_at = now + delay
        log.info("MQTT connection lost; reconnecting in %ds", delay)

    def _drop_link(self):
        if self.link is not None and self.link_running:
            self.link.disconnect(announce_offline=False)
        self.link_running = False
        self.link_up_since = None
        self._dropped.clear()

    def _start_components(self):
        cfg = self.cfg
        self.moonraker = Moonraker(cfg.moonraker_url)
        self.poller = Poller(cfg, self.moonraker, self.publish_status, self.publish_event)
        self.downloader = Downloader(cfg, self.moonraker, self.publish_event, self.hub_now, self.snapshot,
                                     self._start_gate)
        self.dispatcher = Dispatcher(cfg, self.moonraker, self.downloader, self.snapshot, self.publish_resp,
                                     self.hub_now, self.request_status)
        self.poller.start()
        for name, target in (("ocr-commands", self._command_worker), ("ocr-ticker", self._ticker)):
            t = threading.Thread(target=target, name=name, daemon=True)
            t.start()
            self._threads.append(t)

    def _command_worker(self):
        while not self._threads_stop.is_set():
            try:
                item = self.cmd_queue.get(timeout=1.0)
            except queue.Empty:
                continue
            if item is None:
                break
            try:
                self.dispatcher.handle(item[0], item[1])
            except Exception:
                log.exception("command handler failed")

    def _ticker(self):
        while not self._threads_stop.wait(1.0):
            try:
                self.dispatcher.tick()
            except Exception:
                log.exception("dispatcher tick failed")

    def _teardown(self):
        self._threads_stop.set()
        if self.poller:
            self.poller.stop()
        try:
            self.cmd_queue.put_nowait(None)
        except queue.Full:
            pass
        if self.poller:
            self.poller.join(5.0)
        for t in self._threads:
            t.join(5.0)
        if self.dispatcher is not None:
            try:
                self.dispatcher.close()
            except Exception:
                log.exception("dispatcher close failed")
        if self.link is not None and self.link_running:
            try:
                self.link.disconnect(announce_offline=True)
            except Exception:
                log.exception("MQTT disconnect failed")
        self.link_running = False


# -- pairing (PROTOCOL.md 1.3) ---------------------------------------------------------------------------

PROMPT_TITLE = "OpenCreator Remote"
_PROMPT_CLOSE = 'RESPOND TYPE=command MSG="action:prompt_end"'
_BLOCKED_WORDS = frozenset(safety.ALWAYS_BLOCKED)
# Would end the quoted MSG, start a comment or checksum, escape, split a prompt field, or start a new line.
_UNSAFE_CHARS = frozenset('\r\n";#*\\|')


def _gcode_text(value, check):
    """check(value) (a hubclient whitelist), then belt and braces: None if the result contains a character
    that could break out of a quoted RESPOND MSG, or a blocked command name anywhere (substring, so
    sanitizing can't glue one together; a false positive only costs the generic text)."""
    value = check(value)
    if value is None or any(ch in _UNSAFE_CHARS for ch in value):
        return None
    upper = value.upper()
    if any(word in upper for word in _BLOCKED_WORDS):
        return None
    return value


def pairing_gcode(kind, code=None, add_url=None, workspace=None):
    """The only place gcode is built from hub-supplied strings: the pairing prompt (Mainsail/Fluidd
    action:prompt_*) and the M117 screen message. kind is "code", "paired" or "close". code, add_url and
    workspace are re-validated against the hubclient whitelists here; anything that fails is left out.
    Returns the lines of one gcode script."""
    if kind == "close":
        return [_PROMPT_CLOSE, "M117"]
    lines = []
    if kind == "code":
        code = _gcode_text(code, hubclient.valid_code)
        if code is None:
            raise ValueError("not a pairing code")
        lines.append("M117 Pair: %s" % code)
        texts = ["Pairing code: %s" % code]
        url = _gcode_text(add_url, hubclient.clean_add_url)
        texts.append("Enter it at %s" % url if url else "Enter it in your hub under Add printer")
    elif kind == "paired":
        name = _gcode_text(workspace, hubclient.clean_workspace)
        texts = ["Added to %s" % name if name else "Added to your hub"]
    else:
        raise ValueError("unknown prompt kind")
    lines.append('RESPOND TYPE=command MSG="action:prompt_begin %s"' % PROMPT_TITLE)
    lines.extend('RESPOND TYPE=command MSG="action:prompt_text %s"' % t for t in texts)
    lines.append('RESPOND TYPE=command MSG="action:prompt_footer_button Close|RESPOND TYPE=command '
                 'MSG=action:prompt_end"')
    lines.append('RESPOND TYPE=command MSG="action:prompt_show"')
    if kind == "paired":
        lines.append("M117 Remote: paired")
    return lines


class Pairing(object):
    """One pairing run: open a claim, show its code (prompt dialog, M117, log, pairing.json), poll until
    the user enters it in the hub. run() returns STOP (signal), CHANGED (remote.conf / credentials changed
    so that this pairing no longer applies) or PAIRED (credentials.json written)."""

    def __init__(self, gate, watcher, stop, wake, env, clock=time.monotonic, moonraker=None):
        self.cfg, self.hub = gate.cfg, gate.hub
        self.watcher, self.stop, self.wake, self.env = watcher, stop, wake, env
        self._clock = clock
        self.mr = moonraker if moonraker is not None else Moonraker(gate.cfg.moonraker_url)
        self.claim = None
        self.expires_mono = 0.0
        self.next_poll = 0.0
        self.retry_at = 0.0
        self.backoff = Backoff(BACKOFF_MIN_S, PAIR_BACKOFF_MAX_S)
        self.shown = False         # the current claim's code is on the printer
        self.on_screen = False     # a prompt of ours may be open (close it when we stop)
        self._display_warned = False
        self.name = hubclient._clean(socket.gethostname(), 64) or "printer"

    def run(self):
        while True:
            result = self.step()
            if result is not None:
                return result
            self.wake.wait(max(0.05, self.next_wake() - self._clock()))
            self.wake.clear()

    def next_wake(self):
        return min(self.watcher.next_check, self.retry_at if self.claim is None
                   else max(self.next_poll, self.retry_at))

    def step(self):
        """One pass of the loop. Returns a result, or None to keep going."""
        if self.stop.is_set():
            self._finish()
            return STOP
        if self.watcher.changed() and not self._still_wanted():
            log.info("remote.conf or credentials changed; pairing stopped")
            self._finish()
            return CHANGED
        now = self._clock()
        if now >= self.retry_at:
            if self.claim is None:
                self._open()
            elif now >= self.next_poll:
                return self._poll()
        return None

    def _still_wanted(self):
        gate = evaluate_gate(self.env)
        return gate.reason is None and gate.pair and gate.cfg.hub_url == self.cfg.hub_url \
            and gate.cfg.ca_bundle() == self.cfg.ca_bundle() \
            and gate.cfg.allow_insecure_http == self.cfg.allow_insecure_http

    def _fail(self, e, what):
        now = self._clock()
        delay = RATE_LIMITED_WAIT_S if e.status == 429 else self.backoff.next()
        self.retry_at = now + delay
        hint = " (the clock may be unsynced)" if e.code == "tls" else ""
        log.warning("%s: %s%s; retrying in %ds", what, e, hint, delay)

    def _open(self):
        try:
            c = self.hub.open_claim(self.name, None, VERSION)
        except HubError as e:
            self._fail(e, "cannot open a pairing claim")
            return False
        now = self._clock()
        self.backoff.reset()
        self.retry_at = 0.0
        server_now = c["server_time"] if c["server_time"] is not None else time.time() + c["hub_offset_s"]
        life = min(CLAIM_MAX_LIFE_S, max(CLAIM_MIN_LIFE_S, float(c["expires_at"]) - server_now))
        if not c["add_url"]:
            c["add_url"] = hubclient.clean_add_url(self.cfg.hub_url)
        self.claim = c
        self.expires_mono = now + life
        self.next_poll = now + c["poll_interval"]
        self.shown = False
        self._display_warned = False
        try:
            hubclient.save_pairing(self.cfg, c["code"], time.time() + life, c["add_url"], c["claim_id"])
        except OSError as e:
            log.warning("cannot write %s: %s", hubclient.pairing_path(self.cfg), e)
        log.info("pairing code %s: enter it at %s (expires in %ds)", c["code"],
                 c["add_url"] or "your hub under Add printer", life)
        self._show()
        return True

    def _replace_claim(self):
        """The claim expired: open a new one; if that fails, take the dead code off the screen."""
        self.claim = None
        hubclient.delete_pairing(self.cfg)
        if not self._open():
            self._close()

    def _poll(self):
        """Poll the claim. Past its expiry it is still polled, because the user may have entered the code in its
        last seconds: a new code replaces it only once the hub says it is gone (or LAST_POLL_WINDOW_S passed)."""
        c = self.claim
        now = self._clock()
        expired = now >= self.expires_mono
        given_up = now >= self.expires_mono + LAST_POLL_WINDOW_S
        try:
            r = self.hub.poll_claim(c["claim_id"], c["claim_secret"])
        except ClaimExpired:
            log.info("pairing code %s expired", c["code"])
            self._replace_claim()
            return None
        except HubError as e:
            if given_up:
                log.warning("pairing code %s expired and its last poll failed: %s", c["code"], e)
                self._replace_claim()
                return None
            self._fail(e, "pairing poll failed")   # keep polling the current claim
            if expired:
                self._close()                       # nobody can enter it any more
            else:
                self._show()
            return None
        self.backoff.reset()
        self.retry_at = 0.0
        self.next_poll = self._clock() + c["poll_interval"]
        if r["status"] == "paired":
            return self._paired(r)
        if given_up:                                # the hub's clock is far behind ours; take a fresh code
            log.info("pairing code %s expired", c["code"])
            self._replace_claim()
            return None
        self._show()
        return None

    def _paired(self, r):
        creds = {k: r.get(k) for k in ("device_id", "device_secret", "mqtt_url", "topic_prefix", "workspace")}
        creds["hub_url"] = self.cfg.hub_url
        while True:
            try:
                config.save_credentials(self.cfg, creds)
                break
            except OSError as e:
                # The hub answers "paired" only once: keep the secret in memory and keep trying.
                log.error("cannot write %s: %s; retrying", self.cfg.credentials_path, e)
                if self.stop.wait(BACKOFF_MIN_S):
                    self._finish()
                    return STOP
        self.claim = None
        hubclient.delete_pairing(self.cfg)
        log.info("paired as device %s in workspace %s", r["device_id"], r["workspace"] or "(unnamed)")
        self._send(pairing_gcode("paired", workspace=r["workspace"]), "show the paired prompt")
        self.on_screen = False
        return PAIRED

    def _show(self):
        """Put the current code on the printer; retried after every poll until it works."""
        if self.claim is None or self.shown:
            return
        c = self.claim
        if self._send(pairing_gcode("code", code=c["code"], add_url=c["add_url"]), "show the pairing code",
                      quiet=self._display_warned):
            self.shown = self.on_screen = True
        else:
            self._display_warned = True

    def _send(self, lines, what, quiet=False):
        try:
            self.mr.gcode("\n".join(lines))
            return True
        except (MoonrakerError, OSError, ValueError) as e:
            (log.debug if quiet else log.warning)("cannot %s (Moonraker or Klippy down?): %s; will retry",
                                                  what, e)
            return False

    def _close(self):
        """Take our prompt off the printer screen, if it may be there."""
        if self.on_screen:
            self._send(pairing_gcode("close"), "close the pairing prompt")
            self.on_screen = False

    def _finish(self):
        self.claim = None
        hubclient.delete_pairing(self.cfg)
        self._close()


# -- process -------------------------------------------------------------------------------------------

def _wait_for_change(watcher, stop, wake):
    """Sleep until a watched file changes (True) or we're told to stop (False)."""
    while not stop.is_set():
        wake.wait(watcher.due_in() + 0.01)
        wake.clear()
        if watcher.changed():
            return True
    return False


def _forget_credentials(env):
    """After a 401: delete the stale credentials so Pairing starts again, if remote.conf still has
    enabled: true. Returns True if it did."""
    try:
        cfg = config.load(env)
    except config.ConfigError:
        return False
    if not cfg.enabled:
        return False
    try:
        config.delete_credentials(cfg)
    except OSError as e:
        log.error("cannot delete %s: %s", cfg.credentials_path, e)
        return False
    return True


def _forget_pairing(env):
    """Remove a pairing.json left over from a pairing that is no longer running."""
    try:
        hubclient.delete_pairing(_paths(env))
    except OSError:
        pass


def run(env, stop, wake):
    while not stop.is_set():
        # Baseline before reading, so no change is missed. Idle and pairing check often (a stat is cheap); a
        # running session every WATCH_INTERVAL_S.
        watcher = FileWatcher(watch_paths(env), IDLE_WATCH_INTERVAL_S)
        gate = evaluate_gate(env)
        if gate.reason:
            _forget_pairing(env)
            log.info("idle: %s", gate.reason)
            if not _wait_for_change(watcher, stop, wake):
                break
            continue
        if gate.pair:
            log.info("ocremote %s pairing with hub %s", VERSION, gate.cfg.hub_url)
            runner = Pairing(gate, watcher, stop, wake, env)
        else:
            log.info("ocremote %s starting for hub %s", VERSION, gate.cfg.hub_url)
            watcher.interval = WATCH_INTERVAL_S
            runner = Session(gate, watcher, stop, wake)
        try:
            result = runner.run()
        except Exception:
            log.exception("agent %s crashed; retrying in %ds", "pairing" if gate.pair else "session",
                          CRASH_RETRY_S)
            if gate.pair:
                _forget_pairing(env)
            if stop.wait(CRASH_RETRY_S):
                break
            continue
        if result == UNAUTHORIZED:
            if _forget_credentials(env):
                log.info("unpaired or revoked: deleted the credentials; pairing again")
                continue
            log.info("idle: unpaired or revoked; waiting for remote.conf or credentials.json to change")
            watcher.set_interval(IDLE_WATCH_INTERVAL_S)
            if not _wait_for_change(watcher, stop, wake):
                break
    return 0


def main():
    logging.basicConfig(stream=sys.stdout, level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    stop, wake = threading.Event(), threading.Event()

    def _signal(signum, frame):
        stop.set()
        wake.set()

    signal.signal(signal.SIGTERM, _signal)
    signal.signal(signal.SIGINT, _signal)
    return run(os.environ, stop, wake)


if __name__ == "__main__":
    sys.exit(main())
