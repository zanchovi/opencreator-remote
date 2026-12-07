import http.server
import ipaddress
import os
import shutil
import socket
import ssl
import subprocess
import tempfile
import threading
import unittest
from unittest import mock

from ocremote import netpolicy
from ocremote.netpolicy import BadResponse, BlockedDestination


class Cfg(object):
    def __init__(self, **kw):
        self.hub_url = ""
        self.download_allow_hosts = ()
        self.allow_insecure_http = False
        self.ca = None
        self.__dict__.update(kw)

    def ca_bundle(self):
        return self.ca


BLOCKED = [
    "127.0.0.1", "127.255.255.254", "10.0.0.1", "172.16.0.1", "172.31.255.255", "192.168.1.1",
    "169.254.169.254", "169.254.0.1", "100.64.0.1", "100.127.255.255", "0.0.0.0", "0.1.2.3",
    "224.0.0.1", "239.255.255.250", "255.255.255.255", "240.0.0.1",
    "::1", "::", "fe80::1", "fc00::1", "fd12:3456::1", "ff02::1",
    "::ffff:127.0.0.1", "::ffff:10.0.0.1", "::ffff:169.254.169.254", "::ffff:100.64.0.1", "::ffff:0.0.0.0",
    "::127.0.0.1", "::10.0.0.1",
]
ALLOWED = [
    "8.8.8.8", "1.1.1.1", "93.184.216.34", "100.63.255.255", "100.128.0.1", "172.32.0.1",
    "2606:4700:4700::1111", "2001:4860:4860::8888", "::ffff:8.8.8.8",
]
# Exempt hosts (hub_url / download_allow_hosts) may use LAN ranges but never these.
EXEMPT_ALLOWED = ["192.168.1.5", "10.1.2.3", "172.20.0.2", "100.64.1.1", "fd00::5", "169.254.10.10",
                  "::ffff:192.168.1.5", "8.8.8.8"]
EXEMPT_BLOCKED = ["127.0.0.1", "::1", "0.0.0.0", "::", "0.0.0.1", "224.0.0.251", "ff02::fb",
                  "::ffff:127.0.0.1", "240.0.0.1"]


def fake_getaddrinfo(table, calls=None):
    def gai(host, port, family=0, type=0, proto=0, flags=0):
        if calls is not None:
            calls.append(host)
        if host not in table:
            raise socket.gaierror(socket.EAI_NONAME, "not found")
        out = []
        for ip in table[host]:
            if ":" in ip:
                out.append((socket.AF_INET6, socket.SOCK_STREAM, 6, "", (ip, port, 0, 0)))
            else:
                out.append((socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, port)))
        return out
    return gai


