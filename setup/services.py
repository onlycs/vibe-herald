"""Running Herald in the background, on either platform.

An agent that only runs when someone types a command is a command-line tool. The
whole proposition -- a digest that is waiting when you wake up, a deadline that
reaches you the hour it is found -- depends on something scheduling it, and that
something is different on the two platforms this supports.

**Linux: systemd user units.** The unit files in `systemd/` are templates:
`{{ROOT}}` for the checkout, `{{HOME}}` for $HERALD_HOME (so an extension's unit
can name its own files), `%h`
for the home directory (systemd's own). They used to hardcode `%h/herald`, which
worked exactly as long as everyone kept Herald in the same place.

**macOS: launchd agents.** Generated here rather than templated, because a plist
is XML and a timer is a different shape: `StartInterval` for a period,
`StartCalendarInterval` for a wall-clock time. macOS also has no `linger`
concept -- a LaunchAgent runs when the user is logged in, which for a laptop is
what people expect.

The awkward truth about a laptop, said in the setup rather than discovered
later: a Mac that is asleep at 06:30 does not run the 06:30 job. launchd fires
it when the machine wakes, so the digest arrives late rather than never.
"""

from __future__ import annotations

import getpass
import os
import pathlib
import platform
import plistlib
import shutil
import subprocess

from herald import config, extensions, secretintake

SYSTEMD_DIR = pathlib.Path.home() / ".config" / "systemd" / "user"
LAUNCHD_DIR = pathlib.Path.home() / "Library" / "LaunchAgents"
LABEL_PREFIX = "com.herald"


def platform_name() -> str:
    from .engine import in_container  # noqa: PLC0415
    if in_container():
        return "container"
    return {"Linux": "systemd", "Darwin": "launchd"}.get(platform.system(), "none")


def render(text: str) -> str:
    return (text.replace("{{ROOT}}", str(config.ROOT))
                .replace("{{HOME}}", str(config.HOME))
                .replace("{{BROWSER_MEMORY_MAX}}", str(config.get("browser.memory_max", "6G")))
                .replace("{{BROWSER_WORKER_MEMORY_MAX}}", str(config.get("browser.worker_memory_max", "3G"))))


def unit_sources() -> list[pathlib.Path]:
    """Every unit template, Herald's own and every enabled extension's."""
    out = sorted([*(config.ROOT / "systemd").glob("herald-*"),
                  *(config.ROOT / "systemd").glob("herald.slice")])
    for ext in extensions.enabled():
        out += ext.units()
    return out


# --------------------------------------------------------------------------
# Linux

class ForeignInstall(RuntimeError):
    """Installed units belong to a different checkout.

    Unit names are global to the user, so a second Herald installing its jobs
    would silently take over the first one's -- and the first one would keep
    running, from a directory nothing points at any more. Found by rehearsing a
    fresh install on a machine that already had one.
    """


def foreign_units() -> list[tuple[str, str]]:
    """(unit, the ROOT it points at) for installed units belonging elsewhere."""
    out = []
    if not SYSTEMD_DIR.is_dir():
        return out
    ours = str(config.ROOT)
    for live in sorted(SYSTEMD_DIR.glob("herald-*")):
        text = live.read_text()
        for line in text.splitlines():
            if line.startswith(("ExecStart=", "WorkingDirectory=")):
                value = line.split("=", 1)[1].strip()
                # systemd's own specifiers survive in a unit that was installed
                # before these became templates. Expand the one that matters
                # rather than reporting `%h/herald` as a foreign checkout.
                value = value.replace("%h", str(pathlib.Path.home()))
                # ExecStart may be "<python> <script>"; either way the first
                # path is inside whichever checkout installed it.
                root = value.split()[0] if line.startswith("ExecStart=") else value
                if "/herald" in root and not root.startswith(ours):
                    out.append((live.name, root))
                break
    return out


