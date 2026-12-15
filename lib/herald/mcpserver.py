"""Herald's hands for sessions that run somewhere else: an MCP server.

With the `opencode` engine a session's model loop runs on the OpenCode server,
in another pod, with that server's filesystem. None of Herald's files are
there: not the checkout, not the ledger, not facts.db, not `herald` itself. So
Herald serves its own tools over MCP (streamable HTTP, JSON responses), and
every Herald session on the OpenCode server is created with a permission
ruleset that denies the server's built-in shell and file tools and allows only
these (see `opencode.permissions`).

    shell   run a command in Herald's checkout, as Herald's user
    read    read a file (images come back as images), or list a directory
    write   create or overwrite a file
    edit    replace an exact string in a file
    glob    find files by pattern
    grep    search file contents

Relative paths resolve against the checkout, so `ledger/state/now.md` and
`herald amber ...` mean exactly what every prompt and skill says they mean.

**The guard runs here.** `tools/guard.py` used to be a PreToolUse hook that
each CLI ran before a Bash call. Every call now arrives at this process, so
`guard.decide()` (Google/PIM tiers, private-session rules, and
`lib/herald/safety.py`'s machine rules) is applied in-process before the call
runs, file tools included. A session cannot unregister it. It still fails open
on an internal error, as the hook did, and logs blocks to
`ledger/raw/guard.log`.

**Two endpoints, two tokens.** `/mcp` with `HERALD_MCP_TOKEN` is the ordinary
toolset. `/mcp-private` with `HERALD_MCP_PRIVATE_TOKEN` is the one private
sessions are given: `write` and `edit` refuse, `shell` runs with
`HERALD_PRIVATE=1` (so `db.connect` opens read-only and every door refuses)
and inside bubblewrap with the filesystem read-only when `bwrap` works here.
Where it does not (an unprivileged pod usually has no user namespaces), the
shell accepts only commands made of known read-only programs, with no output
redirection. That fails closed rather than trusting command text it cannot
read.

Standard library only, apart from Herald's own modules.
"""

from __future__ import annotations

import base64
import hmac
import importlib.util
import json
import mimetypes
import os
import pathlib
import re
import secrets as _secrets
import shlex
import shutil
import signal
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from . import config

PROTOCOLS = ("2025-06-18", "2025-03-26", "2024-11-05")
DEFAULT_PORT = 8790
MAX_OUTPUT = 30_000
MAX_LINES = 2000
MAX_LINE = 2000
MAX_IMAGE = 8 * 1024 * 1024
IMAGE_TYPES = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
               ".gif": "image/gif", ".webp": "image/webp"}
DOCUMENTS = {".pdf", ".docx", ".doc", ".rtf", ".odt", ".pptx", ".xlsx"}

# Programs a private session's shell may run when no sandbox is available.
# Each reads; none writes a file unless told to with an option checked below.
READ_PROGRAMS = {
    "herald", "cat", "head", "tail", "less", "ls", "find", "rg", "grep", "wc",
    "sort", "uniq", "cut", "tr", "jq", "date", "cal", "echo", "printf", "stat",
    "file", "du", "df", "basename", "dirname", "realpath", "readlink", "pwd",
    "true", "false", "test", "[", "column", "nl", "diff", "cmp", "md5sum",
    "sha256sum", "env", "printenv", "which", "whoami", "id", "uname", "sqlite3",
    "git", "pdftotext", "awk", "sed",
}
GIT_READS = {"log", "show", "diff", "status", "blame", "grep", "ls-files", "rev-parse", "branch"}
# Options that make an otherwise read-only program write.
WRITING_OPTIONS = {"sed": ("-i", "--in-place"), "sort": ("-o", "--output"),
                   "find": ("-delete", "-exec", "-execdir", "-fprint", "-fls", "-ok")}

INSTRUCTIONS = (
    "These tools run on the machine where Herald lives, in its checkout ({root}). "
    "Relative paths resolve against the checkout; `ledger/` is the memory. "
    "Use `shell` to run `herald` subcommands, sqlite queries and scripts. "
    "Herald's safety rules are checked before every call; a blocked call explains why.")


