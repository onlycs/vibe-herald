#!/usr/bin/env python3
"""Make the bundled extensions this install runs by default real, at start.

`config/defaults.json` turns canvas, umd, transit and purelymail on (and their
capabilities), so `herald collect` and the supervisor see them with no step
at all. Two things only happen when an extension is installed or enabled by
hand, and a bundled one is never installed:

1. the setting defaults its manifest declares (`canvas.base_url`,
   `calendars.write.campus_event`, ...) are written into the user's
   config.json, never over a value already there; and
2. `extensions.sync()` links its skills where sessions load them and writes
   a launcher for each of its commands (`herald-canvas`, `herald-transit`)
   into `extensions.bin_dir` (default `~/.local/bin`).

This does both, for every enabled extension. It is idempotent and cheap, so
the container entrypoint runs it on every start, before the supervisor:

    python setup/container_defaults.py

It also makes sure the two tokens Herald's MCP server (`bin/herald-mcp`)
needs exist in secrets.json (`mcp.token`, `mcp.private_token`). Herald both
serves the MCP endpoint and registers it with the OpenCode server, so nobody
has to supply these; an environment variable (`HERALD_MCP_TOKEN`,
`HERALD_MCP_PRIVATE_TOKEN`) overrides each.

It never fails the start: a problem is printed and it exits 0, because a
missing launcher is not a reason for the whole agent to be down. It prints
what each extension still needs (secrets and settings nobody has given it).
"""

from __future__ import annotations

import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "lib"))

from herald import config, extensions  # noqa: E402


def ensure_mcp_tokens() -> list[str]:
    """Generate the MCP server's bearer tokens once. Returns the keys written."""
    import secrets  # noqa: PLC0415
    written = []
    for key in ("mcp.token", "mcp.private_token"):
        if not config.secret(key):
            config.set_secret(key, secrets.token_urlsafe(32))
            written.append(key)
    return written


def container_mode() -> list[str]:
    """In the image the program is updated by pulling a new image, never by
    `git` inside the container, and Herald may edit its own copy. That is
    `fork` mode; tracking mode would try to fast-forward to upstream tags.
    Written only if the user never chose a mode."""
    import json  # noqa: PLC0415
    try:
        user = json.loads(config.CONFIG_PATH.read_text())
    except (OSError, ValueError):
        user = {}
    if "mode" in user:
        return []
    config.set_user("mode", "fork")
    return ["mode=fork"]


def autostart() -> bool:
    """Switch the supervisor on without the wizard's last step, unless
    HERALD_AUTOSTART=0. A headless deployment has nobody to click it."""
    import os  # noqa: PLC0415
    if os.environ.get("HERALD_AUTOSTART", "1") != "1":
        return False
    sys.path.insert(0, str(ROOT))
    from setup import services  # noqa: PLC0415
    marker = services.supervisor_marker()
    if marker.exists():
        return False
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.touch()
    return True


def main() -> int:
    config.HOME.mkdir(parents=True, exist_ok=True)
    for step in (container_mode, autostart):
        try:
            done = step()
            if done:
                print(f"container defaults: {step.__name__}: {done}")
        except Exception as exc:  # noqa: BLE001 -- never block the start
            print(f"container defaults: {step.__name__} failed: {exc}")
    try:
        made = ensure_mcp_tokens()
        if made:
            print(f"container defaults: generated {', '.join(made)} for herald-mcp")
    except Exception as exc:  # noqa: BLE001 -- never block the start
        print(f"container defaults: could not write MCP tokens: {exc}")
    for ext in extensions.enabled():
        try:
            written = extensions.apply_defaults(ext)
        except Exception as exc:  # noqa: BLE001 -- never block the start
            print(f"container defaults: {ext.name}: could not write defaults: {exc}")
            continue
        if written:
            print(f"container defaults: {ext.name}: set {', '.join(written)}")
        needed = ext.settings_needed()
        if needed:
            print(f"container defaults: {ext.name} still needs "
                  + ", ".join(f"{key} ({kind})" for key, kind in needed))
    try:
        report = extensions.sync()
    except Exception as exc:  # noqa: BLE001
        print(f"container defaults: extension sync failed: {exc}")
        return 0
    linked = report["commands_linked"] + report["skills_linked"]
    if linked:
        print(f"container defaults: linked {', '.join(linked)}")
    for name in report["commands_skipped"]:
        print(f"container defaults: {name} exists and is not Herald's; left alone")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
