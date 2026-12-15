"""Find what finished work left running, clean up what is safe, ask about the rest.

Sessions are told to stop what they start, and most do, but the ones that
crash, hit a context or usage limit, or are simply abandoned never reach that
step. Upstream (benmross/herald acc14ef, 3 Dec 2026) found two-week-old preview
servers, finished browser workspaces holding both browser slots and a full
disk on one look, because nothing had been looking.

This is the container's version. Here a turn's commands run through herald-mcp,
which waits for a command's output and returns; anything the command put in
the background (`nohup ... &`, `setsid`) outlives the tool call and is
reparented to the supervisor, which is PID 1. The browser is one shared
Chromium whose tabs have owners (browse_tabs), and locks are flock files under
$HERALD_HOME/run.

`run()` is deterministic and costs no model call. It acts on its own only where
the thing is plainly finished:

- browser tabs whose owner is done with them (`browse.heal(reap=True)`, the
  same rule the browser applies whenever it is used, so this only catches up
  on a browser nobody has touched)
- lock files of tabs that no longer exist, which nobody holds

Everything that needs judgment is reported instead, with the command to deal
with it: processes running longer than `sweep.process_hours` that nothing
Herald runs is the parent of, locks held longer than `sweep.lock_hours` (with
the process holding them), and low disk or deep swap. The daily job sends one
message only when there is something to report, and journals what it did.
"""

from __future__ import annotations

import datetime as dt
import fcntl
import os
import pathlib
import shutil
import time

from . import config

DEFAULTS = {"process_hours": 24, "lock_hours": 6, "tab_lock_days": 1,
            "disk_free_pct": 15, "swap_pct": 80}

PROC = pathlib.Path("/proc")


def settings() -> dict:
    return {**DEFAULTS, **{k: v for k, v in (config.get("sweep", {}) or {}).items()
                           if not k.startswith("_")}}


def _now() -> dt.datetime:
    return dt.datetime.now(config.tz())


def _run_dir() -> pathlib.Path:
    return config.HOME / "run"


# ---------------------------------------------------------------- processes

def _stat(pid: int) -> dict | None:
    """ppid, start (seconds since boot) and state of one process, or None."""
    try:
        raw = (PROC / str(pid) / "stat").read_text()
    except OSError:
        return None
    rest = raw[raw.rfind(")") + 2:].split()
    try:
        return {"state": rest[0], "ppid": int(rest[1]),
                "start": int(rest[19]) / os.sysconf("SC_CLK_TCK")}
    except (IndexError, ValueError):
        return None


def _uptime() -> float:
    return float((PROC / "uptime").read_text().split()[0])


def _cmdline(pid: int) -> str:
    try:
        return (PROC / str(pid) / "cmdline").read_bytes().replace(b"\0", b" ").decode(
            "utf-8", "replace").strip()
    except OSError:
        return ""


def _rss_mb(pid: int) -> int:
    try:
        return int((PROC / str(pid) / "status").read_text().split("VmRSS:")[1].split()[0]) // 1024
    except (OSError, IndexError, ValueError):
        return 0


def _pids() -> list[int]:
    return [int(p.name) for p in PROC.iterdir() if p.name.isdigit()]


def _supervisor() -> dict:
    """The supervisor's last word on itself and its jobs, or {} without one."""
    import json  # noqa: PLC0415
    try:
        state = json.loads((config.LOGS / "supervisor.json").read_text())
    except (OSError, ValueError):
        return {}
    return state if time.time() - state.get("ts", 0) < 120 else {}


