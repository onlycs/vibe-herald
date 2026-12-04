"""The Markdown a model writes, turned into what each network displays.

Sessions write Markdown. Signal has no markup language at all: a message is
plain text plus a list of style ranges (BOLD, ITALIC, MONOSPACE,
STRIKETHROUGH, SPOILER) counted in UTF-16 code units. Matrix takes a plain
`body` and an HTML `formatted_body`. Both are produced here from one parse, so
the two networks show the same thing.

The rule carried over from the Telegram converter this replaces: Herald parses
the Markdown itself and nothing it did not match becomes formatting. A stray
asterisk in a mail subject or a URL stays an asterisk. In the HTML output
everything that is not a tag this module emitted is escaped first, so no text
anybody else wrote can become markup.

Headings become bold lines, bullets become "•", block quotes get a bar, and a
link becomes `label (url)` in plain text (Signal links any URL it sees) and
an `<a>` in HTML.

`chunks()` splits long Markdown before conversion, at paragraph boundaries,
never inside a fenced code block unless the block alone is too long (then it
is cut on lines and each piece re-fenced), so every piece renders on its own.
"""

from __future__ import annotations

import dataclasses
import html as _html
import re

STYLES = ("BOLD", "ITALIC", "MONOSPACE", "STRIKETHROUGH", "SPOILER")


@dataclasses.dataclass
class Span:
    text: str
    styles: frozenset = frozenset()
    href: str | None = None
    pre: bool = False
    plain_only: bool = False   # shown in plain text only (a link's URL)


_FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})[^\n]*\n(.*?)(?:^ {0,3}\1[ \t]*$|\Z)", re.S | re.M)
_HEADING = re.compile(r"^\s{0,3}#{1,6}\s+(.*?)\s*#*\s*$")
_BULLET = re.compile(r"^(\s*)[-*+]\s+(.*)$")
_QUOTE = re.compile(r"^\s{0,3}>\s?(.*)$")
_HR = re.compile(r"^\s*([-*_])(?:\s*\1){2,}\s*$")

# Inline patterns, tried left to right; the earliest match wins, the longer
# marker wins a tie so ** is never read as two *.
_INLINE = [
    ("code", re.compile(r"`([^`\n]+)`")),
    ("link", re.compile(r"\[([^\]\n]+)\]\(([^)\s]+)(?:\s+\"[^\"]*\")?\)")),
    ("BOLD", re.compile(r"\*\*(?=\S)(.+?)(?<=\S)\*\*", re.S)),
    ("BOLD", re.compile(r"(?<![\w_])__(?=\S)(.+?)(?<=\S)__(?![\w_])", re.S)),
    ("STRIKETHROUGH", re.compile(r"~~(?=\S)(.+?)(?<=\S)~~", re.S)),
    ("SPOILER", re.compile(r"\|\|(?=\S)(.+?)(?<=\S)\|\|", re.S)),
    ("ITALIC", re.compile(r"(?<![\w*])\*(?=[^\s*])([^*\n]+?)(?<=\S)\*(?![\w*])")),
    ("ITALIC", re.compile(r"(?<![\w_])_(?=[^\s_])([^_\n]+?)(?<=\S)_(?![\w_])")),
]
_SAFE_SCHEME = re.compile(r"^(https?://|mailto:|matrix:|sgnl://|signal\.me/)", re.I)


def _inline(text: str, styles: frozenset = frozenset()) -> list[Span]:
    out: list[Span] = []
    pos = 0
    while pos < len(text):
        best = None
        for kind, pattern in _INLINE:
            m = pattern.search(text, pos)
            if m and (best is None or m.start() < best[1].start()
                      or (m.start() == best[1].start() and len(m.group(0)) > len(best[1].group(0))
                          and best[0] != "code")):
                best = (kind, m)
        if best is None:
            out.append(Span(text[pos:], styles))
            break
        kind, m = best
        if m.start() > pos:
            out.append(Span(text[pos:m.start()], styles))
        if kind == "code":
            out.append(Span(m.group(1), styles | {"MONOSPACE"}))
        elif kind == "link":
            label, url = m.group(1), m.group(2)
            if _SAFE_SCHEME.match(url):
                if label.strip() == url:
                    out.append(Span(url, styles, href=url))
                else:
                    out.extend(_with_href(_inline(label, styles), url))
                    out.append(Span(f" ({url})", styles, plain_only=True))
            else:
                out.append(Span(m.group(0), styles))
        else:
            out.extend(_inline(m.group(1), styles | {kind}))
        pos = m.end()
    return [s for s in out if s.text]


def _with_href(spans: list[Span], url: str) -> list[Span]:
    for s in spans:
        s.href = url
    return spans


def parse(markdown: str) -> list[Span]:
    """Markdown into styled spans. Never raises on odd input."""
    text = (markdown or "").replace("\r\n", "\n")
    spans: list[Span] = []
    pos = 0
    for m in _FENCE.finditer(text):
        spans += _blocks(text[pos:m.start()])
        body = m.group(2).rstrip("\n")
        spans.append(Span(body, frozenset({"MONOSPACE"}), pre=True))
        rest = text[m.end():]
        if rest and not rest.startswith("\n"):
            spans.append(Span("\n"))
        pos = m.end()
    spans += _blocks(text[pos:])
    # Trim the whitespace a fence or a trailing newline leaves at either end.
    while spans and not spans[0].pre and not spans[0].text.strip():
        spans.pop(0)
    while spans and not spans[-1].pre and not spans[-1].text.strip():
        spans.pop()
    if spans and not spans[0].pre:
        spans[0].text = spans[0].text.lstrip("\n")
    if spans and not spans[-1].pre:
        spans[-1].text = spans[-1].text.rstrip()
    return [s for s in spans if s.text]


