# vibe-herald in a container

This fork runs only as a container. [`deploy/README.md`](../deploy/README.md)
is the full reference (every variable, secret, port, path and probe); this page
explains how the image differs from upstream Herald's.

## The image holds the program

Upstream's image was an operating system and nothing else: the first start
cloned a release into the volume and `herald update` fast-forwarded it there.
This image (`docker/Dockerfile`, published as `ghcr.io/onlycs/vibe-herald`)
holds the checkout at `/opt/herald` with its virtualenv, plus signal-cli's
native build, Playwright with its Chromium (for `herald browse`) and
Bitwarden's `bw` CLI (for the bitwarden extension). The volume, mounted at `/home/herald`, holds only the person:
`HERALD_HOME` (`/home/herald/.herald`: config, secrets, the ledger) and
signal-cli's account data under it.

So an update is a new image. The entrypoint sets `mode: fork` on first start,
which turns off upstream's fast-forward updates and lets Herald edit its own
copy; such edits are lost when the image is replaced unless they were pushed.

No model CLI is installed. Turns run on the OpenCode server
(`HERALD_OPENCODE_URL`), and its sessions reach this container's files through
`bin/herald-mcp` on port 8790. See "The OpenCode engine" in
[`architecture.md`](architecture.md).

## What runs

`bin/herald-supervisor` is the main process (under `tini`). It runs the job
table from `setup/services.py`: `herald-mcp`, the signal-cli daemon and the
chat bridge (once configured), the collectors every thirty minutes, the cycles
at their times in the configured timezone, and bundled extensions' manifest
jobs. Before it starts, `setup/container_defaults.py` generates the MCP tokens,
writes extension defaults and switches the supervisor on (`HERALD_AUTOSTART=0`
leaves it off until `herald services enable`).

There is no watchdog: a job that exits is restarted, one that hangs is not.
The healthcheck (`herald-supervisor --healthy`, the same as `herald health`)
fails when the supervisor stops ticking, a job crash-loops, the database will
not open, no source has been read in three hours, disk is short, or the
OpenCode server is unreachable or refuses the password.

## Trying it locally

```bash
OPENCODE_SERVER_PASSWORD=... docker compose -f docker/compose.yml up -d --build
docker exec -it herald herald doctor
```

`docker/compose.yml` publishes the setup page and the MCP port on loopback only
and expects an OpenCode server reachable from the container.

## What does not work in it

The browser runs headless until `surfaces.browser_view.url` is set. Then the
supervisor runs `bin/herald-browser` (and `bin/herald-secrets` once
`surfaces.secret_intake.url` is set; neither needs systemd): the profile
browser moves into Xvfb, x11vnc and websockify/noVNC (all in the image) serve
its screen on 127.0.0.1, and the view page on 8793 relays `/vnc/` to them. In
a pod set `surfaces.browser_view.bind` and `surfaces.secret_intake.bind` to
`0.0.0.0` so a Service reaches 8793 and 8792; see deploy/README.md for what to
expose (privately).

Private sessions have no bubblewrap sandbox unless the pod allows user
namespaces; the private shell then accepts only read-only commands (see
`lib/herald/mcpserver.py`). iMessage, `herald root` (removed in this fork) and
systemd units shipped by extensions do not apply.
