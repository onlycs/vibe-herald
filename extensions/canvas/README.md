# canvas

> Vendored from https://github.com/benmross/herald-canvas at commit
> 6eea34a0d07b8404ccacf8c866051d2035b8c874, no license file upstream (the same
> author's Herald is MIT), by Ben Ross. Adapted for a headless container: see
> "Changes from upstream" below.

A Herald extension that reads Canvas LMS for you: your active courses, grades,
submission state, announcements and inbox headers. Anything that changes
Canvas (a submission, a message) is shown to you in chat exactly as it will
be sent and happens only after you approve it.

It is bundled with this Herald and on by default. It points at UMD's Canvas
("ELMS", `https://umd.instructure.com`) unless `canvas.base_url` says
otherwise.

## How Herald gets into Canvas: your browser session

There is no API token: UMD students cannot count on being allowed to make one.
Herald uses the session your own Canvas login creates (the `canvas_session`
cookie), replayed against Canvas's API (`lib/canvas_access/session.py`):
cookies only, never an `Authorization` header; the CSRF token from the
`_csrf_token` cookie on writes (fetched from the Canvas root if missing, and
refreshed once on a 422); every rotated cookie saved. The cookies live in
`canvas.auth_dir` (default `$HERALD_HOME/canvas`, mode 700), never in
secrets.json, a log or a model's context.

How a session arrives, all checked with `GET /api/v1/users/self` before it is
kept:

1. **The browser extension** (`browser/canvas-bridge/` in this repository).
   It watches `canvas_session` in your browser and, whenever it changes and
   Canvas says it is signed in, posts the Canvas cookies to Herald's browser
   bridge (port 8791). Herald keeps any fresh, verified cookie, asked for or
   not. Pair it with `/pair` in chat.
2. **A pasted cookie.** When Herald asks in chat (a card with a code), send
   the `canvas_session` value (or a `canvas_session=...; ...` header, or a
   `Cookie: ...` line) as your next message there. The chat bridge hands it
   straight to `herald-canvas connect`; it never becomes a turn, a log row or
   model input. From a terminal: `herald-canvas connect` and paste on stdin.

Keeping it alive: the `keepalive` job (`herald-canvas keepalive`, every ten
minutes, a manifest job the supervisor runs) makes one API request, which
stops the session idling out and saves any rotated cookie.

When it lapses anyway:

- The keepalive job (or `herald-canvas`, when a session asked for Canvas)
  opens a login request on the browser bridge and sends a **Web Push** to
  every browser subscribed at `<bridge>/push/`: "Herald needs Canvas, tap to
  log in". The tap opens your Canvas login page (from Herald's own config,
  never from the push); UMD's SSO often signs you straight back in, otherwise
  sign in and approve Duo. The extension sees the new cookie and hands it
  over, which satisfies the request. It also sends one chat message saying so.
  `herald-canvas` waits up to three minutes for that and retries the call once.
- With no push subscription, or nobody answering within three minutes, Herald
  asks in chat for a pasted cookie, once per lapse.
- Pings from the keepalive job back off: 30 minutes, doubling after each
  unanswered one, at most 12 hours apart. Collectors never ask or wait: they
  run inside the ledger's write transaction, so they only record the lapse.

## Deploy: what it needs

| key | kind | needed | what |
|---|---|---|---|
| (the extension, paired) | | recommended | `browser/canvas-bridge/`, paired with `/pair`; see its README |
| (a push subscription) | | recommended | open `<bridge>/push/` once per browser for login pings |
| `canvas.base_url` | setting | no | default `https://umd.instructure.com`; the bridge's cookie allowlist and login URL follow it |
| `canvas.auth_dir` | setting | no | where the session is kept, default `$HERALD_HOME/canvas` |
| `canvas.metadata_only_courses` | setting | no | course codes locked to names, dates, grades and submission state |
| `canvas.metadata_only_course_ids` | setting | no | the same, by numeric course id |
| `canvas.upload_roots` | setting | no | directories a submission may read files from; default `$HERALD_HOME/ledger/raw` |
| `canvas.upload_hosts` | setting | no | storage hosts that may receive uploads; default `uploads.instructure.com` |
| `canvas.ics_url` | secret | no | the Canvas calendar feed (Calendar > Calendar Feed), read by core's `calendar_feeds` collector |

Packages: `requests`. Herald's browser bridge (core) needs `pywebpush` for the
pings. No browser runs on the server.

## What runs

- `canvas_api` collector, every 3 hours: courses, assignments with your
  submission state, announcements (not for metadata-only courses) and inbox
  headers, as `canvas` facts.
- `canvas_news` collector, every 30 minutes: for metadata-only courses only,
  hashes the News/front page in Python and tells you when it changes. Only
  the hash is kept.
- `snapshot.py`: a Canvas section in the cycle brief.
- `keepalive` job, every 10 minutes: see above.
- `herald-canvas` command: `connect [--cookies-json]`, `keepalive`,
  `status [--live]`, `courses`, `get <path>`, `download`, `request`, `submit`.
- Red actions `canvas.request` and `canvas.submit`, through Herald's approval
  door. Quizzes and external tools are blocked outright; a submission
  re-checks the approved file's bytes before upload, and uploads go to
  storage hosts without any Canvas cookie.

## Changes from upstream

- **Auth is the browser session, without a browser on the server.** Upstream
  kept the same cookie transport (`session.py`, kept and tightened: no
  Authorization header, CSRF fetch and 422 refresh, any redirect from
  users/self is expiry) but renewed it with a Chromium on the server, shown
  over a private noVNC page on the tailnet. Here the renewal is the user's own
  browser: the canvas-bridge extension, Web Push login pings, and a chat
  cookie paste. `browser.py`, `login.py`, `session_login.py`, the QR
  mobile-OAuth path, the `systemd/` units and the `canvas.login_*` settings
  are gone; the ten-minute keepalive is a manifest job.
- Notifications go through `notify.push`, which reports whether the message
  landed (upstream's `notify.tell` returned a truthy string even on failure,
  so a failed "reconnect" message was recorded as delivered).
- No Telegram wording; approvals are "one approval message".
- Tests mock every Canvas response and run with no network.

## Security

Cookies never appear in output, logs, facts or error messages (errors carry
only the HTTP status), and nothing the chat bridge or the browser bridge
passes on repeats a value. The session can do anything you can do in Canvas,
which is why every write still goes through an approval, and why the cookies
stay in a mode-700 directory on the volume. Signing out of Canvas in your
browser ends the session Herald holds too.

Course text, attachments, rubrics, submitted answers and inbox message bodies
are never stored for a metadata-only course, and inbox bodies are never stored
for any course.