def stray_processes(cfg: dict) -> list[str]:
    """Processes whose parent is gone (so the supervisor, PID 1, adopted them)
    and that are not one of its jobs: a command a finished tool call left
    running. Only where the supervisor runs; elsewhere the init system's own
    children are not ours to judge."""
    sup = _supervisor()
    if not sup.get("pid"):
        return []
    adopters = {1, int(sup["pid"])}
    jobs = {int(j["pid"]) for j in (sup.get("jobs") or {}).values() if j.get("pid")}
    mine, p = set(), os.getpid()
    while p and p not in mine:                    # this sweep and what started it
        mine.add(p)
        p = (_stat(p) or {}).get("ppid", 0)
    up = _uptime()
    out = []
    for pid in sorted(_pids()):
        if pid in adopters or pid in jobs or pid in mine:
            continue
        st = _stat(pid)
        if not st or st["ppid"] not in adopters or st["state"] == "Z":
            continue
        cmd = _cmdline(pid)
        if not cmd:                               # kernel threads have none
            continue
        hours = (up - st["start"]) / 3600
        if hours < cfg["process_hours"]:
            continue
        out.append(f"process {pid} (`{cmd[:100]}`) has run {_age(hours)}, holding "
                   f"{_rss_mb(pid)} MB, and nothing Herald runs started it. Stop: `kill {pid}`")
    return out


def _age(hours: float) -> str:
    return f"{hours / 24:.0f} days" if hours >= 48 else f"{hours:.0f}h"


# ---------------------------------------------------------------- locks

def _held(path: pathlib.Path) -> bool:
    try:
        fd = os.open(path, os.O_RDONLY)
    except OSError:
        return False
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    except OSError:
        return False
    else:
        fcntl.flock(fd, fcntl.LOCK_UN)
        return False
    finally:
        os.close(fd)


def _openers(path: pathlib.Path) -> list[int]:
    """Processes with `path` open: whoever holds a flock on it is among them."""
    target, out = str(path.resolve()), []
    for pid in _pids():
        if pid == os.getpid():
            continue
        try:
            fds = list((PROC / str(pid) / "fd").iterdir())
        except OSError:
            continue
        for fd in fds:
            try:
                if os.readlink(fd) == target:
                    out.append(pid)
                    break
            except OSError:
                continue
    return out


def held_locks(cfg: dict) -> list[str]:
    """Locks under $HERALD_HOME/run held longer than `lock_hours`. A flock is
    released when its holder exits, so a lock held this long has a live holder
    that is either stuck or was left running; this names it."""
    out = []
    run = _run_dir()
    if not run.is_dir():
        return out
    up = None
    for path in sorted(p for p in run.rglob("*.lock") if p.is_file()):
        if not _held(path):
            continue
        holders = _openers(path)
        since = None
        try:
            pid, when, *_ = path.read_text().split(" ", 2)
            if int(pid) in holders:
                since = int(when)                 # browser locks say who and since when
        except (OSError, ValueError):
            pass
        if since is None and holders:
            up = up if up is not None else _uptime()
            starts = [s["start"] for s in map(_stat, holders) if s]
            since = time.time() - (up - min(starts)) if starts else None
        hours = (time.time() - since) / 3600 if since else None
        if hours is not None and hours < cfg["lock_hours"]:
            continue
        rel = path.relative_to(run)
        if not holders:
            out.append(f"lock run/{rel} is held by a process this sweep cannot see")
            continue
        who = ", ".join(f"{p} (`{_cmdline(p)[:80]}`)" for p in holders)
        out.append(f"lock run/{rel} has been held {_age(hours) if hours else 'a long time'} by "
                   f"process {who}. Stop: `kill {' '.join(map(str, holders))}`")
    return out


def dead_tab_locks(cfg: dict, act: bool) -> list[str]:
    """Each tab has a lock file (browse_tabs), and nothing removes it when the
    tab closes. One nobody holds, for a tab that is gone, is only clutter."""
    from . import browse_tabs as tabs  # noqa: PLC0415
    folder = _run_dir() / "browser-locks"
    if not folder.is_dir():
        return []
    live = {(r["workspace"], r["tab"]) for r in tabs.rows()}
    cutoff = time.time() - cfg["tab_lock_days"] * 86400
    gone = 0
    for path in folder.glob("tab-*.lock"):
        workspace, _, tab = path.stem.removeprefix("tab-").rpartition("-")
        if (workspace, tab) in live:
            continue
        try:
            if path.stat().st_mtime > cutoff:
                continue
            fd = os.open(path, os.O_RDONLY)
        except OSError:
            continue
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            if act:
                path.unlink(missing_ok=True)      # while holding it, so nobody takes it meanwhile
            gone += 1
        except OSError:
            pass
        finally:
            os.close(fd)
    return [f"removed {gone} lock file(s) of browser tabs that are gone"] if gone else []