class IPPolicyTest(unittest.TestCase):
    def test_ip_literals(self):
        cfg = Cfg()
        for ip in BLOCKED:
            with self.subTest(ip=ip):
                with self.assertRaises(BlockedDestination):
                    netpolicy.resolve_allowed(ip, 443, cfg)
        for ip in ALLOWED:
            with self.subTest(ip=ip):
                self.assertEqual(ipaddress.ip_address(netpolicy.resolve_allowed(ip, 443, cfg)), ipaddress.ip_address(ip))

    def test_bracketed_ipv6_url(self):
        cfg = Cfg()
        _, host, port, _ = netpolicy.check_url("https://[::1]:8443/x", cfg)
        self.assertEqual((host, port), ("::1", 8443))
        with self.assertRaises(BlockedDestination):
            netpolicy.resolve_allowed(host, port, cfg)
        _, host, _, _ = netpolicy.check_url("https://[::ffff:7f00:1]/x", cfg)
        with self.assertRaises(BlockedDestination):
            netpolicy.resolve_allowed(host, 443, cfg)

    def test_resolved_names(self):
        cfg = Cfg()
        calls = []
        table = {"public.example": ["93.184.216.34", "2606:2800:220:1::1"],
                 "mixed.example": ["93.184.216.34", "10.0.0.5"],
                 "metadata.example": ["169.254.169.254"],
                 "v6local.example": ["::1"]}
        with mock.patch.object(netpolicy.socket, "getaddrinfo", fake_getaddrinfo(table, calls)):
            self.assertEqual(netpolicy.resolve_allowed("public.example", 443, cfg), "93.184.216.34")
            self.assertEqual(calls, ["public.example"])   # resolved exactly once
            for host in ("mixed.example", "metadata.example", "v6local.example"):
                with self.subTest(host=host):
                    with self.assertRaises(BlockedDestination):
                        netpolicy.resolve_allowed(host, 443, cfg)
            with self.assertRaises(OSError):
                netpolicy.resolve_allowed("nxdomain.example", 443, cfg)

    def test_hub_and_allow_hosts_exemption(self):
        table = {"hub.lan": [], "nas.lan": [], "other.lan": []}
        for cfg, host in ((Cfg(hub_url="https://Hub.LAN:8443"), "hub.lan"),
                          (Cfg(download_allow_hosts=("nas.lan",)), "nas.lan")):
            for ip in EXEMPT_ALLOWED:
                table[host] = [ip]
                with self.subTest(host=host, ip=ip), \
                        mock.patch.object(netpolicy.socket, "getaddrinfo", fake_getaddrinfo(table)):
                    self.assertEqual(ipaddress.ip_address(netpolicy.resolve_allowed(host, 443, cfg)), ipaddress.ip_address(ip))
            for ip in EXEMPT_BLOCKED:
                table[host] = [ip]
                with self.subTest(host=host, ip=ip), \
                        mock.patch.object(netpolicy.socket, "getaddrinfo", fake_getaddrinfo(table)):
                    with self.assertRaises(BlockedDestination):
                        netpolicy.resolve_allowed(host, 443, cfg)
            # The exemption is per host: another LAN name stays blocked.
            table["other.lan"] = ["192.168.1.5"]
            with mock.patch.object(netpolicy.socket, "getaddrinfo", fake_getaddrinfo(table)):
                with self.assertRaises(BlockedDestination):
                    netpolicy.resolve_allowed("other.lan", 443, cfg)

    def test_hub_exemption_through_check_url(self):
        cfg = Cfg(hub_url="https://hub.lan")
        _, host, port, _ = netpolicy.check_url("https://HUB.lan./f?x=1", cfg)
        self.assertEqual(host, "hub.lan")
        with mock.patch.object(netpolicy.socket, "getaddrinfo", fake_getaddrinfo({"hub.lan": ["192.168.0.2"]})):
            self.assertEqual(netpolicy.resolve_allowed(host, port, cfg), "192.168.0.2")


class CheckUrlTest(unittest.TestCase):
    def test_ok(self):
        cfg = Cfg()
        self.assertEqual(netpolicy.check_url("https://b.example/k/v.gcode?X-Amz-Sig=abc#frag", cfg),
                         ("https", "b.example", 443, "/k/v.gcode?X-Amz-Sig=abc"))
        self.assertEqual(netpolicy.check_url("HTTPS://B.Example:8443", cfg), ("https", "b.example", 8443, "/"))
        self.assertEqual(netpolicy.check_url("https://bücher.example/x", cfg)[1], "xn--bcher-kva.example")

    def test_userinfo_rejected(self):
        cfg = Cfg()
        for url in ("https://user:pw@b.example/x", "https://user@b.example/x", "https://@b.example/x",
                    "https://evil.example\\@10.0.0.1/x"):
            with self.subTest(url=url):
                with self.assertRaises(BlockedDestination):
                    netpolicy.check_url(url, cfg)

    def test_scheme_rules(self):
        cfg = Cfg()
        for url in ("http://b.example/x", "ftp://b.example/x", "file:///etc/passwd", "gopher://b.example/",
                    "//b.example/x", "b.example/x", "javascript:alert(1)"):
            with self.subTest(url=url):
                with self.assertRaises(BlockedDestination):
                    netpolicy.check_url(url, cfg)
        insecure = Cfg(allow_insecure_http=True)
        self.assertEqual(netpolicy.check_url("http://b.example/x", insecure), ("http", "b.example", 80, "/x"))
        with self.assertRaises(BlockedDestination):
            netpolicy.check_url("ftp://b.example/x", insecure)

    def test_bad_hosts_and_ports(self):
        cfg = Cfg()
        for url in ("https:///x", "https://:443/x", "https://b.example:0/x", "https://b.example:65536/x",
                    "https://b.example:abc/x", "https://b.example:/x", "https://b.example/x y",
                    "https://b.example/x\r\nHost: evil", "https://[fe80::1%25eth0]/x", "https://b_ex!ample/x",
                    "https://" + "a" * 64 + ".example/x", "https://b.example/" + "a" * 4096, 42, None, ""):
            with self.subTest(url=url):
                with self.assertRaises(BlockedDestination):
                    netpolicy.check_url(url, cfg)

    def test_redact(self):
        self.assertEqual(netpolicy.redact("https://b.example/k/v.gcode?X-Amz-Signature=SECRET#frag"),
                         "https://b.example/k/v.gcode")
        self.assertEqual(netpolicy.redact("https://u:pw@b.example:8443/p?q"), "https://b.example:8443/p")
        self.assertEqual(netpolicy.redact(None), "<invalid url>")
        self.assertEqual(netpolicy.redact("https://[::1/x"), "<invalid url>")


