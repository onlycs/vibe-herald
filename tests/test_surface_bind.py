"""Where the view and paste pages listen, and the view page's relay to the
live screen (websockify stays on loopback; /vnc/ on the view port reaches it)."""
import importlib.machinery
import importlib.util
import os
import pathlib
import socket
import sys
import threading
import unittest
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "lib"))
from herald import bindaddr, config  # noqa: E402


def load(name):
    loader = importlib.machinery.SourceFileLoader(name.replace("-", "_"), str(ROOT / "bin" / name))
    module = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
    loader.exec_module(module)
    return module


class Resolve(unittest.TestCase):
    def test_values(self):
        r = bindaddr.resolve
        self.assertEqual(r(None), "127.0.0.1")
        self.assertEqual(r("loopback"), "127.0.0.1")
        self.assertEqual(r("0.0.0.0"), "0.0.0.0")
        self.assertEqual(r("::"), "::")
        self.assertEqual(r("10.42.1.7"), "10.42.1.7")
        self.assertEqual(r("100.101.102.103"), "100.101.102.103", "a tailnet address")
        for public in ("8.8.8.8", "1.1.1.1", "2606:4700::1111"):
            with self.assertRaises(ValueError):
                r(public)
        with self.assertRaises(ValueError):
            r("example.com")

    def test_pod(self):
        with mock.patch.dict(os.environ, {"POD_IP": "10.42.0.9"}):
            self.assertEqual(bindaddr.resolve("pod"), "10.42.0.9")
        with mock.patch.dict(os.environ, {"POD_IP": "8.8.4.4"}), self.assertRaises(ValueError):
            bindaddr.resolve("pod")

    def test_env_overrides_config(self):
        with mock.patch.object(config, "get", return_value="10.0.0.2"):
            self.assertEqual(bindaddr.for_surface("browser_view"), "10.0.0.2")
            with mock.patch.dict(os.environ, {"HERALD_SURFACES_BIND": "0.0.0.0"}):
                self.assertEqual(bindaddr.for_surface("secret_intake"), "0.0.0.0")


class Upstream(BaseHTTPRequestHandler):
    """Stands in for websockify: a static file, and an upgrade that echoes."""
    seen = []

    def log_message(self, *a):
        pass

    def do_GET(self):
        Upstream.seen.append(self.path)
        if (self.headers.get("Upgrade") or "").lower() == "websocket":
            self.send_response(101)
            self.send_header("Upgrade", "websocket")
            self.send_header("Connection", "Upgrade")
            self.end_headers()
            self.wfile.flush()
            data = self.connection.recv(100)
            self.connection.sendall(b"echo:" + data)
            return
        body = b"<title>noVNC</title>"
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def serve(handler, host="127.0.0.1"):
    srv = bindaddr.server(host, 0, handler) if handler is not Upstream else ThreadingHTTPServer((host, 0), handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


class ViewRelay(unittest.TestCase):
    def setUp(self):
        self.mod = load("herald-browser")
        self.up = serve(Upstream)
        self.view = serve(self.mod.Handler)
        self.port = self.view.server_address[1]
        real = config.get
        self.patches = [
            mock.patch.object(self.mod.browse, "ws_port", return_value=self.up.server_address[1]),
            mock.patch.object(config, "get", side_effect=lambda k, d=None:
                              "/vnc" if k == "surfaces.browser_view.vnc_path" else real(k, d)),
        ]
        for p in self.patches:
            p.start()
        Upstream.seen = []

    def tearDown(self):
        for p in self.patches:
            p.stop()
        self.view.shutdown()
        self.up.shutdown()

    def test_health_and_unknown(self):
        base = f"http://127.0.0.1:{self.port}"
        self.assertEqual(urllib.request.urlopen(base + "/healthz").read(), b"ok")
        with self.assertRaises(urllib.error.HTTPError) as caught:
            urllib.request.urlopen(base + "/v/not-a-token")
        self.assertEqual(caught.exception.code, 404)

    def test_static_files_are_relayed_with_the_prefix_off(self):
        body = urllib.request.urlopen(f"http://127.0.0.1:{self.port}/vnc/vnc.html?x=1").read()
        self.assertEqual(body, b"<title>noVNC</title>")
        self.assertEqual(Upstream.seen, ["/vnc.html?x=1"])
        self.assertIsNotNone(self.mod.Handler._vnc_path)

    def test_websocket_is_relayed_both_ways(self):
        with socket.create_connection(("127.0.0.1", self.port), timeout=5) as c:
            c.sendall(b"GET /vnc/websockify?token=abc HTTP/1.1\r\nHost: x\r\nUpgrade: websocket\r\n"
                      b"Connection: Upgrade\r\n\r\n")
            head = b""
            while b"\r\n\r\n" not in head:
                head += c.recv(1024)
            self.assertIn(b"101", head.split(b"\r\n")[0])
            c.sendall(b"hello")
            got = head.split(b"\r\n\r\n", 1)[1]
            while not got.endswith(b"hello"):
                got += c.recv(1024)
        self.assertEqual(got, b"echo:hello")
        self.assertEqual(Upstream.seen, ["/websockify?token=abc"])

    def test_paths_that_only_look_like_the_prefix_are_not_relayed(self):
        with self.assertRaises(urllib.error.HTTPError):
            urllib.request.urlopen(f"http://127.0.0.1:{self.port}/vncx/vnc.html")
        self.assertEqual(Upstream.seen, [])


class SecretsPage(unittest.TestCase):
    def test_health(self):
        mod = load("herald-secrets")
        srv = serve(mod.Handler)
        try:
            body = urllib.request.urlopen(f"http://127.0.0.1:{srv.server_address[1]}/healthz").read()
            self.assertEqual(body, b"ok")
        finally:
            srv.shutdown()


if __name__ == "__main__":
    unittest.main()