def install_systemd(force: bool = False) -> list[str]:
    if not force and (foreign := foreign_units()):
        raise ForeignInstall(
            "these installed units belong to a different Herald checkout:\n  "
            + "\n  ".join(f"{name} -> {root}" for name, root in foreign[:5])
            + "\n\nUnit names are global to your account, so installing over them "
              "would take over that install's jobs while it kept running from a "
              "directory nothing points at. Stop and remove the other one first, "
              "or pass --force if this checkout is meant to replace it.")
    SYSTEMD_DIR.mkdir(parents=True, exist_ok=True)
    written = []
    rendered = {source.name: render(source.read_text()) for source in unit_sources()}
    rendered.update(extension_units())
    for name, text in rendered.items():
        target = SYSTEMD_DIR / name
        if not target.exists() or target.read_text() != text:
            target.write_text(text)
            written.append(name)
    subprocess.run(["systemctl", "--user", "daemon-reload"], check=False)
    return written


#: unit -> what it is for, and whether it is on by default
SYSTEMD_UNITS = [
    ("herald-collect.timer", "ingestion, every 30 minutes", True),
    ("herald-cycle-dawn.timer", "the morning digest", True),
    ("herald-cycle-scout.timer", "opportunities, twice a day", True),
    ("herald-signal.service", "signal-cli's daemon for Signal", None),  # if Signal is configured
    ("herald-chat.service", "the chat bridge (Signal, Matrix)", None),  # if configured
    ("herald-brain.service", "optional Claude Remote Control", False),
    ("herald-watchdog.timer", "restarts anything that stops working", True),
    ("herald-secrets.service", "the page a secret is pasted into", False),  # if a URL is set
    ("herald-browser.service", "the signed-in browser and its phone view", False),  # if a URL is set
    ("herald-browse-daemon.service", "the one connection to the browsers, for every agent", False),  # if Playwright is installed
    ("herald-browser-review.service", "isolated application review groups", False),
    ("herald-debug.service", "private session observatory", False),
]


def enable_systemd(units: list[str]) -> list[tuple[str, bool, str]]:
    out = []
    for unit in units:
        r = subprocess.run(["systemctl", "--user", "enable", "--now", unit],
                           capture_output=True, text=True)
        out.append((unit, r.returncode == 0, (r.stderr or "").strip()[:200]))
    return out


def enable_linger() -> tuple[bool, str]:
    """Keep the units running when nobody is logged in.

    Needs root, which is the one place setup cannot do it for them. Reported
    rather than attempted silently: a wizard that prompts for a sudo password is
    a wizard nobody should trust.
    """
    user = getpass.getuser()
    r = subprocess.run(["loginctl", "show-user", user, "-p", "Linger", "--value"],
                       capture_output=True, text=True)
    if r.stdout.strip() == "yes":
        return True, "already on"
    return False, f"sudo loginctl enable-linger {user}"


# --------------------------------------------------------------------------
# macOS

def _plist(label: str, args: list[str], *, interval: int | None = None,
           calendar: list[dict] | None = None, keepalive: bool = False,
           run_at_load: bool = False) -> dict:
    out = {
        "Label": label,
        "ProgramArguments": args,
        "WorkingDirectory": str(config.ROOT),
        "EnvironmentVariables": {
            "HOME": str(pathlib.Path.home()),
            "PATH": f"{pathlib.Path.home()}/.local/bin:/opt/homebrew/bin:"
                    f"/usr/local/bin:/usr/bin:/bin",
            "PYTHONUNBUFFERED": "1",
            "HERALD_HOME": str(config.HOME),
            "HERALD_ROOT": str(config.ROOT),
        },
        "StandardOutPath": str(config.LOGS / f"{label}.log"),
        "StandardErrorPath": str(config.LOGS / f"{label}.log"),
    }
    if interval:
        out["StartInterval"] = interval
    if calendar:
        out["StartCalendarInterval"] = calendar
    if keepalive:
        out["KeepAlive"] = True
        out["RunAtLoad"] = True
    if run_at_load:
        out["RunAtLoad"] = True
    return out