# -- real servers on 127.0.0.1 --------------------------------------------------

class _Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        self.server.requests.append((self.path, self.headers.get("Host")))
        if self.path.startswith("/ok"):
            body = b"hello world"
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        elif self.path.startswith("/redirect"):
            self.send_response(302)
            self.send_header("Location", "/ok")
            self.send_header("Content-Length", "0")
            self.end_headers()
        else:
            body = b"SECRET-BODY"
            self.send_response(403)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    def log_message(self, *args):
        pass


def start_server(ssl_ctx=None):
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    srv.daemon_threads = True
    srv.requests = []
    if ssl_ctx is not None:
        srv.socket = ssl_ctx.wrap_socket(srv.socket, server_side=True)
    t = threading.Thread(target=srv.serve_forever, args=(0.05,), daemon=True)
    t.start()
    return srv


def pin_to_loopback(cfg):
    """Stand-in resolver: allow-listed hosts resolve to 127.0.0.1 (loopback is otherwise never allowed)."""
    def resolve(host, port, c):
        assert host in cfg.download_allow_hosts, host
        return ["127.0.0.1"]
    return mock.patch.object(netpolicy, "resolve_allowed_all", resolve)


class PlainHTTPTest(unittest.TestCase):
    def setUp(self):
        self.srv = start_server()
        self.port = self.srv.server_address[1]
        self.addCleanup(self.srv.server_close)
        self.addCleanup(self.srv.shutdown)

    def test_dials_vetted_ip_and_sends_hostname(self):
        cfg = Cfg(allow_insecure_http=True, download_allow_hosts=("files.invalid",))
        with pin_to_loopback(cfg):
            r = netpolicy.open_get("http://files.invalid:%d/ok?sig=1" % self.port, cfg, timeout=5)
            try:
                self.assertEqual(r.read(100), b"hello world")
                self.assertEqual(r.getheader("Content-Length"), "11")
            finally:
                r.close()
        self.assertEqual(self.srv.requests, [("/ok?sig=1", "files.invalid:%d" % self.port)])

    def test_redirect_not_followed_and_body_not_leaked(self):
        cfg = Cfg(allow_insecure_http=True, download_allow_hosts=("files.invalid",))
        with pin_to_loopback(cfg):
            with self.assertRaises(BadResponse) as cm:
                netpolicy.open_get("http://files.invalid:%d/redirect" % self.port, cfg, timeout=5)
            self.assertEqual(str(cm.exception), "http 302")
            with self.assertRaises(BadResponse) as cm:
                netpolicy.open_get("http://files.invalid:%d/denied" % self.port, cfg, timeout=5)
            self.assertEqual(str(cm.exception), "http 403")
        self.assertEqual([p for p, _ in self.srv.requests], ["/redirect", "/denied"])

    def test_http_refused_without_allow_insecure(self):
        cfg = Cfg(download_allow_hosts=("files.invalid",))
        with pin_to_loopback(cfg):
            with self.assertRaises(BlockedDestination):
                netpolicy.open_get("http://files.invalid:%d/ok" % self.port, cfg, timeout=5)
        self.assertEqual(self.srv.requests, [])

    def test_loopback_refused_by_real_policy(self):
        cfg = Cfg(allow_insecure_http=True, download_allow_hosts=("127.0.0.1", "localhost"))
        for url in ("http://127.0.0.1:%d/ok", "http://[::1]:%d/ok", "http://localhost:%d/ok"):
            with self.subTest(url=url):
                with self.assertRaises(BlockedDestination):
                    netpolicy.open_get(url % self.port, cfg, timeout=5)
        self.assertEqual(self.srv.requests, [])


