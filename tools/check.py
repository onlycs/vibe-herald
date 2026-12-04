#!/usr/bin/env python
"""Check Herald's architecture still holds.

`herald doctor` asks whether Herald is healthy right now -- credentials, tables,
paths. This asks something different: whether the code still obeys the rules the
design depends on. It is meant to be run by a session that has just edited
Herald, before it restarts anything.

Most of these guard against changes that look harmless and fail silently. An
API key would move every invocation onto metered billing while working
perfectly. `--bare` would skip the subscription login entirely. A timer pointing
at a cycle nobody wrote sits disabled until someone enables it. A collector with
no cadence quietly runs every thirty minutes forever.
"""

from __future__ import annotations

import ast
import json
import pathlib
import re
import os
import subprocess
import sys

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "lib"))

from herald import (capabilities, config, constitution,  # noqa: E402
                    extensions, leaks, migrations, upstream)


class Checker:
    def __init__(self) -> None:
        self.failures: list[str] = []
        self.warnings: list[str] = []

    def ok(self, name: str) -> None:
        print(f"  \033[32mPASS\033[0m  {name}")

    def fail(self, name: str, detail: str) -> None:
        self.failures.append(name)
        print(f"  \033[31mFAIL\033[0m  {name}\n        {detail}")

    def warn(self, name: str, detail: str) -> None:
        self.warnings.append(name)
        print(f"  \033[33mWARN\033[0m  {name}\n        {detail}")

    def check(self, name: str, condition: bool, detail: str = "") -> None:
        self.ok(name) if condition else self.fail(name, detail)


#: Kept here as well because tests reach it through this module.
account_pattern = leaks.account_pattern


def python_files() -> list[pathlib.Path]:
    """Everything the invariants apply to -- including extensions.

    An extension is someone's own code in their own directory, which is exactly
    why it is checked rather than trusted: the rules it could break (launching
    an engine directly, writing to the user's account outside pimwrite) are the ones whose
    consequences are silent, and a personal collector is no less capable of
    breaking them than a built-in one.
    """
    out = []
    for sub in ("lib", "collectors", "cycles", "tools", "tests"):
        out += sorted((ROOT / sub).rglob("*.py"))
    out += [ROOT / "bin" / "herald", ROOT / "bin" / "herald-telegram"]
    # Bundled extensions too: on an install that enables them by default
    # their collectors run on the same timer as everything else.
    for base in (ROOT / "extensions", config.EXTENSIONS):
        if not base.is_dir():
            continue
        for ext in sorted(base.iterdir()):
            if (ext / "herald-extension.json").exists():
                out += sorted(ext.rglob("*.py"))
    # This file names every forbidden pattern in order to look for them, so
    # scanning it finds all of them. It flagged itself on the first run.
    me = pathlib.Path(__file__).resolve()
    return [p for p in out
            if p.exists() and "venv" not in p.parts and p.resolve() != me]


