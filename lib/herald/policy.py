"""What each outward action is: green, amber or red.

The constitution's three tiers used to live in three places that each encoded
them separately and disagreed at the edges: prose in the constitution, a regex
in tools/check.py that knew about some writes and not others, and a
`tier="amber"` default on every write-door function that nothing ever
validated. An audit on 12 Sep 2026 found the gap the disagreement left: a
conversation uploaded a file through a runtime script, which is amber by the
constitution's own words, and it never touched the door, never hit the regex,
and was logged only because the session happened to remember to.

So this module is the one place the classification lives, as data, and every
enforcement point reads it:

    tools/check.py          which tracked files may make which writes
    tools/guard.py          the hook that stops a session's runtime script
                            from doing the same thing outside the door
    lib/herald/pimwrite.py  validates the tier it records (through db)
    lib/herald/red.py       the only module that carries out a red action

The tiers, restated as what they mean for code:

    green   read-only, or a draft nobody sees. No gate, no log required.
    amber   a reversible write only the user sees. Must go through pimwrite,
            which logs it before returning, so the digest can report it.
    red     another person sees it, it is irreversible, or it spends money.
            Must go through red.py, which refuses to act without an approval
            the user tapped on their phone.

The writes it knows are the protocols Herald's account speaks (this replaced a
classifier of Google API client calls when Google was removed):

    SMTP    sendmail / send_message                          red: it reaches a person
    IMAP    STORE, COPY, MOVE, APPEND, CREATE, RENAME,       amber
            SUBSCRIBE, UID EXPUNGE <one uid>
            EXPUNGE (every \\Deleted message), DELETE        red: irreversible
            (a whole mailbox), SETACL / DELETEACL (sharing)
    DAV     PUT, DELETE, MKCALENDAR, MKCOL, PROPPATCH,       amber
            MOVE, COPY, PATCH, LOCK
            POST (a CalDAV scheduling outbox sends iTIP      red: it reaches a person
            invitations), ACL (sharing)

**A classifier for a safety control has to be conservative in one direction
only.** Anything it cannot read as a known harmless IMAP command on a mailbox
is treated as a write, and anything ambiguous between amber and red is red.

Detection is AST-based on purpose. The first detector was a regex over text,
and the very audit that motivated this matched its own journal entry -- a
heredoc of prose *describing* a sharing call -- as a real one. A string literal
or a comment that names a method is a Constant node, not a Call, so parsing
tells code from prose where a regex cannot. The regex remains only as a
fallback for fragments that do not parse, with strings and comments stripped.

Method names like `append`, `store` and `delete` are everywhere in Python, so
each family is only looked for in code that mentions its protocol (`imap`,
`smtplib`, a DAV word), and IMAP's `append`/`copy`/`move` only with the
argument counts imaplib's take. A list's `append(x)` is never a mailbox write.

What this is not: a sandbox. A session determined to evade it can build a
method name at runtime. It is a tripwire against the accidental bypass that
actually happened, and the thing that stops a *fooled* session is the tap in
red.py, which no amount of code in the session can perform.
"""

from __future__ import annotations

import ast
import io
import re
import tokenize
from dataclasses import dataclass

GREEN, AMBER, RED = "green", "amber", "red"
TIERS = (GREEN, AMBER, RED)

# --------------------------------------------------------------------------
# Protocol writes
# --------------------------------------------------------------------------

_IMAP_GATE = re.compile(r"(?i)imap")
_SMTP_GATE = re.compile(r"smtplib|SMTP")
_DAV_GATE = re.compile(r"(?i)caldav|carddav|webdav|\bdav\b|mkcalendar|text/calendar|"
                       r"text/vcard|pimwrite|\.ics\b")

#: IMAP UID sub-commands that change something, by tier.
IMAP_UID_WRITES = {"STORE": AMBER, "COPY": AMBER, "MOVE": AMBER, "EXPUNGE": AMBER}

#: IMAP client methods that change something: name -> (tier, argument counts).
#: An argument count of None means any.
IMAP_METHODS = {
    "store": (AMBER, (3,)), "copy": (AMBER, (2,)), "move": (AMBER, (2,)),
    "append": (AMBER, (4,)), "create": (AMBER, (1,)), "rename": (AMBER, (2,)),
    "subscribe": (AMBER, (1,)), "unsubscribe": (AMBER, (1,)),
    "setannotation": (AMBER, None), "setquota": (AMBER, None),
    "expunge": (RED, (0,)), "delete": (RED, (1,)),
    "setacl": (RED, None), "deleteacl": (RED, None),
}

