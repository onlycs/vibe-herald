"""Where a token-guarded page (the browser view, the secret paste page) listens.

Both pages bind to 127.0.0.1 by default, and on a machine `tailscale serve` or
a local reverse proxy puts them in front of the user's phone. In a Kubernetes
pod nothing outside the pod can reach loopback, so the ingress or Service needs
the page on the pod's own address. `surfaces.<page>.bind` says which:

    "127.0.0.1" / "loopback"   (default) only this machine
    "pod"                      the pod's IP: $POD_IP (downward API), else the
                               address the hostname resolves to
    "0.0.0.0" / "::"           every interface of the pod
    an address                 that address, if it is loopback or private

`HERALD_SURFACES_BIND` overrides both pages' setting. A public address is
refused: these pages are reached through something that terminates TLS and
decides who may connect (an ingress on a private network, a tailnet), never
by binding a public interface. Every route still needs its one-time token.
"""
from __future__ import annotations

import ipaddress
import os
import socket

from . import config

CGNAT = ipaddress.ip_network("100.64.0.0/10")        # Tailscale's addresses


def _allowed(addr: str) -> bool:
    ip = ipaddress.ip_address(addr)
    if ip.is_unspecified or ip.is_loopback or ip.is_private or ip.is_link_local:
        return True
    return ip.version == 4 and ip in CGNAT


def resolve(value) -> str:
    """The address to bind for a setting value. ValueError if public or unknown."""
    v = str(value or "").strip().lower()
    if v in ("", "loopback", "localhost", "127.0.0.1"):
        return "127.0.0.1"
    if v == "pod":
        addr = os.environ.get("POD_IP", "").strip()
        if not addr:
            try:
                addr = socket.gethostbyname(socket.gethostname())
            except OSError as e:
                raise ValueError(f"bind 'pod': no POD_IP and the hostname does not resolve ({e})") from None
        v = addr
    try:
        ok = _allowed(v)
    except ValueError:
        raise ValueError(f"bind {value!r} is not an address, 'pod' or 'loopback'") from None
    if not ok:
        raise ValueError(f"refusing to bind {v}: a public address. Bind loopback, the pod's "
                         "address or 0.0.0.0 inside a private network, and put an ingress in front")
    return v


def server(host: str, port: int, handler):
    """A threaded HTTP server on (host, port), IPv6 when the host is one."""
    from http.server import ThreadingHTTPServer  # noqa: PLC0415

    class Server(ThreadingHTTPServer):
        daemon_threads = True
        address_family = socket.AF_INET6 if ":" in host else socket.AF_INET
    return Server((host, port), handler)


def for_surface(name: str) -> str:
    """The bind address of `surfaces.<name>` (browser_view, secret_intake)."""
    return resolve(os.environ.get("HERALD_SURFACES_BIND") or config.get(f"surfaces.{name}.bind"))
