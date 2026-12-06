# umd

> Vendored from https://github.com/benmross/herald-umd at commit
> 4e377613d6829cf5c52345e9be9c803b294dccac, no license file upstream (the same
> author's Herald is MIT), by Ben Ross. Adapted for this container (no
> Google, no Telegram, no systemd): see "Changes from upstream" below.

UMD campus events, on a calendar Herald
keeps for you.

Once a day it collects the central campus calendar, student organizations,
college calendars, libraries, STAMP and Careers, and merges listings of the
same event. It also reads the campus mail you file into the folders you name
(listservs, department newsletters, club mail): each message once, in a
session that must list the events in it or say why there are none, and those
events join the scraped ones. A model then reads each new or changed
event once and decides whether it belongs on your calendar, by criteria you
write in plain sentences, and whether it is a duplicate of something already
there. Events it keeps go on the calendar; ones that are cancelled at the
source are greyed and retitled, never silently deleted. A run with nothing new
costs nothing.

## Event sources

| Source | How it is collected |
|---|---|
| TerpLink, CS department | Published iCalendar feeds |
| Central UMD calendar | Public GraphQL event API |
| Public Policy | Monthly listings across the configured horizon and event details |
| Engineering | Published upcoming-event listing and event details |
| Behavioral and Social Sciences | Event listing and details |
| Smith Business | All pages of the event listing and details |
| Education | All pages, with machine-readable event dates |
| College of Information | Event listing and details; enumerated recurring sessions expanded |
| Arts and Humanities | Public paginated calendar API, with separate occurrences |
| Agriculture and Natural Resources | Public paginated calendar API |
| Research Grand Challenges | Date-led public event notices |
| RecWell intramurals | Public schedules with explicit season/year labels |
| CMNS, Honors College | Published iCalendar feeds |
| University Libraries, Libraries Makerspace | Separate published iCalendar feeds |
| Architecture, Public Health, Journalism, STAMP, Careers | University design-system event components |

The source decides what it publishes: a calendar with no future events produces
no candidates. Journalism currently has an empty event component. Engineering's
upcoming listing publishes the next 30 days; the collector imposes no additional
two-week horizon. Public Policy's month navigation is read through its public
Drupal AJAX view, including empty months. No feeds establish membership or
attendance, and registration is never performed by collection.

School-page failures retain successfully read listings and previous source
results, and mark collection incomplete. Missing clocks are date-only and
flagged for review; missing end clocks are marked estimates. New feed defaults
are merged under existing source overrides so an older installation still gets
new sources without losing its configured feeds.

The Art Gallery calendar is covered by ARHU. RecWell coverage is the public
intramural calendar, not its separate PDF group-fitness timetables or any
registration portal. Those sources should not be claimed as collected.

## Deploy: what it needs

It is bundled with this Herald and on by default.

| key | kind | needed | what |
|---|---|---|---|
| `umd.contact_email` | setting | yes | your UMD address, in the scrapers' User-Agent so a campus webmaster can reach you rather than block you |
| `umd.review_criteria` | setting | yes, unless `identity/preferences.md` has a `## Campus events calendar review` section | what you want kept and dropped, in plain sentences |
| `calendars.write.campus_event` | setting | no | the calendar's display name, default `UMD Campus Events`; create the calendar first (CalDAV, in Purelymail) |
| `umd.event_mail_folders` | setting | no | IMAP folders whose mail is read for events (upstream's `umd.event_mail_labels` is still read if this is unset). Needs `capabilities.mail_events` on; while it is, scout leaves event mail alone |
| `calendars.campus_events.window_days` | setting | no | how far ahead, default 365 |
| `calendars.campus_events.review_model` | setting | no | the model that judges events; default is the install's own |
| `calendars.campus_events.colors` | setting | no | colour ids for `social`, `academic`, `cancelled` |
| `umd.sources` | setting | no | source overrides; `ics_sources` and `school_sites` merge over bundled entries; a school entry can set `enabled: false` |
| `umd.extra_sources` | setting | no | paths to extra source modules, each with `collect(cfg, start, end, known_keys)` |

No secrets of its own. Writing the calendar needs Herald's calendar write door
(Purelymail CalDAV; see `lib/umd_pim.py`), and reading campus mail needs a
mail-role source (the IMAP collector). Packages: `beautifulsoup4`, `lxml`,
`icalendar`, `python-dateutil`, `requests` (all in `requirements.txt`).

## What runs

| what | when | how |
|---|---|---|
| `umd_events` collector | daily | Herald's shared collector timer (`CADENCE_MINUTES = 1440`) |
| `campus_calendar` collector | every 6 hours, and after each review | shared collector timer (`CADENCE_MINUTES = 360`) |
| `campus_review` cycle | 01:45, 07:45, 13:45, 19:45 (configured timezone) | manifest `jobs` entry, run by the container supervisor (launchd or a generated systemd timer elsewhere) |

`herald cycle campus_review --dry-run` shows what would be judged;
`python collectors/campus_calendar.py --dry-run` (or `--audit`) shows the
calendar plan and writes nothing.

**Changing the criteria re-judges everything upcoming.** Each verdict records
a hash of the criteria text it was judged by (`umd.review_criteria`, or the
preferences section when there is one), and the next review judges again
every upcoming event whose verdict was made by other criteria. Until then the
calendar keeps the verdicts it has. The calendar pass the review runs may then
remove the usual 60 events plus as many as the review newly dropped from the
calendar, and still refuses anything beyond that. To clear a backlog by hand:
`herald collect campus_calendar --max-purges N` (the flag needs a named
collector).

## Changes from upstream

- **No Google.** Every mail read and every calendar write is in one file,
  `lib/umd_pim.py`, so retargeting is a one-file change:
  - mail is read from Herald's `facts` table (`message` facts of every
    mail-role source, matched by IMAP folder in `data.folder` or by label),
    never from IMAP directly and never from Gmail;
  - calendar writes go through Herald's single write door,
    `lib/herald/pimwrite.py` (CalDAV), and core `calsync`, never direct HTTP.
    The calendar must exist (`herald calendar create 'UMD Campus Events'`);
    a campus mail folder must also be listed in `mail.folders` for core's
    IMAP collector to read it.
  - `REQUIRES` names core's `calendar` capability instead of `google`; `umd.event_mail_labels` became
    `umd.event_mail_folders` (the old key is read as a fallback).
- **No systemd.** The review timer became a manifest `jobs` entry, run by
  whatever scheduler the platform has.
- **No pinned engine.** The review used `engine="claude"`; it now uses the
  install's default engine.
- The calendar window default is 365 days everywhere (the collector's code
  default was 14 while the manifest said 365).
- After a review, the calendar pass is run as `$HERALD_ROOT/bin/herald`
  rather than whatever `herald` is on `PATH`.
- Tests use a fake calendar door (`tests/fakedoor.py`) and IMAP-shaped mail
  facts; they need no network and import nothing of Google's.

The CMNS college calendar is a public `.ics` that the college publishes on
calendar.google.com; reading it is an anonymous HTTP GET like the other feeds,
not a Google account.

## Being a good guest

Every request goes through one polite fetcher: two seconds between requests
to a host, conditional GETs, backoff, and a circuit breaker that stops trying
a source after three failures in a row. Its state lives in
`ledger/raw/umd/state/`.

The Clarice's site asks scrapers not to crawl it, and this repository does
not include a scraper for it. Use `umd.extra_sources` only for sources you
have permission to read.