def _make_cert(dirname):
    if not shutil.which("openssl"):
        return None
    key, cert = os.path.join(dirname, "key.pem"), os.path.join(dirname, "cert.pem")
    try:
        subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-keyout", key, "-out", cert,
                        "-days", "1", "-subj", "/CN=localhost", "-addext", "subjectAltName=DNS:localhost"],
                       check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=60)
    except (OSError, subprocess.SubprocessError):
        return None
    return key, cert


class TLSTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp()
        cls.pair = _make_cert(cls.tmp)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def setUp(self):
        if self.pair is None:
            self.skipTest("openssl CLI not available to make a test certificate")
        key, cert = self.pair
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(cert, key)
        self.sni = []
        ctx.sni_callback = lambda sock, name, c: self.sni.append(name)
        self.srv = start_server(ctx)
        self.port = self.srv.server_address[1]
        self.addCleanup(self.srv.server_close)
        self.addCleanup(self.srv.shutdown)
        self.cfg = Cfg(ca=cert, download_allow_hosts=("localhost", "wrong.invalid"))

    def test_verified_get_uses_sni_and_host(self):
        with pin_to_loopback(self.cfg):
            r = netpolicy.open_get("https://localhost:%d/ok" % self.port, self.cfg, timeout=5)
            try:
                self.assertEqual(r.read(64), b"hello world")
            finally:
                r.close()
        self.assertEqual(self.sni, ["localhost"])
        self.assertEqual(self.srv.requests, [("/ok", "localhost:%d" % self.port)])

    def test_redirect_not_followed(self):
        with pin_to_loopback(self.cfg):
            with self.assertRaises(BadResponse) as cm:
                netpolicy.open_get("https://localhost:%d/redirect" % self.port, self.cfg, timeout=5)
        self.assertEqual(str(cm.exception), "http 302")
        self.assertEqual([p for p, _ in self.srv.requests], ["/redirect"])

    def test_hostname_mismatch_fails_verification(self):
        with pin_to_loopback(self.cfg):
            with self.assertRaises(ssl.SSLError) as cm:
                netpolicy.open_get("https://wrong.invalid:%d/ok" % self.port, self.cfg, timeout=5)
        self.assertIsInstance(cm.exception, ssl.CertificateError)
        self.assertEqual(self.srv.requests, [])

    def test_untrusted_ca_fails_verification(self):
        other = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, other, True)
        pair = _make_cert(other)
        cfg = Cfg(ca=pair[1], download_allow_hosts=("localhost",))
        with pin_to_loopback(cfg):
            with self.assertRaises(ssl.CertificateError):
                netpolicy.open_get("https://localhost:%d/ok" % self.port, cfg, timeout=5)


if __name__ == "__main__":
    unittest.main()


class FamilyTests(unittest.TestCase):
    def test_ipv6_left_out_when_unusable_but_still_checked(self):
        import socket as _s
        from unittest import mock
        from ocremote.config import Config
        cfg = Config()
        infos = [(_s.AF_INET6, _s.SOCK_STREAM, 6, "", ("2606:4700::1", 443, 0, 0)),
                 (_s.AF_INET, _s.SOCK_STREAM, 6, "", ("93.184.216.34", 443))]
        with mock.patch.object(netpolicy.socket, "getaddrinfo", return_value=infos), \
                mock.patch.object(netpolicy, "_family_usable", side_effect=lambda f: f == _s.AF_INET):
            self.assertEqual(netpolicy.resolve_allowed_all("cdn.example", 443, cfg), ["93.184.216.34"])
        bad = [(_s.AF_INET6, _s.SOCK_STREAM, 6, "", ("::1", 443, 0, 0))] + infos[1:]
        with mock.patch.object(netpolicy.socket, "getaddrinfo", return_value=bad), \
                mock.patch.object(netpolicy, "_family_usable", side_effect=lambda f: f == _s.AF_INET):
            with self.assertRaises(netpolicy.BlockedDestination):
                netpolicy.resolve_allowed_all("cdn.example", 443, cfg)

    def test_dial_falls_through_to_next_address(self):
        from unittest import mock
        calls = []
        def fake(addr, timeout):
            calls.append(addr[0])
            if addr[0] == "192.0.2.1":
                raise OSError("unreachable")
            return "sock"
        with mock.patch.object(netpolicy.socket, "create_connection", side_effect=fake):
            self.assertEqual(netpolicy._dial(["192.0.2.1", "93.184.216.34"], 443, 5), "sock")
        self.assertEqual(calls, ["192.0.2.1", "93.184.216.34"])