#: HTTP methods that change something on a DAV server, by tier.
DAV_WRITES = {"PUT": AMBER, "DELETE": AMBER, "MKCALENDAR": AMBER, "MKCOL": AMBER,
              "PROPPATCH": AMBER, "MOVE": AMBER, "COPY": AMBER, "PATCH": AMBER,
              "LOCK": AMBER, "POST": RED, "ACL": RED}
_HTTP_VERBS = {"put": "PUT", "delete": "DELETE", "post": "POST", "patch": "PATCH"}

SMTP_SENDS = ("sendmail", "send_message")


def classify(resource: str, method: str) -> str:
    """Tier for one write, by protocol and command. Unknown is amber."""
    method_u = method.upper()
    if resource == "smtp":
        return RED
    if resource == "imap":
        if method.lower() in IMAP_METHODS:
            return IMAP_METHODS[method.lower()][0]
        return IMAP_UID_WRITES.get(method_u, AMBER)
    if resource == "dav":
        return DAV_WRITES.get(method_u, AMBER)
    return AMBER


# --------------------------------------------------------------------------
# Connector tools a session can call directly: mcp__<server>__<tool>
# --------------------------------------------------------------------------

_MCP_RED = re.compile(
    r"(^|_)(send|forward|reply|share|invite|publish|post|delete_(message|thread|file)"
    r"|permanently|empty_trash)(_|$)")
_MCP_GREEN = re.compile(
    r"(^|_)(get|list|search|read|fetch|find|query|view|download|export)(_|$)"
    r"|(^|_)(create|update)_draft(_|$)|(^|_)get_draft")


def classify_mcp(tool_name: str) -> str | None:
    """Tier for a connector tool, or None if it is not a connector tool.

    Classified by the verb in the tool's name. That is heuristic by nature --
    connectors name things however they like -- so the unknown case falls to
    amber, never green, and anything that sounds like reaching a person is red.
    """
    if not tool_name.startswith("mcp__"):
        return None
    verb = tool_name.split("__")[-1].lower()
    if _MCP_RED.search(verb):
        return RED
    if _MCP_GREEN.search(verb):
        return GREEN
    return AMBER


# --------------------------------------------------------------------------
# Finding calls in code
# --------------------------------------------------------------------------

@dataclass(frozen=True)
class Call:
    resource: str           # smtp, imap or dav
    method: str
    tier: str
    line: int

    def __str__(self) -> str:
        return f"{self.resource} {self.method} [{self.tier}] line {self.line}"


def _literal(node) -> str | None:
    return node.value if isinstance(node, ast.Constant) and isinstance(node.value, str) else None


def _keyword(node: ast.Call, name: str):
    return next((k.value for k in node.keywords if k.arg == name), None)


#: IMAP method names common enough elsewhere (`d.copy()`, `coll.delete(x)`,
#: `fs.move(a, b)`) that they count only on something that looks like a client.
_GENERIC = {"create", "delete", "rename", "copy", "move", "store",
            "subscribe", "unsubscribe"}


def _imap_client(node) -> bool:
    text = ast.unparse(node).lower()
    return ("imap" in text or "client" in text or "mail" in text or "box" in text
            or text in ("c", "m", "conn", "server", "srv", "i"))


def _http_client(node) -> bool:
    """Whether `node.put(...)` is an HTTP client: `requests`, or a session.

    `mock.patch(...)`, `queue.put(...)` and `cache.delete(...)` are not."""
    text = ast.unparse(node).lower()
    return text == "requests" or "session" in text or text in ("s", "http", "client")