# ---------------------------------------------------------------- browser

def abandoned_tabs(act: bool) -> list[str]:
    """Tabs whose owner has finished with them, in each agent workspace whose
    browser is up. Never a remote browser (the person's machine) or one the
    person is reviewing: `heal` refuses those itself."""
    from . import browse, browse_tabs as tabs, browser_workspaces as bw  # noqa: PLC0415
    done = []
    for w in bw.all_workspaces():
        if w["state"] != "agent":
            continue
        ws = w["id"]
        if act:
            report = browse.heal(ws, reap=True)
            closed = report.get("closed") or []
        else:
            closed = [{"tab": r["tab"], "url": r.get("url") or "", "why": r.get("why") or ""}
                      for r in tabs.expired(ws, browse.protected_tabs(ws))]
        done += [f"closed browser tab {c['tab']} in workspace {ws} ({c['why']}): {c['url'][:120]}"
                 for c in closed]
    return done


# ---------------------------------------------------------------- pressure

def _meminfo() -> dict:
    out = {}
    try:
        for line in (PROC / "meminfo").read_text().splitlines():
            name, _, value = line.partition(":")
            out[name] = int(value.split()[0])
    except (OSError, ValueError, IndexError):
        pass
    return out


def pressure(cfg: dict) -> list[str]:
    out = []
    try:
        disk = shutil.disk_usage(config.HOME)
        if disk.total and 100 * disk.free / disk.total < cfg["disk_free_pct"]:
            out.append(f"disk under {config.HOME}: {disk.free / 1e9:.0f} GB free of "
                       f"{disk.total / 1e9:.0f} GB")
    except OSError:
        pass
    mem = _meminfo()
    total, free = mem.get("SwapTotal", 0), mem.get("SwapFree", 0)
    if total and 100 * (total - free) / total > cfg["swap_pct"]:
        out.append(f"swap {(total - free) / 1048576:.0f}/{total / 1048576:.0f} GB used")
    return out


# ---------------------------------------------------------------- run

def run(act: bool = True) -> dict:
    cfg = settings()
    cleaned: list[str] = []
    for fn in (lambda: abandoned_tabs(act), lambda: dead_tab_locks(cfg, act)):
        try:
            cleaned += fn()
        except Exception as e:  # noqa: BLE001 -- one failing check must not hide the rest
            cleaned.append(f"(a clean-up step failed: {type(e).__name__}: {e})")
    report: list[str] = []
    for fn in (lambda: stray_processes(cfg), lambda: held_locks(cfg), lambda: pressure(cfg)):
        try:
            report += fn()
        except Exception as e:  # noqa: BLE001
            report.append(f"(a check failed: {type(e).__name__}: {e})")
    return {"cleaned": cleaned, "report": report, "acted": act}


def message(result: dict) -> str:
    lines = []
    if result["report"]:
        lines.append("The daily sweep found things finished work may have left behind:")
        lines += [f"- {r}" for r in result["report"]]
        lines.append("Tell me which to stop, or that something should stay.")
    if result["cleaned"]:
        lines.append(("It also cleaned up:" if result["report"] else "The daily sweep cleaned up:"))
        lines += [f"- {c}" for c in result["cleaned"]]
    return "\n".join(lines)


def journal(result: dict) -> None:
    if not result["cleaned"] and not result["report"]:
        return
    now = _now()
    path = config.LEDGER / "journal" / f"{now:%Y-%m-%d}.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    entry = [f"\n## {config.clock(now)}. Daily sweep\n"]
    entry += [f"- Cleaned (reversible or plainly finished): {c}" for c in result["cleaned"]]
    entry += [f"- Reported for the user's decision: {r}" for r in result["report"]]
    with open(path, "a") as f:
        f.write("\n".join(entry) + "\n")
