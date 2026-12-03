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

## Deploy: what it needs

| key | kind | needed | what |
|---|---|---|---|
| `canvas.token` | secret | yes | a Canvas personal access token, sent as `Authorization: Bearer` |
| `canvas.base_url` | setting | no | default `https://umd.instructure.com` |
| `canvas.metadata_only_courses` | setting | no | course codes locked to names, dates, grades and submission state |
| `canvas.metadata_only_course_ids` | setting | no | the same, by numeric course id |
| `canvas.upload_roots` | setting | no | directories a submission may read files from; default `$HERALD_HOME/ledger/raw` |
| `canvas.upload_hosts` | setting | no | storage hosts that may receive uploads; default `uploads.instructure.com` |
| `canvas.ics_url` | secret | no | the Canvas calendar feed (Calendar > Calendar Feed), read by core's `calendar_feeds` collector for assignment deadlines when `calendar_feeds` lists `{"source": "canvas", "url_secret": "canvas.ics_url"}` |

Packages: `requests` (already in `requirements.txt`). No browser, display or
Tailscale.

### Making the token

1. Open https://umd.instructure.com, then **Account > Settings**.
2. Under **Approved Integrations**, choose **+ New Access Token**. Purpose:
   "Herald". Leave the expiry empty or pick a date you will remember.
3. Copy the token (Canvas shows it once) and store it with
   `herald secret request canvas.token`, or as `canvas.token` in the
   deployment's secrets. Never paste it in chat.

When Canvas rejects the token (expired or revoked) the collector tells you once
and stops until a new one is stored; it never retries a dead token every run.

## What runs

- `canvas_api` collector, every 3 hours: courses, assignments with your
  submission state, announcements (not for metadata-only courses) and inbox
  headers, as `canvas` facts.
- `canvas_news` collector, every 30 minutes: for metadata-only courses only,
  hashes the News/front page in Python and tells you when it changes. Only
  the hash is kept.
- `snapshot.py`: a Canvas section in the cycle brief.
- `herald-canvas` command: `status [--live]`, `courses`, `get <path>`,
  `download`, `request`, `submit`.
- Red actions `canvas.request` and `canvas.submit`, through Herald's approval
  door. Quizzes and external tools are blocked outright; a submission
  re-checks the approved file's bytes before upload, and uploads go to
  storage hosts without the token.

No scheduled jobs: the collectors run on Herald's shared collector timer.

## Changes from upstream

- **Auth is a personal access token only.** Upstream logged in through a
  Chromium on the server shown over a private noVNC page on the tailnet,
  renewed the cookies every ten minutes from a systemd timer, and had a
  mobile-OAuth QR path beside it. None of that works in a container (no
  display, no Tailscale serve, no Duo on a timer), so `session.py`,
  `browser.py`, `login.py`, `session_login.py`, their tests and the
  `systemd/` units were removed, with the `canvas.auth_dir`,
  `canvas.login_url`, `canvas.login_users` and `canvas.login_port` settings.
  `herald-canvas login` and `keepalive` are gone; `status --live` checks the
  token instead.
- Notifications go through `notify.push`, which reports whether the message
  landed (upstream's `notify.tell` returned a truthy string even on failure,
  so a failed "reconnect" message was recorded as delivered).
- No Telegram wording; approvals are "one approval message".
- Tests mock every Canvas response and run with no network.

## Security

The token never appears in output, logs, facts or error messages (errors
carry only the HTTP status). Course text, attachments, rubrics, submitted
answers and inbox message bodies are never stored for a metadata-only course,
and inbox bodies are never stored for any course. How long the token lives is
set when you create it; delete it in Canvas to revoke Herald's access at once.