def launchd_jobs() -> dict[str, dict]:
    herald = str(config.ROOT / "bin" / "herald")
    python = config.python()
    jobs = {
        f"{LABEL_PREFIX}.collect": _plist(
            f"{LABEL_PREFIX}.collect", [herald, "collect"], interval=1800),
        f"{LABEL_PREFIX}.dawn": _plist(
            f"{LABEL_PREFIX}.dawn", [herald, "cycle", "dawn"],
            calendar=[{"Hour": 6, "Minute": 30}]),
        f"{LABEL_PREFIX}.scout": _plist(
            f"{LABEL_PREFIX}.scout", [herald, "cycle", "scout"],
            calendar=[{"Hour": 8, "Minute": 15}, {"Hour": 16, "Minute": 45}]),
        # signal-cli's daemon comes before the bridge, which reads its events.
        f"{LABEL_PREFIX}.signal": _plist(
            f"{LABEL_PREFIX}.signal", [herald, "chat", "signal-daemon"], keepalive=True),
        f"{LABEL_PREFIX}.chat": _plist(
            f"{LABEL_PREFIX}.chat",
            [python, str(config.ROOT / "bin" / "herald-chat")], keepalive=True),
        # The brain lives in a tmux session; `ensure` starts it if it is not
        # there and restarts it if claude has died inside it. Run at load and
        # every five minutes, it is the brain's launcher and its watchdog in
        # one -- the systemd watchdog's other probes are systemctl calls that
        # mean nothing here, so it is not shipped on a Mac.
        f"{LABEL_PREFIX}.brain": _plist(
            f"{LABEL_PREFIX}.brain",
            [str(config.ROOT / "bin" / "herald-brain"), "ensure"],
            interval=300, run_at_load=True),
    }
    if not config.remote_control_enabled():
        jobs.pop(f"{LABEL_PREFIX}.brain", None)
    if not signal_wanted():
        jobs.pop(f"{LABEL_PREFIX}.signal", None)
    if not chat_wanted():
        jobs.pop(f"{LABEL_PREFIX}.chat", None)
    if secretintake.enabled():
        jobs[f"{LABEL_PREFIX}.secrets"] = _plist(
            f"{LABEL_PREFIX}.secrets",
            [python, str(config.ROOT / "bin" / "herald-secrets")], keepalive=True)
    if _browser_wanted():
        jobs[f"{LABEL_PREFIX}.browser"] = _plist(
            f"{LABEL_PREFIX}.browser",
            [python, str(config.ROOT / "bin" / "herald-browser")], keepalive=True)
    jobs.update(extension_jobs())
    return jobs


def signal_wanted() -> bool:
    """The signal-cli daemon runs where Signal is enabled and configured.
    `signal.manage_daemon` false leaves it to something else (a sidecar)."""
    from herald import chat  # noqa: PLC0415
    return ("signal" in chat.configured()
            and config.get("signal.manage_daemon", True) is not False)


def chat_wanted() -> bool:
    """The bridge runs once any chat transport is configured."""
    from herald import chat  # noqa: PLC0415
    return chat.available()


def extension_job_label(ext_name: str, job_name: str) -> str:
    return f"{LABEL_PREFIX}.ext.{ext_name}.{job_name}"


def extension_jobs() -> dict[str, dict]:
    """Every enabled extension's manifest `jobs`, as launchd table entries.

    The container supervisor runs this same table, so a job declared once in a
    manifest runs on a Mac, in a container, and (through `extension_units`)
    under systemd.
    """
    out = {}
    for ext, job in extensions.jobs():
        label = extension_job_label(ext.name, job["name"])
        calendar = [{"Hour": int(t[:2]), "Minute": int(t[3:])} for t in job["at"]]
        out[label] = _plist(label, job["argv"],
                            interval=(job.get("every_minutes") or 0) * 60 or None,
                            calendar=calendar or None,
                            keepalive=bool(job.get("keepalive")))
    return out


def extension_units() -> dict[str, str]:
    """unit file name -> text, for every enabled extension's manifest `jobs`.

    `herald-ext-<extension>-<job>.service`, plus a `.timer` for a scheduled
    one. Times of day are systemd's local time.
    """
    import shlex  # noqa: PLC0415
    out = {}
    for ext, job in extensions.jobs():
        stem = f"herald-ext-{ext.name}-{job['name']}"
        keep = bool(job.get("keepalive"))
        out[f"{stem}.service"] = (
            f"[Unit]\nDescription=Herald {ext.name} extension: {job['name']}\n"
            f"After=network-online.target\n\n[Service]\n"
            f"Type={'simple' if keep else 'oneshot'}\n"
            f"WorkingDirectory={config.ROOT}\n"
            f"ExecStart={shlex.join(job['argv'])}\n"
            f"Environment=PYTHONUNBUFFERED=1\nEnvironment=HERALD_ROOT={config.ROOT}\n"
            f"Environment=HERALD_HOME={config.HOME}\n"
            + ("Restart=always\nRestartSec=15\n\n[Install]\nWantedBy=default.target\n"
               if keep else ""))
        if keep:
            continue
        when = (f"OnBootSec=2min\nOnUnitActiveSec={job['every_minutes']}min\n"
                if job.get("every_minutes") else
                "".join(f"OnCalendar=*-*-* {t}:00\n" for t in job["at"]) + "Persistent=true\n")
        out[f"{stem}.timer"] = (
            f"[Unit]\nDescription=Herald {ext.name} extension: {job['name']}\n\n"
            f"[Timer]\n{when}Unit={stem}.service\n\n[Install]\nWantedBy=timers.target\n")
    return out


