"""Hub HTTP calls the agent makes (PROTOCOL.md 1.3, 1.4): stdlib urllib, TLS verified with the given CA bundle.
Secrets (claim_secret, device_secret, token) are never put in exception messages or logs.

Claim responses are validated strictly here: the code, add_url and workspace end up in gcode (the pairing
prompt), so only strings matching the whitelists below ever leave this module. pairing.json, the agent's
public view of the open claim for `oc-remote pair|status`, is kept here too."""
import base64
import http.client
import json
import os
import re
import socket
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request

from ocremote import VERSION

MAX_RESPONSE = 1024 * 1024
PAIRING_FILE = "pairing.json"

# \Z, not $: $ also matches before a trailing newline.
# Exactly the hub alphabet (PROTOCOL.md 1.3): no I, L, O, 0 or 1.
CODE_RE = re.compile(r"^[ABCDEFGHJKMNPQRSTUVWXYZ2-9]{4}-[ABCDEFGHJKMNPQRSTUVWXYZ2-9]{4}\Z")
ULID_RE = re.compile(r"^[0-9a-z]{26}\Z")
ADD_URL_RE = re.compile(r"^https?://[A-Za-z0-9:/._~%?&=+-]+\Z")
ADD_URL_MAX = 200
WORKSPACE_MAX = 40
_WORKSPACE_CHARS = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789 ._'-")
_SECRET_RE = re.compile(r"^[A-Za-z0-9_-]{16,128}\Z")
_PREFIX_RE = re.compile(r"^[A-Za-z0-9_./-]{1,64}\Z")
POLL_DEFAULT_S, POLL_MIN_S, POLL_MAX_S = 3, 2, 30


class HubError(Exception):
    def __init__(self, message, status=None, code=None):
        Exception.__init__(self, message)
        self.status = status
        self.code = code


class Unauthorized(HubError):
    """401 from /devices/token or /devices/self: credentials revoked or wrong."""


class ClaimExpired(HubError):
    """404 from /devices/claims/<id>/poll: the claim expired or is unknown; open a new one."""


def _clean(text, limit=200):
    """Hub-supplied text, safe to print: printable characters only, truncated."""
    return "".join(ch for ch in str(text) if ch.isprintable())[:limit]


def valid_code(value):
    """The pairing code if it is exactly XXXX-XXXX from the pairing alphabet, else None."""
    return value if isinstance(value, str) and CODE_RE.match(value) else None


def clean_add_url(value):
    """An http(s) URL of at most 200 characters from [A-Za-z0-9:/._~%?&=+-], else None."""
    if not isinstance(value, str) or len(value) > ADD_URL_MAX or not ADD_URL_RE.match(value):
        return None
    try:
        host = urllib.parse.urlsplit(value).hostname
    except ValueError:
        return None
    return value if host else None


def clean_workspace(value):
    """A workspace name reduced to [A-Za-z0-9 ._'-] and cut to 40 characters; None if nothing is left."""
    if not isinstance(value, str):
        return None
    text = "".join(ch for ch in value if ch in _WORKSPACE_CHARS)[:WORKSPACE_MAX].strip()
    return text or None


