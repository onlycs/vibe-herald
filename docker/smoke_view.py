"""Inside the image: a sign-in link's token reaches the live screen through the
view port, and a wrong token does not. Run by docker/smoke.sh."""
import base64
import os
import socket
import sys

sys.path.insert(0, "/opt/herald/lib")
from herald import browse, browse_daemon  # noqa: E402

host = sys.argv[1] if len(sys.argv) > 1 else "127.0.0.1"
r = browse_daemon.request({"cmd": "open", "url": "data:text/html,<h1>smoke</h1>", "session": "smoke",
                           "timeout": 90}, timeout=120)
assert r.get("ok"), r
tab = r["out"].split()[1]
token = browse.new_view(tab, "image smoke test", 5)
assert browse.vnc_enabled(), "x11vnc/websockify/noVNC not found"


def ws(tok: str) -> bytes:
    c = socket.create_connection((host, 8793), timeout=15)
    key = base64.b64encode(os.urandom(16)).decode()
    c.sendall((f"GET /vnc/websockify?token={tok} HTTP/1.1\r\nHost: smoke\r\nUpgrade: websocket\r\n"
               f"Connection: Upgrade\r\nSec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n"
               "Sec-WebSocket-Protocol: binary\r\n\r\n").encode())
    data = b""
    try:
        while b"RFB 003" not in data and len(data) < 8192:
            chunk = c.recv(4096)
            if not chunk:
                break
            data += chunk
    except socket.timeout:
        pass
    c.close()
    return data


good, bad = ws(token), ws("not-a-token")
print("token:", good.split(b"\r\n")[0].decode(), "RFB" if b"RFB 003" in good else "no RFB")
print("wrong token:", "RFB (BAD)" if b"RFB 003" in bad else "refused")
browse_daemon.request({"cmd": "close", "tabs": [tab], "session": "smoke", "timeout": 30}, timeout=60)
sys.exit(0 if b"RFB 003" in good and b"RFB 003" not in bad else 1)