def _browse_daemon_wanted() -> bool:
    """The browse daemon runs wherever `herald browse` can: Playwright is an
    optional dependency. Without the unit the first command starts the
    daemon itself, as a child of whatever ran that command."""
    import importlib.util  # noqa: PLC0415
    return importlib.util.find_spec("playwright") is not None


def _browser_wanted() -> bool:
    """The browser service runs once the user can reach its view page.

    Without it, `herald browse` still works: the first command starts a
    headless browser on its own. The service adds a headed one that survives
    restarts, and the page a sign-in is done through.
    """
    return bool(config.get("surfaces.browser_view.url"))


def install_launchd(labels: list[str] | None = None) -> list[str]:
    LAUNCHD_DIR.mkdir(parents=True, exist_ok=True)
    config.LOGS.mkdir(parents=True, exist_ok=True)
    written = []
    for label, job in launchd_jobs().items():
        if labels is not None and label not in labels:
            continue
        target = LAUNCHD_DIR / f"{label}.plist"
        data = plistlib.dumps(job)
        if not target.exists() or target.read_bytes() != data:
            target.write_bytes(data)
            written.append(label)
        subprocess.run(["launchctl", "unload", str(target)],
                       capture_output=True, check=False)
        subprocess.run(["launchctl", "load", str(target)],
                       capture_output=True, check=False)
    return written


# --------------------------------------------------------------------------
# A container: bin/herald-supervisor is the scheduler

def supervisor_marker() -> pathlib.Path:
    """Exists once the jobs have been switched on. The supervisor idles
    until then, the way a unit does nothing until it is enabled."""
    return config.HOME / "supervisor.enabled"


def supervisor_state_path() -> pathlib.Path:
    return config.LOGS / "supervisor.json"


def container_jobs() -> dict[str, dict]:
    """What the supervisor runs: the launchd table, which is already a list
    of commands with an interval, times of day, or keep-alive. The chat
    bridge is in it only once a transport is configured, and signal-cli's
    daemon only when Signal is; it is listed first so it starts first.
    Herald's MCP server runs whenever the opencode engine is enabled."""
    jobs = launchd_jobs()
    jobs.update(mcp_jobs())
    jobs.update(bridge_jobs())
    jobs.update(egress_jobs())
    return jobs


def egress_jobs() -> dict[str, dict]:
    """The Office VM egress-alert listener (port 8793), unless
    `egress_alerts.enabled` is off."""
    if not config.get("egress_alerts.enabled", True):
        return {}
    label = f"{LABEL_PREFIX}.egress"
    return {label: _plist(label, [config.python(), str(config.ROOT / "bin" / "herald-egress")],
                          keepalive=True)}


def bridge_jobs() -> dict[str, dict]:
    """The browser bridge (port 8791), when it is on and some integration
    (canvas) is configured."""
    if not config.get("bridge.enabled", True):
        return {}
    try:
        from herald import browserbridge  # noqa: PLC0415
        if not browserbridge.integrations():
            return {}
    except Exception:  # noqa: BLE001
        return {}
    label = f"{LABEL_PREFIX}.bridge"
    return {label: _plist(label, [config.python(), str(config.ROOT / "bin" / "herald-bridge")],
                          keepalive=True)}


