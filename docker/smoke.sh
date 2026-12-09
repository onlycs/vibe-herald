#!/usr/bin/env bash
# Smoke-test a built image: the browser sign-in view and the secret page come
# up under the supervisor (no systemd) once their URLs are set, bound for a
# pod (0.0.0.0), with x11vnc and websockify kept on loopback.
#
#   docker/smoke.sh <image>
set -euo pipefail
IMAGE=${1:?image}
NAME=herald-smoke-$$
DIR=$(mktemp -d)
chmod 755 "$DIR"
cat > "$DIR/config.json" <<'EOF'
{"surfaces": {"browser_view": {"url": "https://view.smoke.invalid", "bind": "0.0.0.0"},
              "secret_intake": {"url": "https://paste.smoke.invalid", "bind": "0.0.0.0"}}}
EOF
chmod 644 "$DIR/config.json"
cleanup() { docker logs "$NAME" 2>&1 | tail -30 || true; docker rm -f "$NAME" >/dev/null 2>&1 || true; rm -rf "$DIR"; }
trap cleanup EXIT

docker run -d --name "$NAME" -e HERALD_CONFIG_OVERLAY=/etc/herald/config.json \
  -v "$DIR:/etc/herald:ro" "$IMAGE" >/dev/null

inside() { docker exec "$NAME" "$@"; }
inside bash -c 'command -v x11vnc websockify Xvfb && test -f /usr/share/novnc/vnc.html'

code() { inside curl -s -o /dev/null -m 5 -w '%{http_code}' "$1" || true; }
for _ in $(seq 1 60); do
  [ "$(code http://127.0.0.1:8793/healthz)" = 200 ] && [ "$(code http://127.0.0.1:6093/vnc.html)" = 200 ] && break
  sleep 3
done
IP=$(docker inspect -f '{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}' "$NAME")
fail=0
check() { got=$(code "$2"); echo "$1 $2 -> $got (want $3)"; [ "$got" = "$3" ] || fail=1; }
check view   http://127.0.0.1:8793/healthz 200
check paste  http://127.0.0.1:8792/healthz 200
check novnc  http://127.0.0.1:6093/vnc.html 200
check relay  http://127.0.0.1:8793/vnc/vnc.html 200
check view   "http://$IP:8793/healthz" 200
check paste  "http://$IP:8792/healthz" 200
check token  "http://$IP:8793/v/not-a-token" 404
# Off loopback only the two token-guarded pages answer.
got=$(code "http://$IP:6093/vnc.html"); echo "websockify on $IP:6093 -> $got (want 000)"; [ "$got" = 000 ] || fail=1
inside bash -c "exec 3<>/dev/tcp/$IP/5993" 2>/dev/null && { echo "x11vnc answers on $IP:5993 (want closed)"; fail=1; } || echo "x11vnc on $IP:5993 -> closed"
inside /opt/herald/venv/bin/python /opt/herald/docker/smoke_view.py "$IP" || fail=1
[ "$fail" = 0 ] && echo "smoke: ok" || { echo "smoke: FAILED"; exit 1; }
