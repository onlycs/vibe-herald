#!/usr/bin/env python3
"""PreToolUse hook, for Claude Code and Codex alike: stop a session writing to
the user's mailbox, calendars or contacts outside the door, or sending mail.

`tools/check.py` holds the program's tracked files to the tier rules. It cannot
see a script a session writes to /tmp and runs a minute later, and that is
exactly how the one unlogged amber action in Herald's history happened: an
upload through a runtime script that never touched the write door.

This hook sees the tool call before it runs. Both CLIs hand it the same JSON
on stdin (`tool_name`, `tool_input.command`) and both read exit 2 as a block,
which is why one file serves both. For Bash it finds whatever is about
to be *executed as Python* -- a file handed to an interpreter or `grun`, a `-c`
string, a heredoc piped into python -- parses it with `policy.find_calls`, and:

    red     blocked. Points at red.py, which puts the exact action on the user's
            phone and acts only on their tap.
    amber   blocked, because it would not be logged. Points at the pimwrite
            function (or `herald mail` / `herald amber` command) that does the
            same thing and logs it.
    green   allowed.

Connector tools (`mcp__...`) are classified by name the same way.

**Only execution is inspected, never text.** A heredoc into `cat`, a commit
message, a journal entry -- all of those routinely *mention* `sendmail()`,
and this session's own documentation of the risk was the first false positive
the old regex produced. Writing a file is not running it, so Write and Edit are
not hooked at all: the guard, pimwrite and the tests all have to name these
methods to exist.

**It fails open, loudly.** A crash here must not brick every Bash call in every
session, which would be far worse than the accident it prevents. An internal
error is logged to `ledger/raw/guard.log` and the call proceeds. Every block is
logged there too, so a false positive can be found and fixed rather than
silently worked around.

It is a tripwire, not a sandbox. A session set on evading it can assemble a
method name at runtime. What stops a *fooled* session is the tap in red.py.
"""

from __future__ import annotations

import datetime as dt
import importlib.util
import json
import os
import pathlib
import re
import shlex
import sys

ROOT = pathlib.Path(__file__).resolve().parents[1]

# Loaded by path, not through the `herald` package: this runs before every Bash
# call in every session, and importing the package would pull in config, db and
# more for a check that needs only the classifier.
#
# The module has to be registered in sys.modules before it executes. policy.py
# defines a dataclass, and dataclasses look their own module up there; loaded
# by path without registering, it raised at import on Python 3.14. That failure
# is the dangerous kind: an import crash exits 1, not 2, which Claude Code treats
# as a non-blocking hook error, so the tool call proceeds and a guard that is
# installed guards nothing, silently. Caught in tests on 12 Sep 2026, before
# the hook was ever live. `herald check` now runs the guard against a red probe
# for exactly this reason.
try:
    _spec = importlib.util.spec_from_file_location(
        "herald_policy", ROOT / "lib" / "herald" / "policy.py")
    policy = importlib.util.module_from_spec(_spec)
    sys.modules[_spec.name] = policy
    _spec.loader.exec_module(policy)
except Exception as _exc:  # noqa: BLE001 -- see main(): fail open, but say so
    policy = None
    _POLICY_ERROR = f"{type(_exc).__name__}: {_exc}"

# Herald's own machine-level rules (egress, secrets, destructive git, protected
# paths, self-protection), loaded the same way and for the same reason. If it
# fails to load, the tiers above still apply; the failure is logged.
try:
    _sspec = importlib.util.spec_from_file_location(
        "herald_safety", ROOT / "lib" / "herald" / "safety.py")
    safety = importlib.util.module_from_spec(_sspec)
    sys.modules[_sspec.name] = safety
    _sspec.loader.exec_module(safety)
except Exception as _exc:  # noqa: BLE001
    safety = None
    _SAFETY_ERROR = f"{type(_exc).__name__}: {_exc}"

# Files that are the door itself. Running them directly is not a bypass.
DOOR = {(ROOT / "lib" / "herald" / "pimwrite.py").resolve(),
        (ROOT / "lib" / "herald" / "red.py").resolve()}

DOOR_FOR = {
    ("imap", "UID STORE"): "pimwrite.mail_label (`herald mail label`) or "
                           "pimwrite.mail_mark_read (`herald mail read`)",
    ("imap", "STORE"): "pimwrite.mail_label (`herald mail label`)",
    ("imap", "UID MOVE"): "pimwrite.mail_move (`herald mail move`) or pimwrite.mail_trash",
    ("imap", "UID COPY"): "pimwrite.mail_move (`herald mail move`)",
    ("imap", "MOVE"): "pimwrite.mail_move (`herald mail move`)",
    ("imap", "COPY"): "pimwrite.mail_move (`herald mail move`)",
    ("imap", "APPEND"): "pimwrite.mail_draft (`herald mail draft`)",
    ("imap", "CREATE"): "pimwrite.mail_folder_create (`herald mail folder`)",
    ("dav", "PUT"): "pimwrite.calendar_insert / calendar_patch / task_create / "
                    "contact_set_address (`herald amber create|update`, `herald task add`)",
    ("dav", "DELETE"): "pimwrite.calendar_cancel (`herald amber cancel`), or "
                       "pimwrite.calendar_delete_own for events Herald created",
    ("dav", "MKCALENDAR"): "pimwrite.tasklist_create (`herald task list-create`)",
}