def mcp_jobs() -> dict[str, dict]:
    """Herald's MCP server, which is how OpenCode sessions reach this
    machine's files and shell. Run whenever the opencode engine is enabled;
    it refuses to start without a token (setup/container_defaults.py makes one)."""
    import os  # noqa: PLC0415
    try:
        if "opencode" not in config.enabled_engines():
            return {}
    except ValueError:
        return {}
    # Run elsewhere (a sidecar container that never gets the OpenCode
    # password): HERALD_MCP_SUPERVISE=0 or mcp.supervise false.
    if os.environ.get("HERALD_MCP_SUPERVISE") == "0" or config.get("mcp.supervise") is False:
        return {}
    label = f"{LABEL_PREFIX}.mcp"
    return {label: _plist(label, [config.python(), str(config.ROOT / "bin" / "herald-mcp")],
                          keepalive=True)}


def supervisor_state() -> dict:
    """What the supervisor last wrote, or {} if none is running."""
    import json  # noqa: PLC0415
    import time  # noqa: PLC0415
    try:
        state = json.loads(supervisor_state_path().read_text())
    except (OSError, ValueError):
        return {}
    return state if time.time() - state.get("ts", 0) < 120 else {}


# --------------------------------------------------------------------------

def unavailable_reason() -> str:
    """Why nothing can be scheduled here, or "" if it can.

    systemd being installed is not systemd running. WSL2 with it switched
    off, and every container, have a `systemctl` that answers each call with
    an error, or no `systemctl` at all. Until 7 October 2026 only preflight
    knew the difference: `herald services install` died with a traceback
    where systemctl was missing, and where it was present but off the last
    wizard step reported six raw bus errors and then said "Running."
    """
    kind = platform_name()
    if kind == "none":
        return ("no supported scheduler on this platform; run `herald collect` "
                "and `herald cycle dawn` by hand, or from cron.")
    if kind == "container":
        return "" if supervisor_state() else (
            "the container's supervisor is not running. It is the image's "
            "entrypoint, so this means the container was started with a "
            "different command; `docker compose up -d` starts it properly.")
    if kind == "launchd":
        return "" if shutil.which("launchctl") else "launchctl is not on the PATH"
    from .preflight import _systemd_state  # noqa: PLC0415
    ok, detail, fix = _systemd_state()
    if ok:
        return ""
    return f"systemd is not installed: {fix}" if detail == "not found" else fix


def install(labels: list[str] | None = None, force: bool = False) -> dict:
    """Install (and reload) whatever this platform uses. Does not enable."""
    kind = platform_name()
    if why := unavailable_reason():
        return {"platform": "none", "written": [], "note": why}
    if kind == "container":
        # Nothing to write: the supervisor reads the job table itself. The
        # marker is what "enabled" means here.
        marker = supervisor_marker()
        new = not marker.exists()
        marker.touch()
        return {"platform": kind, "written": ["the supervisor's schedule"] if new else []}
    if kind == "systemd":
        return {"platform": kind, "written": install_systemd(force=force)}
    if kind == "launchd":
        return {"platform": kind, "written": install_launchd(labels)}
    return {"platform": "none", "written": [], "note": unavailable_reason()}


def wanted_units(chat_configured: bool | None = None) -> list[str]:
    if chat_configured is None:
        chat_configured = chat_wanted()
    if platform_name() == "systemd":
        return [u for u, _, default in SYSTEMD_UNITS
                if default
                or (u == "herald-chat.service" and chat_configured)
                or (u == "herald-signal.service" and chat_configured and signal_wanted())
                or (u == "herald-brain.service" and config.remote_control_enabled())
                or (u == "herald-secrets.service" and secretintake.enabled())
                or (u == "herald-debug.service" and config.get("debug.url"))
                or (u in ("herald-browser.service", "herald-browser-review.service") and _browser_wanted())
                or (u == "herald-browse-daemon.service" and _browse_daemon_wanted())] + [
            # An extension job's timer, or its service when it is kept alive.
            name for name in extension_units()
            if name.endswith(".timer") or f"{name[:-8]}.timer" not in extension_units()]
    if platform_name() in ("launchd", "container"):
        return [label for label in launchd_jobs()
                if chat_configured or not label.endswith((".chat", ".signal"))]
    return []