def _from_ast(tree: ast.AST, src: str) -> list[Call]:
    imap, smtp, dav = (bool(g.search(src)) for g in (_IMAP_GATE, _SMTP_GATE, _DAV_GATE))
    found = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        line = getattr(node, "lineno", 0)
        func = node.func
        # urllib.request.Request(url, data, method="PUT")
        if dav and isinstance(func, (ast.Attribute, ast.Name)) and \
                (func.attr if isinstance(func, ast.Attribute) else func.id) == "Request":
            verb = _literal(_keyword(node, "method"))
            if verb and verb.upper() in DAV_WRITES:
                found.append(Call("dav", verb.upper(), classify("dav", verb), line))
            continue
        if not isinstance(func, ast.Attribute):
            continue
        method = func.attr
        nargs = len(node.args) + len(node.keywords)
        if method == "sendmail" or (method == "send_message" and smtp):
            found.append(Call("smtp", method, RED, line))
            continue
        if imap and method == "uid" and node.args:
            sub = _literal(node.args[0])
            if sub is None:
                found.append(Call("imap", "UID ?", AMBER, line))
            elif sub.upper() in IMAP_UID_WRITES:
                found.append(Call("imap", f"UID {sub.upper()}", IMAP_UID_WRITES[sub.upper()], line))
            continue
        if imap and method.lower() in IMAP_METHODS:
            tier, counts = IMAP_METHODS[method.lower()]
            if method.lower() in _GENERIC and not _imap_client(func.value):
                continue
            if counts is None or len(node.args) in counts and not node.keywords:
                found.append(Call("imap", method.upper(), tier, line))
                continue
        if dav and method == "request" and node.args:
            verb = _literal(node.args[0])
            if verb and verb.upper() in DAV_WRITES:
                found.append(Call("dav", verb.upper(), classify("dav", verb), line))
            continue
        if dav and method in _HTTP_VERBS and nargs >= 1 and _http_client(func.value):
            verb = _HTTP_VERBS[method]
            found.append(Call("dav", verb, classify("dav", verb), line))
    return found


# For fragments that do not parse. Strings are stripped first, so only the
# names that cannot be anything else are looked for.
_FALLBACK = (
    (re.compile(r"\.\s*sendmail\s*\("), None, "smtp", "sendmail"),
    (re.compile(r"\.\s*send_message\s*\("), _SMTP_GATE, "smtp", "send_message"),
    (re.compile(r"\.\s*expunge\s*\(\s*\)"), _IMAP_GATE, "imap", "expunge"),
    (re.compile(r"\.\s*uid\s*\("), _IMAP_GATE, "imap", "UID ?"),
    (re.compile(r"\brequests\s*\.\s*(put|delete|patch)\s*\("), _DAV_GATE, "dav", "PUT"),
    (re.compile(r"\brequests\s*\.\s*post\s*\("), _DAV_GATE, "dav", "POST"),
)


def _strip_strings_and_comments(src: str) -> str:
    """Blank out string literals and comments, keeping line structure.

    For fragments that do not parse as a whole. Tokenising still works on most
    of them, and it is what lets the fallback ignore prose the way the AST path
    does.
    """
    out = []
    try:
        for tok in tokenize.generate_tokens(io.StringIO(src).readline):
            if tok.type in (tokenize.STRING, tokenize.COMMENT):
                out.append(" ")
            else:
                out.append(tok.string)
    except (tokenize.TokenError, IndentationError, SyntaxError):
        # Unterminated input. Drop anything inside quotes crudely rather than
        # scanning prose as code.
        return re.sub(r"(\"\"\"|\'\'\')[\s\S]*?(\1|$)|\"[^\"\n]*\"|'[^'\n]*'|#.*",
                      " ", src)
    return " ".join(out)


def find_calls(src: str) -> list[Call]:
    """Mailbox, mail-sending and DAV writes in a piece of Python source, classified."""
    try:
        return _from_ast(ast.parse(src), src)
    except (SyntaxError, ValueError):
        pass
    code = _strip_strings_and_comments(src)
    found = []
    for pattern, gate, resource, method in _FALLBACK:
        if gate is not None and not gate.search(src):
            continue
        for _ in pattern.finditer(code):
            found.append(Call(resource, method, classify(resource, method), 0))
    return found


def writes(src: str) -> list[Call]:
    """Only the calls that change something."""
    return [c for c in find_calls(src) if c.tier != GREEN]


def worst(calls) -> str:
    """The highest tier among a set of calls, or green for none."""
    tiers = {c.tier if isinstance(c, Call) else c for c in calls}
    if RED in tiers:
        return RED
    if AMBER in tiers:
        return AMBER
    return GREEN


def validate_tier(tier: str) -> str:
    if tier not in TIERS:
        raise ValueError(f"unknown tier {tier!r}; must be one of {TIERS}")
    return tier