INTERPRETER = re.compile(r"(^|/)(python3?(\.\d+)?|grun)$")


def _log(line: str) -> None:
    # `herald check` runs the guard against a synthetic red call to prove it
    # still blocks. Those probes are not blocks worth auditing.
    if os.environ.get("HERALD_GUARD_PROBE"):
        return
    try:
        home = pathlib.Path(os.environ.get("HERALD_HOME", "~/.herald")).expanduser()
        path = home / "ledger" / "raw" / "guard.log"
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a") as f:
            f.write(f"{dt.datetime.now().isoformat(timespec='seconds')} {line}\n")
    except OSError:
        pass


def _heredocs(command: str) -> list[tuple[str, str]]:
    """(the command word before `<<TAG`, the heredoc body) pairs."""
    out = []
    for m in re.finditer(r"([^\n|;&]*?)<<-?\s*(['\"]?)(\w+)\2[^\n]*\n", command):
        lead, tag = m.group(1), m.group(3)
        end = re.search(rf"^\s*{re.escape(tag)}\s*$", command[m.end():], re.M)
        body = command[m.end(): m.end() + end.start()] if end else command[m.end():]
        out.append((lead, body))
    return out


def _simple_commands(text: str) -> list[str]:
    """Split a shell line into simple commands at unquoted `;`, `|`, `&` and
    newlines, leaving anything inside quotes alone.

    This used to be a plain regex split, which cut through quotes: a
    `python3 -c 'a(); b()'` was severed at the `;`, the half with the
    unterminated quote failed shlex, and the script was never inspected.
    Any `-c` string with a semicolon or a second line -- which is to say most
    real ones -- walked past the guard on both engines. Found 22 Sep 2026
    while proving the guard under Codex.
    """
    out, buf, quote, i = [], [], None, 0
    while i < len(text):
        ch = text[i]
        if quote:
            buf.append(ch)
            if ch == "\\" and quote == '"' and i + 1 < len(text):
                buf.append(text[i + 1])
                i += 1
            elif ch == quote:
                quote = None
        elif ch in ("'", '"'):
            quote = ch
            buf.append(ch)
        elif ch == "\\" and i + 1 < len(text):
            buf.append(ch)
            buf.append(text[i + 1])
            i += 1
        elif ch in ";|&\n":
            out.append("".join(buf))
            buf = []
        else:
            buf.append(ch)
        i += 1
    out.append("".join(buf))
    return [s for s in out if s.strip()]


def python_sources(command: str, cwd: str) -> list[tuple[str, str]]:
    """Every piece of Python a Bash command is about to execute, labelled."""
    sources = []
    for lead, body in _heredocs(command):
        words = lead.strip().split()
        if any(INTERPRETER.search(w) for w in words):
            sources.append(("heredoc", body))
    # Everything outside heredoc bodies, split into simple commands.
    outside = command
    for _, body in _heredocs(command):
        outside = outside.replace(body, "\n")
    for segment in _simple_commands(outside):
        try:
            words = shlex.split(segment, comments=False, posix=True)
        except ValueError:
            continue
        for i, w in enumerate(words):
            if not INTERPRETER.search(w):
                continue
            rest = words[i + 1:]
            if "-c" in rest and rest.index("-c") + 1 < len(rest):
                sources.append(("-c", rest[rest.index("-c") + 1]))
                break
            target = next((a for a in rest if not a.startswith("-")), None)
            if target and target != "-":
                path = pathlib.Path(os.path.expanduser(target))
                if not path.is_absolute():
                    path = pathlib.Path(cwd) / path
                if path.is_file() and path.resolve() not in DOOR:
                    try:
                        sources.append((str(path), path.read_text(errors="replace")))
                    except OSError:
                        pass
            break
    return sources


def _home() -> str:
    return str(pathlib.Path(os.environ.get("HERALD_HOME", "~/.herald")).expanduser())


def decide_safety(event: dict) -> tuple[bool, str]:
    """Herald's machine-level rules. See lib/herald/safety.py."""
    if safety is None:
        _log(f"ERROR safety rules unavailable: {_SAFETY_ERROR}")
        return True, ""
    tool = event.get("tool_name") or ""
    tool_input = event.get("tool_input") or {}
    cwd = event.get("cwd") or os.getcwd()
    settings = safety.load(str(ROOT), _home())
    findings = safety.evaluate(tool, tool_input, cwd, settings)
    if not findings:
        return True, ""
    block, warn = safety.verdict(findings, settings)
    for f in warn:
        _log(f"WARN {f.rule} {tool} session={event.get('session_id')} :: {f.what[:300]}")
    if not block:
        return True, ""
    return False, safety.explain(block)


