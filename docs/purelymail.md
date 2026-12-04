# Purelymail

Purelymail is the account Herald's core reads and writes: mail, calendars,
tasks and contacts, over open protocols, with one login.

| what | protocol | server (Purelymail's documented defaults) | setting |
|---|---|---|---|
| reading mail, drafts, labels, folders | IMAP, TLS | `imap.purelymail.com:993` | `mail.imap_host`, `mail.imap_port` |
| sending (red, a tap every time) | SMTP, implicit TLS | `smtp.purelymail.com:465` (587 STARTTLS also offered) | `mail.smtp_host`, `mail.smtp_port`, `mail.smtp_security` |
| calendars and VTODO tasks | CalDAV | discovered from `https://purelymail.com` (`/.well-known/caldav`) | `dav.url`, `dav.caldav_url` |
| contacts | CardDAV | discovered from `https://purelymail.com` (`/.well-known/carddav`) | `dav.url`, `dav.carddav_url` |

Sources: <https://purelymail.com/docs/setup/technical> (IMAP, SMTP) and
<https://purelymail.com/docs/webDav> (CalDAV/CardDAV: "use the server
https://purelymail.com", or the per-user URLs at
`purelymail.com/manage/calDavUrl` and `/manage/cardDavUrl`). Purelymail
documents "only the basic CalDAV RFC 4791", so Herald does not rely on sync
tokens (it falls back to ctag and etags) or on server-side scheduling (it
never wants any), and Purelymail has no calendar screen: create calendars with
`herald calendar create NAME --said '...'` or any CalDAV client.

## Setting it up

Create an app password in the Purelymail account portal (Account, Security,
App passwords), then:

```sh
herald setup --step mail
```

It asks for the full address and the app password, proves IMAP, SMTP, CalDAV
and CardDAV accept them, and stores them as the secrets `purelymail.username`
and `purelymail.password`. The capabilities `mail`, `calendar` and `contacts`
are on by default in this fork and report "off" until those secrets exist.
Then `herald collect mail calendars tasks contacts`.

The `mail` collector reads `mail.folders` (default the inbox and Sent; add a
folder name, or `"*"` for all but Trash, Junk and Drafts) with read-only
SELECTs and BODY.PEEK, so nothing is marked read. Its cursor is UIDVALIDITY
plus last UID per folder. See the `mail-calendar` skill for every command.

## The purelymail extension

The bundled `purelymail` extension predates the core integration. It still
provides the administration-API routing view and the `purelymail.keep-copy`
and `purelymail.catchall-local` red actions below. Its own mailbox collector is
superseded by core `collectors/mail.py`: leave its `purelymail.address`
setting unset so mail is read once. `purelymail draft` now saves through the
core door (`pimwrite.mail_draft`).

The mailbox must retain incoming mail. A routing rule that redirects to another
provider can leave no local copy. Inspect routing separately before assuming that
an authenticated but empty inbox proves incoming mail is covered. Do not disable
forwarding or replace routing rules as part of enabling this integration.

## Retaining a local copy while forwarding

`purelymail routing` reads account routing using the separate secret
`purelymail.api_key`. Request this through `herald secret request`; the mailbox
app password and administration API key are different credentials.

The optional `purelymail.keep-copy` red action prepares local delivery for one
mailbox while preserving its existing forwarding destination. Its approval
payload contains `address`, `forward_to` and a complete `expected_rules` snapshot
from `purelymail routing`. Preview it before requesting approval:

```sh
herald act run purelymail.keep-copy --payload-file /tmp/delivery.json --show
herald act run purelymail.keep-copy --payload-file /tmp/delivery.json
```

This action refuses changed routing, an existing exact route or an active Sieve
filter. It uploads and verifies a new filter through TLS ManageSieve, activates
it, then adds an exact self-targeting route for the mailbox. The exact route
ends address rewriting at the local mailbox; the filter redirects to the
existing forwarding destination and explicitly keeps a local copy. The broader
catch-all continues handling other addresses. Existing rules and scripts are
never deleted. The new rule and active filter are read back after the write.
The action changes future delivery; it does not import historical forwarded mail.

ManageSieve writes and route creation refuse calls outside an approved red
performer. If a multi-step change fails, inspect both the active filter and
routing before retrying. The action refuses to overwrite its existing script.

## Delivering a domain catch-all to the mailbox

`purelymail.catchall-local` replaces one existing domain-wide empty-prefix rule
with delivery to the configured local mailbox. It requires an existing exact
self-targeting mailbox rule, and preserves all other routing and Sieve filters.
The approval payload contains `domain`, `address`, `expected_rules` (the full
live routing snapshot), and `expected_active_filters` (active script names and
contents). Changed routing or filters refuse the action before any write.

Use `herald act run purelymail.catchall-local --payload-file <file> --show` to
preview, then the same command without `--show` to request the tap. The API
requires deleting and recreating the broad rule. If creation fails, the action
reads routing back and restores the original only when no replacement exists.
Inspect routing after any failure before retrying. Future catch-all mail enters
the mailbox and follows its existing filters; historical mail is not imported.