def status() -> list[tuple[str, str]]:
    """(unit, state) for whatever is installed."""
    out = []
    if not available():
        return out
    if platform_name() == "systemd":
        for unit, _, _ in SYSTEMD_UNITS:
            r = subprocess.run(["systemctl", "--user", "is-active", unit],
                               capture_output=True, text=True)
            out.append((unit, r.stdout.strip() or "unknown"))
    elif platform_name() == "launchd":
        listing = subprocess.run(["launchctl", "list"], capture_output=True,
                                 text=True).stdout
        for label in launchd_jobs():
            out.append((label, "loaded" if label in listing else "not loaded"))
    elif platform_name() == "container":
        # "active" is running now; "loaded" is scheduled and between runs.
        for label, row in supervisor_state().get("jobs", {}).items():
            out.append((label, row.get("state") or "unknown"))
    return out


def restart(unit: str) -> tuple[bool, str]:
    """Restart one background job on whichever scheduler this platform has.

    `unit` is the systemd name (`herald-chat.service`); on macOS it is
    mapped to the launchd label. Both `herald restart` and an update's
    post-restart go through here, which is what stops either from being a
    bare `systemctl` that fails on a Mac with "command not found".
    """
    if unit == "herald-brain.service" and not config.remote_control_enabled():
        return True, "Remote Control is disabled"
    kind = platform_name()
    if why := unavailable_reason():
        return False, why
    if kind == "systemd":
        r = subprocess.run(["systemctl", "--user", "restart", unit],
                           capture_output=True, text=True)
        return r.returncode == 0, (r.stderr or "").strip()[:200]
    if kind == "container":
        label = f"{LABEL_PREFIX}." + unit.removeprefix("herald-").removesuffix(".service")
        if label == f"{LABEL_PREFIX}.brain":
            r = subprocess.run([str(config.ROOT / "bin" / "herald-brain"), "restart"],
                               capture_output=True, text=True)
            return r.returncode == 0, (r.stderr or "").strip()[:200]
        row = supervisor_state().get("jobs", {}).get(label)
        if row is None:
            return False, f"the supervisor is not running {label}"
        if row.get("pid"):
            # A kept-alive job is started again by the supervisor; a
            # scheduled one that happens to be mid-run is simply stopped.
            try:
                os.kill(row["pid"], 15)
            except OSError as exc:
                return False, str(exc)
        return True, ""
    if kind == "launchd":
        label = f"{LABEL_PREFIX}." + unit.removeprefix("herald-").removesuffix(".service")
        if label == f"{LABEL_PREFIX}.brain":
            # A oneshot `ensure`; a restart of the brain means restarting the
            # tmux session it supervises, which the script itself does.
            r = subprocess.run([str(config.ROOT / "bin" / "herald-brain"), "restart"],
                               capture_output=True, text=True)
            return r.returncode == 0, (r.stderr or "").strip()[:200]
        target = f"gui/{os.getuid()}/{label}"
        r = subprocess.run(["launchctl", "kickstart", "-k", target],
                           capture_output=True, text=True)
        return r.returncode == 0, (r.stderr or "").strip()[:200]
    return False, "no scheduler on this platform"


def available() -> bool:
    """Whether jobs can actually be scheduled here, not merely installed."""
    return not unavailable_reason()



def disable_remote_control() -> list[str]:
    """Stop a previously selected optional surface when its provider is removed."""
    kind = platform_name()
    commands = []
    if kind == "systemd" and not unavailable_reason():
        commands.append(["systemctl", "--user", "disable", "--now", "herald-brain.service"])
    elif kind == "launchd":
        target = LAUNCHD_DIR / f"{LABEL_PREFIX}.brain.plist"
        if target.exists():
            commands.append(["launchctl", "unload", str(target)])
    # The tmux terminal can outlive the scheduler's oneshot process.
    if shutil.which("tmux", path=config.agent_env()["PATH"]):
        commands.append([str(config.ROOT / "bin" / "herald-brain"), "stop"])
    warnings = []
    env = config.agent_env()
    env["HERALD_HOME"] = str(config.HOME)
    for cmd in commands:
        try:
            result = subprocess.run(cmd, capture_output=True, text=True, timeout=20, env=env)
            if result.returncode:
                warnings.append("Remote Control could not be stopped; run `herald brain stop`.")
        except (OSError, subprocess.SubprocessError):
            warnings.append("Remote Control could not be stopped; run `herald brain stop`.")
    return warnings