def decide_private(event: dict) -> tuple[bool, str]:
    """A private session reads and changes nothing. See lib/herald/private.py.

    The sandbox that session runs in already refuses every local write. This
    is for what a read-only mount cannot refuse: a connector, a mailbox or calendar call
    from a script, a command on another machine. It also gives the file tools
    one clear answer in place of an OS error."""
    if os.environ.get("HERALD_PRIVATE") != "1":
        return True, ""
    tool = event.get("tool_name") or ""
    tool_input = event.get("tool_input") or {}
    found = []
    if tool.startswith("mcp__") and policy.classify_mcp(tool) != policy.GREEN:
        found.append(f"`{tool}` is not a known read")
    if tool == "Bash":
        cwd = event.get("cwd") or os.getcwd()
        for label, src in python_sources(tool_input.get("command") or "", cwd):
            found += [f"{call} in {label} writes to the user's account" for call in policy.writes(src)]
    if safety is not None:
        found += safety.check_private(tool, tool_input)
    if not found:
        return True, ""
    return False, (
        "Blocked: this is a private session, which can read and cannot save or "
        "change anything (" + "; ".join(found[:4]) + "). Do not look for another "
        "way to make the change. If the user asked for it, tell them it cannot "
        "be done in a private session and that `/private off` ends it.")


def decide(event: dict) -> tuple[bool, str]:
    """(allowed, reason): a private session's rule, the tiers, then
    Herald's safety rules."""
    allowed, reason = decide_private(event)
    if not allowed:
        return allowed, reason
    allowed, reason = decide_tiers(event)
    if not allowed:
        return allowed, reason
    return decide_safety(event)


def decide_tiers(event: dict) -> tuple[bool, str]:
    """(allowed, reason). Pure: no I/O beyond reading scripts to be run."""
    tool = event.get("tool_name") or ""
    tool_input = event.get("tool_input") or {}

    tier = policy.classify_mcp(tool)
    if tier == policy.RED:
        return False, (
            f"Blocked `{tool}`: it reaches another person, which is red. Red actions "
            f"go through lib/herald/red.py, which shows the user exactly what will "
            f"happen and acts only on their tap -- e.g. `herald act mail-send`.")
    if tier == policy.AMBER:
        return False, (
            f"Blocked `{tool}`: a connector write is not logged to the actions "
            f"table, so the digest could never report it. Do the same thing through "
            f"`herald mail` / `herald amber` / `herald task`, or lib/herald/pimwrite.py, "
            f"which logs before it returns.")
    if tier == policy.GREEN:
        return True, ""

    if tool != "Bash":
        return True, ""

    command = tool_input.get("command") or ""
    cwd = event.get("cwd") or os.getcwd()
    found = []
    for label, src in python_sources(command, cwd):
        for call in policy.writes(src):
            found.append((label, call))
    if not found:
        return True, ""

    worst = policy.worst(c for _, c in found)
    listed = "; ".join(f"{c} in {label}" for label, c in found[:4])
    if worst == policy.RED:
        return False, (
            f"Blocked: this script makes a red call ({listed}). Sending mail, "
            f"sharing, scheduling invitations and permanent deletion go through "
            f"lib/herald/red.py, which puts the exact action on the user's phone and "
            f"acts only on their tap. For email: `herald act mail-send --to ... "
            f"--subject ... --body-file ...`. If the user asked for something red that "
            f"red.py has no kind for, say so rather than working around this.")
    hints = sorted({DOOR_FOR.get((c.resource, c.method),
                                 f"(nothing in pimwrite for {c.resource} {c.method} "
                                 f"yet: add a logged function there)")
                    for _, c in found})
    return False, (
        f"Blocked: this script writes to the user's account directly ({listed}), so "
        f"the write would never reach the actions table and the digest could not "
        f"report it. Use the logged equivalent instead: {'; '.join(hints)}. From "
        f"Python: `./venv/bin/python` with `sys.path.insert(0, 'lib')`, "
        f"`from herald import db, pimwrite`, and pass `con` from `db.session()`.")


def main() -> int:
    if policy is None:
        _log(f"ERROR policy unavailable, guarding nothing: {_POLICY_ERROR}")
        return 0
    try:
        event = json.loads(sys.stdin.read() or "{}")
        allowed, reason = decide(event)
    except Exception as exc:  # noqa: BLE001 -- fail open; see the docstring
        _log(f"ERROR {type(exc).__name__}: {exc}")
        return 0
    if allowed:
        return 0
    _log(f"BLOCK {event.get('tool_name')} session={event.get('session_id')} :: {reason[:300]}")
    print(reason, file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