def _load_tool(name: str):
    path = config.ROOT / "tools" / f"{name}.py"
    spec = importlib.util.spec_from_file_location(f"herald_tool_{name}", path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


_guard = None
_guard_lock = threading.Lock()


def guard():
    global _guard
    with _guard_lock:
        if _guard is None:
            _guard = _load_tool("guard")
        return _guard


def tool_specs(private: bool = False) -> list[dict]:
    def spec(name, description, props, required):
        return {"name": name, "description": description,
                "inputSchema": {"type": "object", "properties": props,
                                "required": required, "additionalProperties": False}}

    specs = [
        spec("shell", "Run a bash command on Herald's machine, in its checkout, and return "
             "its combined output and exit code. Use it for `herald ...` subcommands, "
             "sqlite3 on ledger/facts.db, git, and scripts with ./venv/bin/python.",
             {"command": {"type": "string"},
              "timeout": {"type": "integer", "description": "Seconds, default 600, at most 3600."},
              "workdir": {"type": "string", "description": "Directory to run in; default the checkout."}},
             ["command"]),
        spec("read", "Read a text file with line numbers, view an image, extract a PDF's "
             "text, or list a directory.",
             {"path": {"type": "string"},
              "offset": {"type": "integer", "description": "1-based first line."},
              "limit": {"type": "integer", "description": "Number of lines, default 2000."}},
             ["path"]),
        spec("glob", "Find files by glob pattern (e.g. `ledger/state/**/*.md`), newest first.",
             {"pattern": {"type": "string"}, "path": {"type": "string"}}, ["pattern"]),
        spec("grep", "Search file contents with a regular expression.",
             {"pattern": {"type": "string"}, "path": {"type": "string"},
              "include": {"type": "string", "description": "Glob of files to search."},
              "ignore_case": {"type": "boolean"}, "limit": {"type": "integer"}},
             ["pattern"]),
    ]
    if not private:
        specs += [
            spec("write", "Create or overwrite a file with the given content.",
                 {"path": {"type": "string"}, "content": {"type": "string"}},
                 ["path", "content"]),
            spec("edit", "Replace an exact string in a file. It must match once unless "
                 "replace_all is true.",
                 {"path": {"type": "string"}, "old_string": {"type": "string"},
                  "new_string": {"type": "string"}, "replace_all": {"type": "boolean"}},
                 ["path", "old_string", "new_string"]),
        ]
    return specs


class ToolError(Exception):
    """A refusal or failure the model should read, returned with isError."""


def resolve(path: str, base: pathlib.Path | None = None) -> pathlib.Path:
    p = pathlib.Path(os.path.expanduser(str(path)))
    if not p.is_absolute():
        p = (base or config.ROOT) / p
    return p


# What a turn's tool calls should see in their environment, by OpenCode
# session. The CLI engines set these on the engine process (think._spawn) and
# every command inherited them: which chat topic the turn answers (so `herald
# act` asks there and `herald notify --file` lands there), and a correlation id.
# Here the engine process is the OpenCode server, so think._run_opencode
# writes them to a file per session before each turn, and each tools/call,
# which names its session in `_meta["ai.opencode/sessionID"]`, picks them up.
SESSION_ENV_KEYS = ("HERALD_CHAT_TOPIC", "HERALD_TELEGRAM_TOPIC", "HERALD_RETRIEVAL_TURN",
                    "HERALD_OPENCODE_SESSION")


def _session_dir() -> pathlib.Path:
    return config.HOME / "run" / "opencode-sessions"


def write_session_env(session_id: str, values: dict) -> None:
    if not session_id or not re.fullmatch(r"[A-Za-z0-9_-]+", session_id):
        return
    try:
        folder = _session_dir()
        folder.mkdir(parents=True, exist_ok=True)
        clean = {k: str(v) for k, v in values.items() if k in SESSION_ENV_KEYS and v}
        tmp = folder / f".{session_id}.tmp"
        tmp.write_text(json.dumps(clean))
        tmp.replace(folder / f"{session_id}.json")
        cutoff = time.time() - 30 * 86400
        for old in folder.glob("*.json"):
            if old.stat().st_mtime < cutoff:
                old.unlink(missing_ok=True)
    except OSError:
        pass


def session_env(session_id: str | None) -> dict:
    if not session_id or not re.fullmatch(r"[A-Za-z0-9_-]+", str(session_id)):
        return {}
    try:
        value = json.loads((_session_dir() / f"{session_id}.json").read_text())
    except (OSError, ValueError):
        return {}
    return {k: v for k, v in value.items() if k in SESSION_ENV_KEYS and isinstance(v, str)}


def _env(private: bool) -> dict:
    """What a tool's subprocess sees: `config.tool_env` (an allowlist, never
    the OpenCode password, the MCP tokens or anything named like a secret),
    Herald's paths, and the calling turn's chat topic."""
    env = config.tool_env(config.agent_env())
    root = str(config.ROOT)
    env["HERALD_ROOT"] = root
    env["HERALD_HOME"] = str(config.HOME)
    bins = [f"{root}/bin", f"{root}/venv/bin"]
    env["PATH"] = ":".join(bins + [env.get("PATH") or "/usr/local/bin:/usr/bin:/bin"])
    for key in SESSION_ENV_KEYS:
        env.pop(key, None)
    env.update(session_env(getattr(_call, "session", None)))
    if private:
        env["HERALD_PRIVATE"] = "1"
    else:
        env.pop("HERALD_PRIVATE", None)
    return env


def _check(tool: str, tool_input: dict, cwd: str, private: bool) -> None:
    """Apply tools/guard.py. Raise ToolError with its reason on a block."""
    try:
        g = guard()
        event = {"tool_name": tool, "tool_input": tool_input, "cwd": cwd,
                 "session_id": "mcp-private" if private else "mcp"}
        # The write tiers (mailbox, calendar, contacts, sending). Not optional:
        # a guard without them must block, not wave everything through.
        allowed, reason = g.decide_tiers(event)
        if allowed:
            allowed, reason = g.decide_safety(event)
        if allowed and private:
            found = []
            if g.safety is not None:
                found += g.safety.check_private(tool, tool_input)
            if found:
                allowed, reason = False, (
                    "Blocked: this is a private session, which can read and cannot save "
                    "or change anything (" + "; ".join(found[:4]) + ").")
    except Exception as exc:  # noqa: BLE001 -- fail open, as the hook did
        try:
            guard()._log(f"ERROR mcp {type(exc).__name__}: {exc}")
        except Exception:  # noqa: BLE001
            pass
        return
    if not allowed:
        try:
            guard()._log(f"BLOCK {tool} session=mcp :: {reason[:300]}")
        except Exception:  # noqa: BLE001
            pass
        raise ToolError(reason)


def _bwrap_works() -> bool:
    if not shutil.which("bwrap"):
        return False
    try:
        r = subprocess.run(["bwrap", "--ro-bind", "/", "/", "--dev", "/dev", "--proc", "/proc",
                            "true"], capture_output=True, timeout=10)
        return r.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


_BWRAP: bool | None = None

# Running shell calls by (MCP session, JSON-RPC id), so a client's
# `notifications/cancelled` (OpenCode sends one when a turn is interrupted)
# kills the command instead of leaving it to run out its timeout.
_running: dict[tuple, subprocess.Popen] = {}
_running_lock = threading.Lock()
_call = threading.local()


def cancel_request(session: str | None, request_id) -> bool:
    with _running_lock:
        proc = _running.get((session, request_id))
    if proc is None or proc.poll() is not None:
        return False
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except ProcessLookupError:
        return False
    return True


def private_read_only(command: str) -> str | None:
    """Why `command` is not plainly read-only, or None if it is."""
    from . import safety  # noqa: PLC0415
    if re.search(r"(?<![0-9&])>(?!&|\s*/dev/null)|>>", command.replace("2>&1", "")
                 .replace(">/dev/null", "").replace("> /dev/null", "")):
        return "output redirection writes a file"
    for pipeline in safety.all_commands(command):
        for words in pipeline:
            prog = safety.prog(words)
            if not prog:
                continue
            if prog not in READ_PROGRAMS:
                return f"`{prog}` is not on the private session's read-only list"
            opts = WRITING_OPTIONS.get(prog, ())
            if any(w == o or w.startswith(o + "=") or (o == "-i" and w.startswith("-i"))
                   for w in words[1:] for o in opts):
                return f"`{prog}` with an option that writes"
            if prog == "git":
                args = [w for w in words[1:] if not w.startswith("-")]
                if args and args[0] not in GIT_READS:
                    return f"`git {args[0]}` is not a read"
            if prog == "sqlite3" and not any(w in ("-readonly", "--readonly") for w in words):
                return "sqlite3 without -readonly"
    return None


def run_shell(command: str, *, timeout: int = 600, workdir: str | None = None,
              private: bool = False) -> str:
    global _BWRAP
    cwd = resolve(workdir) if workdir else config.ROOT
    if not cwd.is_dir():
        raise ToolError(f"no such directory: {cwd}")
    _check("Bash", {"command": command}, str(cwd), private)
    timeout = max(1, min(int(timeout or 600), 3600))
    shell = shutil.which("bash") or "/bin/sh"
    argv = [shell, "-c", command]
    if private:
        if _BWRAP is None:
            _BWRAP = _bwrap_works()
        if _BWRAP:
            argv = ["bwrap", "--ro-bind", "/", "/", "--dev", "/dev", "--proc", "/proc",
                    "--tmpfs", "/tmp", "--die-with-parent", "--chdir", str(cwd), *argv]
        else:
            why = private_read_only(command)
            if why:
                raise ToolError(
                    f"Blocked: this is a private session and no read-only sandbox is "
                    f"available on this machine, so the shell accepts only plainly "
                    f"read-only commands ({why}). Read with the `read`, `glob` and "
                    f"`grep` tools, or `herald` reading subcommands.")
    proc = subprocess.Popen(argv, cwd=str(cwd), env=_env(private), stdin=subprocess.DEVNULL,
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            start_new_session=True)
    key = getattr(_call, "key", None)
    if key is not None:
        with _running_lock:
            _running[key] = proc
    try:
        out, _ = proc.communicate(timeout=timeout)
        code = proc.returncode
        note = ""
    except subprocess.TimeoutExpired:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        out, _ = proc.communicate()
        code = None
        note = f"\n[killed after {timeout}s]"
    finally:
        if key is not None:
            with _running_lock:
                _running.pop(key, None)
    if code is not None and code < 0:
        note = f"\n[killed by signal {-code}]"
    text = out.decode("utf-8", "replace")
    if len(text) > MAX_OUTPUT:
        cut = len(text) - MAX_OUTPUT
        text = (text[: MAX_OUTPUT // 3] + f"\n[... {cut} characters omitted ...]\n"
                + text[-(2 * MAX_OUTPUT // 3):])
    status = f"[exit {code}]" if code is not None else "[timed out]"
    return (text.rstrip("\n") + note + ("\n" if text else "") + status).lstrip("\n")


def read_path(path: str, offset: int | None = None, limit: int | None = None,
              private: bool = False) -> list[dict]:
    p = resolve(path)
    _check("Read", {"file_path": str(p)}, str(config.ROOT), private)
    if p.is_dir():
        entries = sorted(p.iterdir(), key=lambda e: e.name)
        lines = [e.name + ("/" if e.is_dir() else "") for e in entries[:1000]]
        if len(entries) > 1000:
            lines.append(f"[... {len(entries) - 1000} more]")
        return [{"type": "text", "text": "\n".join(lines) or "(empty directory)"}]
    if not p.exists():
        raise ToolError(f"no such file: {p}")
    suffix = p.suffix.lower()
    if suffix in IMAGE_TYPES:
        data = p.read_bytes()
        if len(data) > MAX_IMAGE:
            raise ToolError(f"{p} is {len(data)} bytes, over the {MAX_IMAGE} byte image limit")
        return [{"type": "image", "data": base64.b64encode(data).decode(),
                 "mimeType": IMAGE_TYPES[suffix]}]
    raw = p.read_bytes()
    reader = config.ROOT / "tools" / "read-document.py"
    if suffix in DOCUMENTS and reader.exists():
        r = subprocess.run([sys.executable, str(reader), str(p)], capture_output=True,
                           text=True, timeout=180, env=_env(private))
        if r.returncode == 0:
            return [{"type": "text", "text": r.stdout[: MAX_OUTPUT * 4]}]
        raise ToolError(f"could not read {p}: {(r.stderr or r.stdout).strip()[-500:]}")
    if b"\x00" in raw[:4096]:
        mime = mimetypes.guess_type(p.name)[0] or "application/octet-stream"
        raise ToolError(f"{p} is binary ({mime}, {len(raw)} bytes)")
    lines = raw.decode("utf-8", "replace").splitlines()
    start = max(1, int(offset or 1))
    count = max(1, min(int(limit or MAX_LINES), MAX_LINES))
    chunk = lines[start - 1:start - 1 + count]
    body = "\n".join(f"{n}: {line[:MAX_LINE]}" for n, line in enumerate(chunk, start))
    if start - 1 + count < len(lines):
        body += f"\n[... {len(lines) - (start - 1 + count)} more lines; read on with offset]"
    return [{"type": "text", "text": body or "(empty file)"}]


def write_path(path: str, content: str) -> str:
    p = resolve(path)
    _check("Write", {"file_path": str(p), "content": content}, str(config.ROOT), False)
    p.parent.mkdir(parents=True, exist_ok=True)
    existed = p.exists()
    p.write_text(content)
    return f"{'Overwrote' if existed else 'Created'} {p} ({len(content)} characters)"


def edit_path(path: str, old: str, new: str, replace_all: bool = False) -> str:
    p = resolve(path)
    _check("Edit", {"file_path": str(p), "old_string": old, "new_string": new},
           str(config.ROOT), False)
    if not p.is_file():
        raise ToolError(f"no such file: {p}")
    if old == new:
        raise ToolError("old_string and new_string are the same")
    text = p.read_text()
    n = text.count(old)
    if n == 0:
        raise ToolError(f"old_string not found in {p}")
    if n > 1 and not replace_all:
        raise ToolError(f"old_string matches {n} times in {p}; add context or set replace_all")
    p.write_text(text.replace(old, new) if replace_all else text.replace(old, new, 1))
    return f"Edited {p} ({n if replace_all else 1} replacement{'s' if replace_all and n > 1 else ''})"


def glob_paths(pattern: str, path: str | None = None, private: bool = False) -> str:
    base = resolve(path) if path else config.ROOT
    _check("Read", {"file_path": str(base)}, str(config.ROOT), private)
    if pattern.startswith("/"):
        base, pattern = pathlib.Path("/"), pattern.lstrip("/")
    hits = []
    for p in base.glob(pattern):
        if _is_secret(str(p)):
            continue
        try:
            hits.append((p.stat().st_mtime, p))
        except OSError:
            continue
    hits.sort(key=lambda t: t[0], reverse=True)
    out = [str(p) for _, p in hits[:200]]
    if len(hits) > 200:
        out.append(f"[... {len(hits) - 200} more]")
    return "\n".join(out) or "no matches"


def grep_paths(pattern: str, path: str | None = None, include: str | None = None,
               ignore_case: bool = False, limit: int | None = None,
               private: bool = False) -> str:
    base = resolve(path) if path else config.ROOT
    _check("Read", {"file_path": str(base)}, str(config.ROOT), private)
    limit = max(1, min(int(limit or 200), 2000))
    hidden = _secret_paths_under(base)
    rg = shutil.which("rg")
    if rg:
        argv = [rg, "-n", "--no-heading", "--color", "never", "-m", str(limit)]
        for p in hidden:
            argv += ["-g", "!" + os.path.relpath(p, base)]
        if ignore_case:
            argv.append("-i")
        if include:
            argv += ["-g", include]
        argv += ["-e", pattern, str(base)]
        r = subprocess.run(argv, capture_output=True, text=True, timeout=120)
        lines = r.stdout.splitlines()
    else:
        rx = re.compile(pattern, re.I if ignore_case else 0)
        lines = []
        files = [base] if base.is_file() else base.rglob(include or "*")
        for f in files:
            if not f.is_file() or ".git" in f.parts or _is_secret(str(f)):
                continue
            try:
                for n, line in enumerate(f.read_text(errors="replace").splitlines(), 1):
                    if rx.search(line):
                        lines.append(f"{f}:{n}:{line}")
            except OSError:
                continue
            if len(lines) >= limit:
                break
    lines = [line[:MAX_LINE] for line in lines[:limit]
             if not _is_secret(line.split(":", 1)[0])]
    return "\n".join(lines) or "no matches"


def _secret_roots() -> list[str]:
    try:
        from . import safety  # noqa: PLC0415
        return safety.load(str(config.ROOT), str(config.HOME)).secret_paths
    except Exception:  # noqa: BLE001
        return []


def _is_secret(path: str) -> bool:
    from . import safety  # noqa: PLC0415
    return bool(path) and safety.under(os.path.abspath(path), _secret_roots()) is not None


def _secret_paths_under(base: pathlib.Path) -> list[str]:
    """Literal secret paths inside `base`, to keep a recursive search out."""
    out = []
    b = os.path.realpath(str(base))
    for root in _secret_roots():
        literal = re.split(r"[*?\[]", root, maxsplit=1)[0].rstrip("/") or "/"
        for cand in {literal, os.path.realpath(literal)}:
            if cand != b and cand.startswith(b.rstrip("/") + "/"):
                out.append(cand)
    return sorted(set(out))


def call_tool(name: str, args: dict, *, private: bool = False) -> tuple[list[dict], bool]:
    """(content blocks, is_error) for one tools/call."""
    try:
        if name == "shell":
            text = run_shell(str(args.get("command") or ""), timeout=args.get("timeout") or 600,
                             workdir=args.get("workdir"), private=private)
            return [{"type": "text", "text": text}], False
        if name == "read":
            return read_path(str(args["path"]), args.get("offset"), args.get("limit"), private), False
        if name == "glob":
            return [{"type": "text", "text": glob_paths(str(args["pattern"]), args.get("path"), private)}], False
        if name == "grep":
            return [{"type": "text", "text": grep_paths(
                str(args["pattern"]), args.get("path"), args.get("include"),
                bool(args.get("ignore_case")), args.get("limit"), private)}], False
        if name in ("write", "edit"):
            if private:
                raise ToolError("Blocked: this is a private session, which can read and "
                                "cannot save or change anything. `/private off` ends it.")
            if name == "write":
                return [{"type": "text", "text": write_path(str(args["path"]), str(args.get("content", "")))}], False
            return [{"type": "text", "text": edit_path(
                str(args["path"]), str(args["old_string"]), str(args["new_string"]),
                bool(args.get("replace_all")))}], False
        raise ToolError(f"unknown tool {name!r}")
    except ToolError as exc:
        return [{"type": "text", "text": str(exc)}], True
    except KeyError as exc:
        return [{"type": "text", "text": f"missing argument {exc}"}], True
    except (OSError, ValueError, subprocess.SubprocessError, re.error) as exc:
        return [{"type": "text", "text": f"{type(exc).__name__}: {exc}"}], True


def handle(message: dict, *, private: bool = False, session: str | None = None) -> dict | None:
    """One JSON-RPC message in, its response out (None for a notification)."""
    method = message.get("method")
    mid = message.get("id")
    params = message.get("params") or {}
    if mid is None:
        if method == "notifications/cancelled":
            cancel_request(session, params.get("requestId"))
        return None
    _call.key = (session, mid)
    _call.session = ((params.get("_meta") or {}).get("ai.opencode/sessionID")
                     if isinstance(params.get("_meta"), dict) else None)
    try:
        if method == "initialize":
            asked = params.get("protocolVersion")
            result = {"protocolVersion": asked if asked in PROTOCOLS else PROTOCOLS[0],
                      "capabilities": {"tools": {"listChanged": False}},
                      "serverInfo": {"name": "herald-private" if private else "herald",
                                     "version": _version()},
                      "instructions": INSTRUCTIONS.format(root=config.ROOT)}
        elif method == "ping":
            result = {}
        elif method == "tools/list":
            result = {"tools": tool_specs(private)}
        elif method == "tools/call":
            content, is_error = call_tool(params.get("name") or "", params.get("arguments") or {},
                                          private=private)
            if not private:
                content = content + _context_note(_call.session)
            result = {"content": content, "isError": is_error}
        elif method in ("resources/list", "prompts/list"):
            result = {method.split("/")[0]: []}
        else:
            return {"jsonrpc": "2.0", "id": mid,
                    "error": {"code": -32601, "message": f"method not found: {method}"}}
    except Exception as exc:  # noqa: BLE001 -- one bad call must not kill the server
        return {"jsonrpc": "2.0", "id": mid,
                "error": {"code": -32603, "message": f"{type(exc).__name__}: {exc}"}}
    return {"jsonrpc": "2.0", "id": mid, "result": result}


def _context_note(session_id: str | None) -> list[dict]:
    """The PostToolUse hook's `additionalContext`, here: a session whose
    context is nearly full is told so with the result of its next tool call
    (lib/herald/contextwatch.py). Fails open."""
    try:
        from . import contextwatch  # noqa: PLC0415
        chat = bool(session_env(session_id).get("HERALD_CHAT_TOPIC"))
        text = contextwatch.note(session_id, chat=chat)
    except Exception:  # noqa: BLE001 -- a usage estimate never fails a tool call
        return []
    return [{"type": "text", "text": f"[Herald] {text}"}] if text else []


def _version() -> str:
    try:
        from . import __version__  # noqa: PLC0415
        return str(__version__)
    except ImportError:
        return "0"


def tokens() -> dict[str, str]:
    """Endpoint path -> bearer token. An endpoint with no token is not served."""
    out = {}
    normal = os.environ.get("HERALD_MCP_TOKEN") or config.secret("mcp.token")
    private = os.environ.get("HERALD_MCP_PRIVATE_TOKEN") or config.secret("mcp.private_token")
    if normal:
        out["/mcp"] = normal
    if private:
        out["/mcp-private"] = private
    return out


class Handler(BaseHTTPRequestHandler):
    server_version = "herald-mcp"
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):  # quieter than the default: one line per call
        if os.environ.get("HERALD_MCP_QUIET"):
            return
        sys.stderr.write("herald-mcp: " + (fmt % args) + "\n")

    def _send(self, status: int, body: bytes = b"", ctype: str = "application/json",
              headers: dict | None = None) -> None:
        self.send_response(status)
        if body:
            self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if body:
            self.wfile.write(body)

    def _authorized(self) -> tuple[bool, bool]:
        """(authorized, private) for this request's path and token."""
        path = self.path.split("?", 1)[0].rstrip("/")
        expected = self.server.tokens.get(path)
        if not expected:
            return False, False
        got = self.headers.get("Authorization", "")
        ok = hmac.compare_digest(got.encode(), f"Bearer {expected}".encode())
        return ok, path == "/mcp-private"

    def do_GET(self):
        if self.path.rstrip("/") == "/healthz":
            self._send(200, b'{"ok":true}')
            return
        ok, _ = self._authorized()
        # No server-initiated stream: every response comes back on its POST.
        self._send(405 if ok else 401)

    def do_DELETE(self):
        ok, _ = self._authorized()
        self._send(200 if ok else 401)

    def do_POST(self):
        ok, private = self._authorized()
        if not ok:
            self._send(401, b'{"error":"unauthorized"}')
            return
        try:
            length = int(self.headers.get("Content-Length") or 0)
            message = json.loads(self.rfile.read(length) or b"null")
        except (ValueError, OSError):
            self._send(400, json.dumps({"jsonrpc": "2.0", "id": None, "error": {
                "code": -32700, "message": "parse error"}}).encode())
            return
        batch = isinstance(message, list)
        session = self.headers.get("Mcp-Session-Id")
        replies = [r for r in (handle(m, private=private, session=session)
                               for m in (message if batch else [message])
                               if isinstance(m, dict)) if r is not None]
        headers = {}
        if not batch and isinstance(message, dict) and message.get("method") == "initialize":
            headers["Mcp-Session-Id"] = _secrets.token_hex(16)
        if not replies:
            self._send(202, headers=headers)
            return
        body = json.dumps(replies if batch else replies[0]).encode()
        self._send(200, body, headers=headers)


def serve(host: str | None = None, port: int | None = None) -> int:
    host = host or os.environ.get("HERALD_MCP_HOST") or "0.0.0.0"
    port = int(port or os.environ.get("HERALD_MCP_PORT") or config.get("mcp.port") or DEFAULT_PORT)
    toks = tokens()
    if not toks:
        print("herald-mcp: no token set (HERALD_MCP_TOKEN or secrets.json mcp.token); "
              "refusing to serve an unauthenticated shell.", file=sys.stderr)
        return 2
    server = ThreadingHTTPServer((host, port), Handler)
    server.daemon_threads = True
    server.tokens = toks
    print(f"herald-mcp: serving {', '.join(sorted(toks))} on {host}:{port} for {config.ROOT}",
          file=sys.stderr, flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


def shell_quote(argv: list[str]) -> str:
    return " ".join(shlex.quote(a) for a in argv)