def main() -> int:
    c = Checker()
    files = python_files()

    print("\n\033[1msyntax\033[0m")
    bad = []
    for p in files:
        try:
            ast.parse(p.read_text())
        except SyntaxError as e:
            bad.append(f"{p.relative_to(ROOT)}:{e.lineno} {e.msg}")
    c.check(f"{len(files)} python files parse", not bad, "; ".join(bad[:3]))

    print("\n\033[1mthe rule that cannot be broken\033[0m")
    # Only think.py may launch an engine. Everything else must go through it.
    launchers = []
    for p in files:
        if p.name == "think.py":
            continue
        text = p.read_text()
        for m in re.finditer(r'^\s*(?:cmd|proc).*?\[\s*"(claude|codex|kiro-cli)"', text, re.M):
            launchers.append(f"{p.relative_to(ROOT)}: launches {m.group(1)!r}")
    c.check("only lib/herald/think.py launches an engine", not launchers,
            "; ".join(launchers[:3]) + ". Route it through think.think() instead.")

    # The opencode engine is an HTTP client, so "launching" it is sending a
    # prompt to the OpenCode server. lib/herald/opencode.py defines that call;
    # only think.py may make it.
    prompters = []
    for p in files:
        if p.name in ("think.py", "opencode.py") or "tests" in p.parts:
            continue
        text = p.read_text()
        if re.search(r"\.prompt\(\s*\w+\s*,", text) and "opencode" in text:
            prompters.append(str(p.relative_to(ROOT)))
        if re.search(r"/api/session/[^\"']*/prompt", text):
            prompters.append(str(p.relative_to(ROOT)))
    c.check("only lib/herald/think.py sends a prompt to the OpenCode server", not prompters,
            ", ".join(sorted(set(prompters))[:3]) + ". Route it through think.think() instead.")

    bare = [str(p.relative_to(ROOT)) for p in files if "--bare" in p.read_text()]
    c.check("no --bare anywhere", not bare,
            f"{', '.join(bare)} — bare mode does not read the subscription login, "
            f"so it would demand an API key.")

    keyed = [str(p.relative_to(ROOT)) for p in files
             if re.search(r'os\.environ\[["\'](?:ANTHROPIC|OPENAI|CODEX|KIRO)_API_KEY',
                          p.read_text())]
    c.check("nothing sets an engine API key", not keyed, ", ".join(keyed))

    # The tiers, held to the program's own files. Amber writes to the mailbox,
    # calendars, tasks and contacts (IMAP and DAV) go through pimwrite.py, which
    # logs them; red ones (SMTP sends, scheduling POSTs, mailbox expunges) go
    # through red.py, which acts only on the user's tap. The classification
    # lives in lib/herald/policy.py so this, the runtime guard hook and the door
    # all agree on it.
    #
    # This used to be a regex that knew two services and nothing else, so a
    # third was invisible to it -- the gap an unlogged upload walked through on
    # 12 Sep 2026. It also matched prose: the policy scanner parses code, so a
    # docstring or test string that *names* a dangerous method no longer counts
    # as calling it.
    from herald import policy  # noqa: PLC0415 -- lib is on the path by now
    red_door = (ROOT / "lib" / "herald" / "red.py").resolve()
    amber_door = (ROOT / "lib" / "herald" / "pimwrite.py").resolve()
    rogue_red, rogue_amber = [], []
    for p in files:
        where = p.resolve()
        for call in policy.writes(p.read_text()):
            line = f"{p.relative_to(ROOT) if ROOT in p.parents else p}: {call}"
            if call.tier == policy.RED and where != red_door:
                rogue_red.append(line)
            elif call.tier == policy.AMBER and where not in (amber_door, red_door):
                rogue_amber.append(line)
    c.check("only lib/herald/red.py sends, shares or permanently deletes",
            not rogue_red,
            "; ".join(rogue_red[:3]) + ". Red actions go through red.py, which "
            "acts only on the user's tap.")
    c.check("only lib/herald/pimwrite.py writes to the mailbox, calendars and contacts",
            not rogue_amber,
            "; ".join(rogue_amber[:3]) + ". Route it through pimwrite so it is logged.")

    # The runtime half. check.py can only see tracked files; a script a session
    # writes and runs is caught by tools/guard.py as a PreToolUse hook, and a
    # guard that is not installed guards nothing.
    #
    # `.claude/settings.json` is generated per install and gitignored, so a clone
    # nobody has set up -- which is what CI runs -- has no settings at all. That
    # is "not set up yet", not "broken", and confusing the two is how three
    # earlier checks broke the bare-checkout test. So: no settings file is a
    # warning; a settings file that exists without the guard is a failure,
    # because that is a real install running unguarded.
    settings = ROOT / ".claude" / "settings.json"
    if not settings.exists():
        c.warn("the tier guard hook is installed for sessions",
               "no .claude/settings.json yet, so sessions here are unguarded "
               "until `herald ext sync` runs.")
    else:
        try:
            hooks = json.loads(settings.read_text()).get("hooks", {}).get("PreToolUse", [])
        except (OSError, ValueError):
            hooks = []
        guarded = any("tools/guard.py" in (h.get("command") or "")
                      for block in hooks for h in block.get("hooks", []))
        c.check("the tier guard hook is installed for sessions", guarded,
                "tools/guard.py is not in .claude/settings.json PreToolUse, so "
                "sessions on this install are unguarded. Run `herald ext sync`.")

    # Installed is not the same as working. A guard that crashes on import exits
    # 1 rather than 2, and Claude Code treats that as a non-blocking hook error:
    # the call proceeds and nothing anywhere says the guard is dead. That exact
    # failure turned up in testing on 12 Sep 2026, before the hook was live. So
    # run it for real against a red call and require it to block.
    probe = {"tool_name": "Bash", "cwd": str(ROOT), "tool_input": {
        "command": "python3 -c 'import smtplib; s.sendmail(1, 2, 3)'"}}
    # Aliased locally: main() imports some of these again further down, which
    # makes the bare names local to the whole function and unbound up here.
    # That crashed check.py outright on the first run of this probe.
    import json as _json  # noqa: PLC0415
    import os as _os  # noqa: PLC0415
    import subprocess as _subprocess  # noqa: PLC0415
    import sys as _sys  # noqa: PLC0415
    try:
        rc = _subprocess.run(
            [_sys.executable, str(ROOT / "tools" / "guard.py")],
            input=_json.dumps(probe), capture_output=True, text=True, timeout=20,
            env={**_os.environ, "HERALD_GUARD_PROBE": "1"}).returncode
    except (OSError, _subprocess.SubprocessError):
        rc = None
    c.check("the tier guard actually blocks a red call", rc == 2,
            f"tools/guard.py exited {rc} on a synthetic red call instead of 2, "
            f"so sessions are unguarded. Run it by hand to see why.")
    kiro_probe = {**probe, "tool_name": "execute_bash"}
    try:
        rc = _subprocess.run(
            [_sys.executable, str(ROOT / "tools" / "kiro_hook.py")],
            input=_json.dumps(kiro_probe), capture_output=True, text=True, timeout=20,
            env={**_os.environ, "HERALD_GUARD_PROBE": "1"}).returncode
    except (OSError, _subprocess.SubprocessError):
        rc = None
    c.check("Kiro's native tool adapter blocks a red call", rc == 2,
            f"tools/kiro_hook.py exited {rc}, expected 2")

    # The same proof for Herald's own safety rules (lib/herald/safety.py),
    # which since 4 Oct 2026 may be the only check a Claude session has. A
    # probe against the git rule rather than egress, so it does not depend on
    # what the user has put on their allowlist. If the user has set the rule to
    # warn or off, blocking is not expected, and that is their choice.
    sys.path.insert(0, str(ROOT / "lib"))
    from herald import safety as _safety  # noqa: PLC0415
    git_mode = _safety.load(str(ROOT), str(config.HOME)).mode("git_destructive")
    try:
        rc = _subprocess.run(
            [_sys.executable, str(ROOT / "tools" / "guard.py")],
            input=_json.dumps({"tool_name": "Bash", "cwd": str(ROOT), "tool_input": {
                "command": "git reset --hard HEAD"}}),
            capture_output=True, text=True, timeout=20,
            env={**_os.environ, "HERALD_GUARD_PROBE": "1"}).returncode
    except (OSError, _subprocess.SubprocessError):
        rc = None
    c.check("Herald's safety rules actually block", rc == (2 if git_mode == "block" else 0),
            f"tools/guard.py exited {rc} on `git reset --hard` with git_destructive "
            f"set to {git_mode}. Run `herald safety test git reset --hard` to see why.")

    # The root daemon runs as root from an installed copy, under `python3 -I`.
    # Anything it imported from outside the standard library would be code the
    # user's account -- and so every session -- could edit. See bin/herald-rootd.
    import ast as _ast  # noqa: PLC0415
    rootd = ROOT / "bin" / "herald-rootd"
    if rootd.exists():
        tree = _ast.parse(rootd.read_text())
        mods = {(n.module or "").split(".")[0] for n in _ast.walk(tree)
                if isinstance(n, _ast.ImportFrom) and n.level == 0}
        mods |= {a.name.split(".")[0] for n in _ast.walk(tree)
                 if isinstance(n, _ast.Import) for a in n.names}
        relative = any(isinstance(n, _ast.ImportFrom) and n.level for n in _ast.walk(tree))
        foreign = sorted(m for m in mods if m and m not in _sys.stdlib_module_names
                         and m != "__future__")
        c.check("bin/herald-rootd imports only the standard library",
                not foreign and not relative,
                f"it imports {', '.join(foreign) or 'something relative'}; a root "
                f"process must not load code the user's account can edit")

    # Neither engine falls back to the other inside a run. Auto, which moves
    # a topic between runs, lives in routing.py and the bridge. The fallback that
    # came out on 9 September 2026 carried a transcript between them; what
    # exists since 22 September 2026 is a choice made before the run. The
    # tell-tale of a fallback creeping back is a second engine launched from
    # inside a failure path, so: think.py may name both CLIs, but only in
    # the two builders, never in think() itself.
    think_src = (ROOT / "lib" / "herald" / "think.py").read_text()
    body = think_src[think_src.index("\ndef think("):]
    revived = [m.group(0) for m in re.finditer(r'\["(?:claude|codex)"', body)]
    c.check("think() chooses an engine, it does not fall back to one", not revived,
            "think() builds an engine command itself; launching belongs in "
            "_run_claude/_run_codex, and a failure must not start the other engine.")

    print("\n\033[1mcollectors\033[0m")
    known = set(capabilities.registry())
    collector_files = sorted((ROOT / "collectors").glob("*.py"))
    for ext in sorted(config.EXTENSIONS.glob("*/collectors/*.py")) \
            if config.EXTENSIONS.is_dir() else []:
        collector_files.append(ext)
    # A bundled extension's collectors, once it is on: off, its capabilities
    # are not registered and it runs nowhere.
    for ext in extensions.enabled():
        if ext.bundled:
            collector_files += list(ext.collectors().values())
    for p in collector_files:
        if p.stem.startswith("_"):
            continue
        try:
            label = str(p.relative_to(ROOT))
        except ValueError:
            label = f"{p.parent.parent.name}/{p.parent.name}/{p.name}"
        text = p.read_text()
        missing = [k for k in ("NAME =", "CADENCE_MINUTES =", "REQUIRES =",
                               "def collect(") if k not in text
                   and not (k == "def collect(" and re.search(r"^collect\s*=", text, re.M))]
        if missing:
            # REQUIRES is the newest of these and the easiest to leave off. A
            # collector without it runs for everyone, including the people who
            # never connected the source it reads -- which is a traceback every
            # thirty minutes about a credential they were never asked for.
            c.fail(label, f"missing {', '.join(missing)}")
            continue
        if "collector.main" not in text:
            c.fail(label, "no collector.main() entry point")
            continue
        m = re.search(r"^REQUIRES\s*=\s*\(([^)]*)\)", text, re.M)
        declared = {part.strip().strip("\"'") for part in (m.group(1) if m else "").split(",")
                    if part.strip()}
        unknown = declared - known
        if unknown:
            c.fail(label, f"requires unknown capabilit{'y' if len(unknown) == 1 else 'ies'} "
                          f"{', '.join(sorted(unknown))} -- add it to "
                          f"capabilities.BUILTIN or to an extension manifest")
        else:
            c.ok(label)

    # A silently missing personal constitution means a session that does not
    # know whose agent it is -- and, on this instance, one that does not know
    # about a severe food allergy. It is generated rather than imported because
    # Claude Code will not follow the ledger symlink to resolve an @import;
    # see lib/herald/constitution.py.
    print("\n\033[1mthe rules a session actually reads\033[0m")
    c.check("config/constitution.md exists", constitution.SHARED.exists(),
            "the shared half of CLAUDE.md is missing")
    if not constitution.PERSONAL.exists():
        c.warn("ledger/identity/constitution.md exists",
               "no personal constitution: a session will not know whose agent "
               "it is. Run `herald setup`.")
    else:
        c.ok("ledger/identity/constitution.md exists")
    # A checkout nobody has set up yet legitimately has neither file. Failing
    # there would mean a fresh clone -- and CI, which is exactly that -- could
    # never be green.
    if not constitution.OUTPUT.exists() and not constitution.PERSONAL.exists():
        c.warn("CLAUDE.md is current", "not generated yet; `herald setup` does it")
    else:
        c.check("CLAUDE.md is current", constitution.current(),
                "it has drifted from config/constitution.md or "
                "ledger/identity/constitution.md. If the difference is an edit "
                "you made to CLAUDE.md itself, move it into one of those two "
                "files -- CLAUDE.md is generated. Then run `herald constitution`.")

    # What this install is allowed to do to its own program, and whether the
    # state on disk still matches that. A tracking install that has drifted
    # cannot fast-forward, and finds out weeks later when an update refuses.
    print("\n\033[1mthis install's relationship to the program\033[0m")
    mode = upstream.mode()
    release = upstream.current_release()
    print(f"  \033[2mmode {mode}, version {upstream.version()}"
          f"{', ' + release if release else ', no release tag'}\033[0m")
    configured = config.CONFIG_PATH.exists()
    if mode == "tracking" and not configured:
        # Nobody has run setup here, so "tracking" is only the default rather
        # than a choice, and demanding the guard that enforces it is wrong.
        # This is a checkout, not an install -- which is exactly what CI is,
        # and how this was found.
        c.warn("this checkout has no install behind it",
               f"no {config.CONFIG_PATH.name} in {config.HOME}; `herald setup` "
               f"decides whether this follows upstream or owns its program")
    elif mode == "tracking":
        local = upstream.local_changes()
        c.check("the program directory is unmodified",
                not local["modified"] and not local["commits"],
                f"{len(local['modified'])} edited file(s) and "
                f"{len(local['commits'])} local commit(s). A tracking install "
                f"updates by fast-forward, which cannot happen over these. "
                f"Reset them, or `herald mode fork` to keep them and stop "
                f"updating.")
        c.check("commits are refused by a git hook", upstream.hook_installed(),
                "the pre-commit hook is missing, so nothing but a prompt is "
                "stopping a session from editing the program. "
                "`herald mode tracking` reinstalls it.")
    elif mode == "maintainer":
        if upstream.hook_installed():
            c.warn("no tracking hook on a maintainer install",
                   "the pre-commit hook that refuses commits is installed here, "
                   "which will block your own work. `herald mode maintainer`.")
        else:
            c.ok("this install may commit and push")
        waiting = upstream.unreleased()
        if waiting:
            c.warn(f"{len(waiting)} commit(s) not in a release",
                   "other installs are still on "
                   f"{release or 'nothing'}; `herald release --preview`")
        else:
            c.ok("every commit is in a release")
    else:
        c.ok("this install is a fork and owns its program")

    print("\n\033[1mmigrations\033[0m")
    pending = migrations.pending()
    if pending:
        c.warn(f"{len(pending)} migration(s) not applied",
               ", ".join(name for name, _ in pending)
               + " -- `herald update` runs them, or migrations.run_pending()")
    else:
        c.ok(f"{len(migrations.all_migrations())} migration(s), all applied")

    print("\n\033[1mextensions\033[0m")
    exts = extensions.all_extensions()
    if not exts:
        print("  \033[2mnone installed\033[0m")
    builtin = {p.stem for p in (ROOT / "collectors").glob("*.py")}
    seen: dict[str, str] = {}
    for ext in exts:
        if "error" in ext.manifest:
            c.fail(f"extensions/{ext.path.name}",
                   f"unreadable manifest: {ext.manifest['error']}")
            continue
        problems = []
        for name in ext.collectors():
            if name in builtin:
                problems.append(f"collector {name} shadows a built-in one")
            if name in seen:
                problems.append(f"collector {name} also comes from {seen[name]}")
            seen[name] = ext.name
        for unit in ext.units():
            if not unit.name.startswith("herald-"):
                problems.append(f"unit {unit.name} should be named herald-*")
        problems += extensions.job_problems(ext)
        if problems:
            c.fail(f"extensions/{ext.name}", "; ".join(problems))
        else:
            c.ok(f"extensions/{ext.name}"
                 + ("" if ext.enabled else " (disabled)"))

    print("\n\033[1mcycles and their timers\033[0m")
    cycles = {p.stem for p in (ROOT / "cycles").glob("*.py")
              if not p.stem.startswith("_")}
    timers = {}
    for t in sorted((ROOT / "systemd").glob("herald-cycle-*.timer")):
        m = re.search(r"Unit=herald-cycle@(\w+)\.service", t.read_text())
        if m:
            timers[t.name] = m.group(1)
    for name, cycle in timers.items():
        c.check(f"{name} -> cycles/{cycle}.py", cycle in cycles,
                f"no such cycle. Write it or delete the timer.")
    for cycle in sorted(cycles - set(timers.values())):
        c.warn(f"cycles/{cycle}.py has no timer", "runnable by hand only")

    # Two repositories now, and the interesting failures are about which
    # content is in which. The program's repo must never track anything
    # personal; the person's repo holds their whole life and must stay
    # private.
    print("\n\033[1mthe program's repo tracks nothing personal\033[0m")
    # The project's own repository URL is not a leak, and on a machine where the
    # GitHub account and the login share a name it would otherwise trip the
    # account-name needle in every install instruction. Blanked before scanning
    # rather than allowlisted per file, so a home *path* containing the same
    # name is still caught.
    remote_urls = set()
    for line in subprocess.run(["git", "remote", "-v"], cwd=ROOT,
                               capture_output=True, text=True).stdout.splitlines():
        parts = line.split()
        if len(parts) >= 2:
            url = parts[1].removesuffix(".git")
            remote_urls.add(url.lower())
            if "github.com" in url:
                remote_urls.add(url.lower().split("github.com", 1)[1].lstrip(":/"))

    tracked = subprocess.run(["git", "ls-files"], cwd=ROOT,
                             capture_output=True, text=True).stdout.split()
    leaked = [f for f in tracked
              if f.startswith(("ledger/", "config/herald.json", "config/secrets.json"))]
    c.check("no ledger, config or secrets tracked here", not leaked,
            ", ".join(leaked[:5]) + " -- these belong in $HERALD_HOME.")

    ledger = ROOT / "ledger"
    if config.LEGACY_LAYOUT:
        c.warn("ledger is a symlink into $HERALD_HOME",
               "still on the pre-split layout: the ledger is a real directory "
               "inside the program's repo. Run the migration.")
    elif not config.LEDGER.exists() and not ledger.exists():
        c.warn("ledger is a symlink into $HERALD_HOME",
               f"nothing at {config.LEDGER} yet -- run `herald setup`")
    else:
        c.check("ledger is a symlink into $HERALD_HOME",
                ledger.is_symlink() and ledger.resolve() == config.LEDGER.resolve(),
                f"{ledger} does not point at {config.LEDGER}, so every relative "
                f"`ledger/...` path in a prompt or skill is wrong.")

    for path in ("ledger", "config/secrets.json"):
        r = subprocess.run(["git", "check-ignore", path], cwd=ROOT,
                           capture_output=True)
        c.check(f"{path} is gitignored", r.returncode == 0,
                "this would be pushed to GitHub")

    # Until 7 September 2026, ledger/identity/private/ was gitignored and
    # stayed local-only. The user whose instance this was extracted from decided
    # that day that they trusted GitHub's privacy for a repo that is already
    # private, and would rather have real version history for those files than
    # none. That decision's whole premise is that the repo *stays* private, so this checks the fact rather than assuming it: if it ever
    # fails, an address, medical detail and family are one
    # `gh repo edit --visibility public` away from public, and nothing else
    # here would catch it. It follows the ledger: since the split, the repo
    # that matters is $HERALD_HOME's, not the program's.
    print("\n\033[1mprivate ledger content depends on its repo staying private\033[0m")
    home = config.HOME
    if not (home / ".git").exists():
        c.warn("the ledger is versioned", f"{home} is not a git repository, so "
               "there is no history to recover a bad edit from.")
    else:
        remote = subprocess.run(["git", "remote", "get-url", "origin"], cwd=home,
                                capture_output=True, text=True).stdout.strip()
        m = re.search(r"github\.com[:/]([\w.-]+)/([\w.-]+?)(?:\.git)?$", remote)
        if not remote:
            c.warn("the ledger has an off-box copy",
                   f"{home} has no remote. Local history only -- a dead disk "
                   "takes the identity files and the journal with it.")
        elif not m:
            c.warn("ledger repo privacy is verifiable",
                   f"origin is {remote}, which is not GitHub, so this check "
                   "cannot confirm it is private. Confirm it by hand.")
        if remote:
            from herald import ledger  # noqa: PLC0415
            stuck = ledger.backlog()
            if stuck and stuck[1] >= ledger.BACKLOG_HOURS:
                c.warn("the ledger's backup is current",
                       f"{stuck[0]} commit(s) unpushed, the oldest {stuck[1]:.0f}h "
                       f"old; `git -C {home} push` says why")
        if remote and m:
            r = subprocess.run(["gh", "repo", "view", f"{m.group(1)}/{m.group(2)}",
                                "--json", "isPrivate"], capture_output=True, text=True)
            c.check("the ledger's github repo is private",
                    r.returncode == 0 and '"isPrivate":true' in r.stdout,
                    f"gh repo view says otherwise ({r.stdout.strip() or r.stderr.strip()})"
                    " -- identity/private/ is versioned there")

    # The program's repo is public. Its own owner is the most likely person to
    # put something personal in it -- Herald was one person's agent for three
    # days before it was anybody else's, and every file here was written while
    # sitting next to a ledger full of real data. So the denylist is derived
    # from *this* install rather than hardcoded: whatever this user's name,
    # address and credentials are, none of them may appear in a tracked file.
    print("\n\033[1mnothing personal in the tracked tree\033[0m")
    def _scan_tracked_tree() -> None:
        # The needles, the credential shapes and the blanking of this repo's own
        # URL all live in lib/herald/leaks.py, which `herald ext check` uses
        # too, so an extension is held to exactly this before it is published.
        # Untracked files count too: `git add -A` commits them, and on 27 Oct
        # 2026 a new file carrying the user's name passed this check because it
        # ran before the file was staged, then went out in the push.
        tracked = subprocess.run(["git", "ls-files", "--cached", "--others", "--exclude-standard"],
                                 cwd=ROOT, capture_output=True, text=True).stdout.splitlines()
        # A copyright line is attribution, which is the one place the author's name
        # belongs in a public repository. Nothing else is exempt.
        hits = leaks.scan(ROOT, tracked, allowed={"LICENSE"})
        c.check(f"{len(tracked)} tracked files carry nothing personal", not hits,
                "; ".join(hits[:6])
                + ". This repository is public: move it to $HERALD_HOME.")

    if upstream.may_self_edit():
        _scan_tracked_tree()
    else:
        # A tracking install's tree is upstream's, byte for byte, and not
        # this person's to change. Scanning it against *their* name can only
        # ever produce a false positive -- "Test", "Will", "Grace", "Mark"
        # -- and a failing check they cannot fix, which then refuses
        # restarts and calls every update broken. Found by naming a
        # rehearsal user "Test Person".
        print("  \033[2mtracking install: the tree is upstream's, nothing here "
              "is yours to leak\033[0m")

    print("\n\033[1mexecutables\033[0m")
    import os
    for b in ("bin/herald", "bin/herald-brain", "bin/herald-telegram",
              "bin/herald-supervisor", "tools/install-units.sh"):
        p = ROOT / b
        c.check(b, p.exists() and os.access(p, os.X_OK), "not executable")

    print("\n\033[1minstalled units match the repo\033[0m")
    dest = pathlib.Path.home() / ".config" / "systemd" / "user"
    # Units are templates: {{ROOT}} is filled in at install
    # time, so the installed copy is compared against the rendered source
    # rather than the raw one.
    sys.path.insert(0, str(ROOT))
    from setup import services  # noqa: PLC0415
    in_container = services.platform_name() == "container"
    if in_container:
        print("  \033[2ma container: bin/herald-supervisor runs the jobs, and "
              "no unit is installed\033[0m")
    for p in ([] if in_container else services.unit_sources()):
        live = dest / p.name
        rendered = services.render(p.read_text())
        if not live.exists():
            c.warn(p.name, "not installed — run `herald services install`")
        elif live.read_text() != rendered:
            c.warn(p.name, "installed copy differs — run `herald services install`")
        else:
            c.ok(p.name)
    ext_units = {u.name for ext in extensions.all_extensions() for u in ext.units()}
    ext_units |= set([] if in_container else services.extension_units())
    for live in sorted(dest.glob("herald-*")):
        if live.name in ext_units or (ROOT / "systemd" / live.name).exists():
            continue
        c.warn(live.name, "installed but belongs to no repo or extension — orphan")

    print()
    if c.failures:
        print(f"\033[31m{len(c.failures)} failure(s)\033[0m"
              + (f", {len(c.warnings)} warning(s)" if c.warnings else ""))
        return 1
    print(f"\033[32marchitecture holds\033[0m"
          + (f" ({len(c.warnings)} warning(s))" if c.warnings else ""))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