def _number(value):
    return value if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def _hub_offset(body):
    """server_time - local time.time() at receipt, 0.0 without a usable server_time."""
    server_time = _number(body.get("server_time"))
    return float(server_time) - time.time() if server_time is not None else 0.0


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Never follow redirects: urllib would resend the Authorization header to the new location."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class HubClient(object):
    def __init__(self, hub_url, ca_file, timeout=20.0, allow_http=False):
        self.hub_url = (hub_url or "").strip().rstrip("/")
        self.ca_file = ca_file
        self.timeout = timeout
        u = urllib.parse.urlsplit(self.hub_url)
        if u.scheme not in ("https", "http") or not u.hostname:
            raise HubError("hub_url must be an https:// URL", code="bad_url")
        if u.scheme == "http" and not allow_http:
            raise HubError("hub_url must use https:// (http needs allow_insecure_http)", code="insecure_url")
        if u.username or u.password or u.query or u.fragment:
            raise HubError("hub_url must not contain credentials, a query or a fragment", code="bad_url")
        handlers = [_NoRedirect()]
        if u.scheme == "https":
            handlers.append(urllib.request.HTTPSHandler(context=ssl.create_default_context(cafile=ca_file)))
        self._opener = urllib.request.build_opener(*handlers)

    def open_claim(self, name, model, agent_version):
        """POST /devices/claims -> {"claim_id", "claim_secret", "code", "expires_at", "server_time",
        "poll_interval", "add_url" (None unless valid), "hub_offset_s"}. Raises HubError on a response
        with a missing or malformed field (429 -> HubError with status 429)."""
        body = self._request("POST", "/devices/claims", {"name": name, "model": model, "agent_version": agent_version})
        claim = {"hub_offset_s": _hub_offset(body)}
        claim["code"] = valid_code(body.get("code"))
        if claim["code"] is None:
            raise HubError("hub claim response has a malformed code")
        claim["claim_id"] = body.get("claim_id") if isinstance(body.get("claim_id"), str) \
            and ULID_RE.match(body["claim_id"]) else None
        if claim["claim_id"] is None:
            raise HubError("hub claim response has a malformed claim_id")
        secret = body.get("claim_secret")
        if not isinstance(secret, str) or not _SECRET_RE.match(secret):
            raise HubError("hub claim response has a malformed claim_secret")
        claim["claim_secret"] = secret
        claim["expires_at"] = _number(body.get("expires_at"))
        if claim["expires_at"] is None:
            raise HubError("hub claim response has no expires_at")
        claim["server_time"] = _number(body.get("server_time"))
        interval = body.get("poll_interval")
        claim["poll_interval"] = interval if isinstance(interval, int) and not isinstance(interval, bool) \
            and POLL_MIN_S <= interval <= POLL_MAX_S else POLL_DEFAULT_S
        claim["add_url"] = clean_add_url(body.get("add_url"))
        return claim

    def poll_claim(self, claim_id, claim_secret):
        """POST /devices/claims/<id>/poll -> {"status": "waiting"} or {"status": "paired", "device_id",
        "device_secret", "mqtt_url", "topic_prefix", "workspace"} (workspace sanitized, may be None).
        404 -> ClaimExpired; 429 -> HubError with status 429."""
        if not isinstance(claim_id, str) or not ULID_RE.match(claim_id):
            raise HubError("malformed claim_id")
        try:
            body = self._request("POST", "/devices/claims/%s/poll" % claim_id, {"claim_secret": claim_secret})
        except HubError as e:
            if e.status == 404:
                raise ClaimExpired("the pairing claim expired", status=404, code=e.code)
            raise
        st = body.get("status")
        if st == "waiting":
            return {"status": "waiting"}
        if st != "paired":
            raise HubError("hub poll response has an unknown status")
        device_id, secret = body.get("device_id"), body.get("device_secret")
        if not isinstance(device_id, str) or not ULID_RE.match(device_id):
            raise HubError("hub poll response has a malformed device_id")
        if not isinstance(secret, str) or not _SECRET_RE.match(secret):
            raise HubError("hub poll response has a malformed device_secret")
        mqtt_url, prefix = body.get("mqtt_url"), body.get("topic_prefix")
        return {"status": "paired", "device_id": device_id, "device_secret": secret,
                # mqtt_url is parsed and checked by the agent before every connect.
                "mqtt_url": mqtt_url if isinstance(mqtt_url, str) and len(mqtt_url) <= 512 else None,
                "topic_prefix": prefix if isinstance(prefix, str) and _PREFIX_RE.match(prefix) else None,
                "workspace": clean_workspace(body.get("workspace"))}

    def token(self, device_id, device_secret):
        """-> the 200 body, plus "hub_offset_s" = server_time - local time.time() at receipt."""
        body = self._request("POST", "/devices/token", auth=(device_id, device_secret))
        body["hub_offset_s"] = _hub_offset(body)
        return body

    def unpair(self, device_id, device_secret):
        self._request("DELETE", "/devices/self", auth=(device_id, device_secret))

    def _request(self, method, path, body=None, auth=None):
        headers = {"User-Agent": "ocremote/%s" % VERSION, "Accept": "application/json"}
        data = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        if auth is not None:
            raw = ("%s:%s" % auth).encode("utf-8")
            headers["Authorization"] = "Basic " + base64.b64encode(raw).decode("ascii")
        req = urllib.request.Request(self.hub_url + "/api/v1" + path, data=data, headers=headers, method=method)
        try:
            with self._opener.open(req, timeout=self.timeout) as r:
                status = r.status
                raw_body = r.read(MAX_RESPONSE + 1)
        except urllib.error.HTTPError as e:
            raise self._http_error(e)
        except urllib.error.URLError as e:
            raise _transport_error(e.reason)
        except (OSError, http.client.HTTPException) as e:
            raise _transport_error(e)
        if not 200 <= status < 300:
            raise HubError("unexpected HTTP %d from hub" % status, status=status)
        if len(raw_body) > MAX_RESPONSE:
            raise HubError("hub response too large", status=status)
        if not raw_body.strip():
            return {}
        try:
            parsed = json.loads(raw_body.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            raise HubError("hub response is not JSON", status=status)
        if not isinstance(parsed, dict):
            raise HubError("hub response is not a JSON object", status=status)
        return parsed

    @staticmethod
    def _http_error(e):
        status = e.code
        code, message = None, ""
        try:
            parsed = json.loads(e.read(MAX_RESPONSE).decode("utf-8"))
            err = parsed.get("error") if isinstance(parsed, dict) else None
            if isinstance(err, dict):
                code = _clean(err.get("code") or "", 64) or None
                message = _clean(err.get("message") or "")
        except Exception:
            pass
        finally:
            e.close()
        if not message:
            message = "HTTP %d from hub" % status
        cls = Unauthorized if status == 401 else HubError
        return cls(message, status=status, code=code)


def _transport_error(reason):
    if isinstance(reason, ssl.SSLError):
        return HubError("TLS error talking to the hub: %s" % _clean(reason), code="tls")
    if isinstance(reason, socket.timeout):
        return HubError("timed out talking to the hub")
    return HubError("cannot reach the hub: %s" % _clean(reason))


# -- pairing.json: the open claim's public part (never the claim_secret) ----------------------------------

def pairing_path(cfg):
    return os.path.join(cfg.data_dir, PAIRING_FILE)


def save_pairing(cfg, code, expires_at, add_url, claim_id):
    """Write pairing.json (0600) atomically. expires_at is in local time.time() seconds."""
    os.makedirs(cfg.data_dir, exist_ok=True)
    path = pairing_path(cfg)
    tmp = path + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump({"code": code, "expires_at": expires_at, "add_url": add_url, "claim_id": claim_id}, f)
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)


def load_pairing(cfg):
    """pairing.json as {"code", "expires_at", "add_url", "claim_id"} with every field re-validated
    (add_url None unless valid), or None if it is missing or malformed."""
    try:
        with open(pairing_path(cfg)) as f:
            d = json.load(f)
    except (OSError, ValueError):
        return None
    if not isinstance(d, dict) or valid_code(d.get("code")) is None or _number(d.get("expires_at")) is None:
        return None
    claim_id = d.get("claim_id")
    return {"code": d["code"], "expires_at": d["expires_at"], "add_url": clean_add_url(d.get("add_url")),
            "claim_id": claim_id if isinstance(claim_id, str) and ULID_RE.match(claim_id) else None}


def delete_pairing(cfg):
    try:
        os.remove(pairing_path(cfg))
    except FileNotFoundError:
        pass
