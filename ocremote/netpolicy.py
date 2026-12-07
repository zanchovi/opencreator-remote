"""Download destination policy (PROTOCOL.md 5.2 steps 2, 4, 5): https only, no redirects, resolve once
and connect to the vetted IP, refuse private ranges except hub_url's host and download_allow_hosts."""
import http.client
import ipaddress
import re
import socket
import ssl
from urllib.parse import urlsplit, urlunsplit

from ocremote import VERSION

MAX_URL = 4096
DEFAULT_PORTS = {"https": 443, "http": 80}
USER_AGENT = "ocremote/%s" % VERSION

_CGNAT = ipaddress.ip_network("100.64.0.0/10")
_THIS_NET = ipaddress.ip_network("0.0.0.0/8")
_ULA = ipaddress.ip_network("fc00::/7")
_NAT64 = ipaddress.ip_network("64:ff9b::/96")
_6TO4 = ipaddress.ip_network("2002::/16")
_V4_COMPAT = ipaddress.ip_network("::/96")
_HOST_RE = re.compile(r"^[a-z0-9_-]{1,63}(\.[a-z0-9_-]{1,63})*$")


class BlockedDestination(Exception):
    pass


class BadResponse(Exception):
    """Non-200 status (including any 3xx) or a malformed response. Message never includes the body."""


def redact(url):
    """URL without its query string and fragment (for logs)."""
    try:
        p = urlsplit(url)
        netloc = p.netloc.rpartition("@")[2]   # userinfo could hold credentials too
        return urlunsplit((p.scheme, netloc, p.path, "", ""))
    except (TypeError, ValueError, AttributeError):
        return "<invalid url>"


def check_url(url, cfg):
    """Validate scheme (https, or http when cfg.allow_insecure_http) and host. Returns (scheme, host, port, path_and_query).
    Raises BlockedDestination."""
    if not isinstance(url, str) or not url or len(url) > MAX_URL:
        raise BlockedDestination("invalid url")
    # No whitespace or control characters anywhere: they could split the request line or headers.
    if any(ord(c) <= 0x20 or ord(c) == 0x7F for c in url):
        raise BlockedDestination("invalid characters in url")
    try:
        p = urlsplit(url)
        port = p.port            # ValueError when not numeric or out of 0..65535
        hostname = p.hostname    # lowercased, brackets removed
    except ValueError:
        raise BlockedDestination("invalid url")
    scheme = p.scheme.lower()
    if scheme == "http":
        if not getattr(cfg, "allow_insecure_http", False):
            raise BlockedDestination("url must be https")
    elif scheme != "https":
        raise BlockedDestination("url must be https")
    if "@" in p.netloc or p.username is not None or p.password is not None:
        raise BlockedDestination("url must not contain credentials")
    if port is None:
        if p.netloc.endswith(":"):
            raise BlockedDestination("invalid port")
        port = DEFAULT_PORTS[scheme]
    elif not 1 <= port <= 65535:
        raise BlockedDestination("invalid port")
    host = _normalize_host(hostname)
    path = p.path or "/"
    if not path.startswith("/"):
        raise BlockedDestination("invalid url")
    return scheme, host, port, path + ("?" + p.query if p.query else "")


def resolve_allowed(host, port, cfg):
    """Resolve host once; return one allowed IP string (the first of resolve_allowed_all)."""
    return resolve_allowed_all(host, port, cfg)[0]


def _family_usable(family):
    """False when this host can't open sockets of that family (e.g. IPv6 on a printer kernel without it)."""
    try:
        socket.socket(family, socket.SOCK_STREAM).close()
        return True
    except OSError:
        return False


def resolve_allowed_all(host, port, cfg):
    """Resolve host once; return every address to try, in order, as strings. A host equal to the host of
    cfg.hub_url or in cfg.download_allow_hosts may resolve to any unicast address; others must be public.
    Every resolved address must pass the policy; addresses of a family this host can't use are left out of
    the list (never out of the check). Raises BlockedDestination."""
    exempt = host in _exempt_hosts(cfg)
    literal = _parse_ip(host)
    if literal is not None:
        addrs = [literal]
    else:
        # gaierror (an OSError) propagates: a name that does not resolve is a transport failure.
        infos = socket.getaddrinfo(host, port, 0, socket.SOCK_STREAM, socket.IPPROTO_TCP)
        addrs = []
        for info in infos:
            ip = _parse_ip(str(info[4][0]).split("%", 1)[0])
            if ip is None:
                raise BlockedDestination("destination address not allowed")
            addrs.append(ip)
        if not addrs:
            raise BlockedDestination("host has no addresses")
    # Every address must pass, so a mixed public/private answer cannot sneak through.
    for ip in addrs:
        if _blocked(ip, exempt):
            raise BlockedDestination("destination address not allowed")
    usable = [str(ip) for ip in addrs
              if _family_usable(socket.AF_INET6 if ip.version == 6 else socket.AF_INET)]
    if not usable:
        raise BlockedDestination("no address of a usable family")
    return usable


