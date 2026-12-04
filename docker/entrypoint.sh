#!/usr/bin/env bash
# The container's entrypoint. The program is in the image (/opt/herald); the
# person is in the volume ($HERALD_HOME under /home/herald). Every start:
#
#   1. make the volume's directories (first start creates them)
#   2. setup/container_defaults.py: MCP tokens, fork mode, bundled extension
#      defaults and launchers, and the supervisor's on-switch (unless
#      HERALD_AUTOSTART=0)
#   3. hand over to the supervisor, which runs herald-mcp, signal-cli, the
#      chat bridge, the collectors and the cycles
set -euo pipefail

PY=/opt/herald/venv/bin/python
mkdir -p "$HERALD_HOME" "$HOME/.local/bin"
chmod 700 "$HERALD_HOME"

"$PY" /opt/herald/setup/container_defaults.py || true

exec "$PY" /opt/herald/bin/herald-supervisor