def _blocks(text: str) -> list[Span]:
    out: list[Span] = []
    lines = text.split("\n")
    for i, line in enumerate(lines):
        end = "\n" if i < len(lines) - 1 else ""
        if _HR.match(line):
            out.append(Span("———" + end))
            continue
        if m := _HEADING.match(line):
            out += _inline(m.group(1), frozenset({"BOLD"}))
            out.append(Span(end))
            continue
        prefix = ""
        if m := _QUOTE.match(line):
            prefix, line = "▍", m.group(1)
        if m := _BULLET.match(line):
            prefix, line = prefix + m.group(1) + "• ", m.group(2)
        if prefix:
            out.append(Span(prefix))
        out += _inline(line)
        out.append(Span(end))
    return out


def _utf16(text: str) -> int:
    return len(text.encode("utf-16-le")) // 2


def to_signal(markdown: str) -> tuple[str, list[str]]:
    """Plain text and signal-cli `textStyle` entries ("start:length:STYLE")."""
    spans = parse(markdown)
    plain_parts: list[str] = []
    ranges: dict[str, list[list[int]]] = {s: [] for s in STYLES}
    offset = 0
    for span in spans:
        length = _utf16(span.text)
        for style in span.styles:
            runs = ranges[style]
            if runs and runs[-1][0] + runs[-1][1] == offset:
                runs[-1][1] += length
            else:
                runs.append([offset, length])
        plain_parts.append(span.text)
        offset += length
    styles = [f"{start}:{length}:{style}" for style in STYLES
              for start, length in ranges[style] if length > 0]
    return "".join(plain_parts), styles


def to_plain(markdown: str) -> str:
    return to_signal(markdown)[0]


_HTML_TAGS = {"BOLD": "strong", "ITALIC": "em", "STRIKETHROUGH": "del",
              "SPOILER": "span data-mx-spoiler", "MONOSPACE": "code"}


def escape(text: str) -> str:
    return _html.escape(text or "", quote=False)


def to_html(markdown: str) -> str:
    """Matrix `formatted_body` (org.matrix.custom.html)."""
    out: list[str] = []
    for span in parse(markdown):
        if span.plain_only:
            continue
        if span.pre:
            out.append(f"<pre><code>{escape(span.text)}</code></pre>")
            continue
        body = escape(span.text).replace("\n", "<br>")
        for style in ("MONOSPACE", "STRIKETHROUGH", "ITALIC", "BOLD", "SPOILER"):
            if style in span.styles:
                tag = _HTML_TAGS[style]
                body = f"<{tag}>{body}</{tag.split()[0]}>"
        if span.href:
            body = f'<a href="{_html.escape(span.href, quote=True)}">{body}</a>'
        out.append(body)
    return "".join(out)


def code_block(text: str) -> str:
    """Text as a fenced block, with a fence it cannot close early."""
    fence = "```"
    while fence in (text or ""):
        fence += "`"
    return f"{fence}\n{text}\n{fence}"


# -- splitting --------------------------------------------------------------

def _units(markdown: str) -> list[tuple[str, bool]]:
    """Paragraphs and fenced blocks, in order: (source, is_fence)."""
    text = (markdown or "").replace("\r\n", "\n")
    units: list[tuple[str, bool]] = []
    pos = 0
    for m in _FENCE.finditer(text):
        units += [(p, False) for p in text[pos:m.start()].split("\n\n") if p.strip()]
        units.append((m.group(0).rstrip("\n"), True))
        pos = m.end()
    units += [(p, False) for p in text[pos:].split("\n\n") if p.strip()]
    return units


def _cut(text: str, limit: int) -> list[str]:
    """A paragraph longer than the limit: lines, then sentences, then words."""
    out: list[str] = []
    while len(text) > limit:
        window = text[:limit]
        at = max(window.rfind("\n"), -1)
        if at < limit // 3:
            at = max(window.rfind(". "), window.rfind("? "), window.rfind("! "))
            at = at + 1 if at >= limit // 3 else -1
        if at < limit // 3:
            at = window.rfind(" ")
        if at < limit // 3:
            at = limit
        out.append(text[:at].rstrip())
        text = text[at:].lstrip("\n ")
    if text.strip():
        out.append(text)
    return out


def _cut_fence(block: str, limit: int) -> list[str]:
    lines = block.split("\n")
    opener, body = lines[0], lines[1:]
    fence = re.match(r"\s*(`{3,}|~{3,})", opener).group(1)
    if body and body[-1].strip() == fence:
        body = body[:-1]
    room = max(40, limit - len(opener) - len(fence) - 4)
    pieces, current = [], ""
    for line in body:
        while len(line) > room:
            if current:
                pieces.append(current)
                current = ""
            pieces.append(line[:room])
            line = line[room:]
        if len(current) + len(line) + 1 > room and current:
            pieces.append(current)
            current = ""
        current += line + "\n"
    if current:
        pieces.append(current)
    return [f"{opener}\n{p.rstrip(chr(10))}\n{fence}" for p in pieces]


def chunks(markdown: str, limit: int) -> list[str]:
    """Split Markdown into pieces of at most `limit` characters, each of which
    converts to a whole message on its own."""
    markdown = (markdown or "").strip("\n")
    if len(markdown) <= limit:
        return [markdown] if markdown else []
    out: list[str] = []
    current = ""
    for unit, fence in _units(markdown):
        pieces = ([unit] if len(unit) <= limit else
                  _cut_fence(unit, limit) if fence else _cut(unit, limit))
        for piece in pieces:
            if current and len(current) + 2 + len(piece) > limit:
                out.append(current)
                current = ""
            current = f"{current}\n\n{piece}" if current else piece
    if current.strip():
        out.append(current)
    return out