def open_get(url, cfg, timeout=30.0):
    """GET url through a connection pinned to the vetted IP (TLS with SNI + hostname verification using
    cfg.ca_bundle()). Follows no redirects. Returns an object with .read(n), .getheader(name), .close().
    Raises BlockedDestination, BadResponse, or OSError/ssl.SSLError on transport failure."""
    scheme, host, port, path = check_url(url, cfg)
    ips = resolve_allowed_all(host, port, cfg)
    if scheme == "https":
        conn = _PinnedHTTPSConnection(host, port, ips, _tls_context(cfg), timeout)
    else:
        conn = _PinnedHTTPConnection(host, port, ips, timeout)
    try:
        conn.request("GET", path, headers={"User-Agent": USER_AGENT, "Accept-Encoding": "identity",
                                           "Connection": "close"})
        resp = conn.getresponse()
    except http.client.HTTPException:
        conn.close()
        raise BadResponse("malformed response")
    except BaseException:
        conn.close()
        raise
    if resp.status != 200:
        status = resp.status
        resp.close()
        conn.close()
        raise BadResponse("http %d" % status)
    return _Response(conn, resp)


# -- helpers ------------------------------------------------------------------

def _normalize_host(hostname):
    if not hostname:
        raise BlockedDestination("url has no host")
    host = hostname.lower()
    if "%" in host:                     # IPv6 zone ids (newer Pythons parse them as addresses)
        raise BlockedDestination("invalid host")
    if _parse_ip(host) is not None:
        return host
    if ":" in host:                     # malformed IPv6
        raise BlockedDestination("invalid host")
    if host.endswith("."):
        host = host[:-1]
    try:
        host = host.encode("idna").decode("ascii")
    except UnicodeError:
        raise BlockedDestination("invalid host")
    host = host.lower()
    if len(host) > 253 or not _HOST_RE.match(host):
        raise BlockedDestination("invalid host")
    return host


def _exempt_hosts(cfg):
    hosts = set(h.lower().rstrip(".") for h in (getattr(cfg, "download_allow_hosts", ()) or ()) if h)
    hub = getattr(cfg, "hub_url", "") or ""
    if hub:
        try:
            hub_host = urlsplit(hub).hostname
        except ValueError:
            hub_host = None
        if hub_host:
            hosts.add(hub_host.lower().rstrip("."))
    return hosts


def _parse_ip(text):
    try:
        return ipaddress.ip_address(text)
    except ValueError:
        return None


def _embedded_v4(ip):
    """The IPv4 address carried in an IPv4-mapped (::ffff:a.b.c.d) or IPv4-compatible (::a.b.c.d) address."""
    if ip.version != 6:
        return None
    if ip.ipv4_mapped is not None:
        return ip.ipv4_mapped
    if ip in _V4_COMPAT and int(ip) > 1:    # not :: or ::1, which are checked as themselves
        return ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)
    if ip in _NAT64:                        # 64:ff9b::a.b.c.d (RFC 6052 well-known prefix)
        return ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)
    if ip in _6TO4:                         # 2002:AABB:CCDD::/48 carries a.b.c.d
        return ipaddress.IPv4Address((int(ip) >> 80) & 0xFFFFFFFF)
    return None


def _blocked(ip, exempt):
    v4 = _embedded_v4(ip)
    if v4 is not None:
        return _blocked(v4, exempt)
    # Never allowed, even for the hub or an allow-listed host.
    if ip.is_loopback or ip.is_unspecified or ip.is_multicast or ip.is_reserved:
        return True
    if ip.version == 4 and ip in _THIS_NET:
        return True
    if exempt:
        return False
    if ip.is_private or ip.is_link_local:
        return True
    if ip.version == 4 and ip in _CGNAT:
        return True
    if ip.version == 6 and ip in _ULA:
        return True
    return False


def _tls_context(cfg):
    ctx = ssl.create_default_context(cafile=cfg.ca_bundle())
    ctx.check_hostname = True
    ctx.verify_mode = ssl.CERT_REQUIRED
    try:
        ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    except (AttributeError, ValueError):     # OpenSSL < 1.1.0g (the printer's Python links 1.0.2)
        ctx.options |= ssl.OP_NO_TLSv1 | ssl.OP_NO_TLSv1_1
    return ctx


def _dial(ips, port, timeout):
    """Connect to the first vetted address that answers (only addresses from resolve_allowed_all)."""
    last = None
    for ip in ips:
        try:
            return socket.create_connection((ip, port), timeout)
        except OSError as e:
            last = e
    raise last if last is not None else OSError("no address to connect to")


class _PinnedHTTPConnection(http.client.HTTPConnection):
    """Dials the vetted IP; self.host stays the original hostname, so the Host header carries it."""

    def __init__(self, host, port, ips, timeout):
        http.client.HTTPConnection.__init__(self, host, port, timeout=timeout)
        self._ips = [ips] if isinstance(ips, str) else list(ips)

    def connect(self):
        self.sock = _dial(self._ips, self.port, self.timeout)


class _PinnedHTTPSConnection(http.client.HTTPSConnection):
    def __init__(self, host, port, ips, context, timeout):
        http.client.HTTPSConnection.__init__(self, host, port, timeout=timeout, context=context)
        self._ips = [ips] if isinstance(ips, str) else list(ips)
        self._ctx = context

    def connect(self):
        sock = _dial(self._ips, self.port, self.timeout)
        try:
            # SNI and certificate hostname verification use the hostname, not the IP we dialed.
            self.sock = self._ctx.wrap_socket(sock, server_hostname=self.host)
        except BaseException:
            sock.close()
            raise


class _Response(object):
    def __init__(self, conn, resp):
        self._conn = conn
        self._resp = resp
        self.status = resp.status

    def read(self, n):
        try:
            return self._resp.read(n)
        except http.client.HTTPException:     # IncompleteRead, bad chunking
            raise BadResponse("malformed response")

    def getheader(self, name, default=None):
        return self._resp.getheader(name, default)

    def close(self):
        try:
            self._resp.close()
        finally:
            self._conn.close()
