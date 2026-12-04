# Herald Canvas Bridge

A Firefox WebExtension (works in Firefox, Zen and LibreWolf) that hands your
Canvas (UMD's ELMS) browser session to your own Herald, so Herald can read
Canvas without an API token.

It is passive. Whenever the `canvas_session` cookie for your Canvas address
changes (and at browser start, every 30 minutes, and on **Send now**), it asks
Canvas whether the session is signed in and, if so, posts that host's cookies
to your Herald's browser bridge (`POST <bridge>/v1/cookies/canvas`). Herald
checks every cookie with Canvas before keeping it.

When Herald needs Canvas and holds no working session, it does not use the
extension to ask: it sends a Web Push notification to the browsers you
subscribed at `<bridge>/push/` ("Herald needs Canvas, tap to log in"). Tapping
it opens your Canvas login page; once you are signed in (UMD's SSO often does
it without asking; otherwise sign in and approve Duo), this extension sees the
new cookie and hands it over. Firefox does not let extensions register a
service worker, which Web Push requires, so that part is a page Herald serves.

## What it can and cannot do

- Reads cookies only for the Canvas address you set (default
  `https://umd.instructure.com`; another school's address asks for permission).
- Sends them only to the bridge URL you paired with, and nothing until paired.
- Never opens a tab or a URL.
- Keeps only a device token (in `storage.local`) and the SHA-256 of the last
  session value it sent, not the value.

## Install

Release builds of Firefox and Zen install only signed add-ons.

- **Signed:** download `herald_canvas_bridge-<version>.xpi` from the
  repository's `canvas-bridge-v<version>` release and open it in the browser.
  CI signs it (unlisted, so it is not on the public add-on site) when the
  repository has AMO API credentials; see `.github/workflows/canvas-bridge.yml`.
- **Unsigned:** the `canvas-bridge-unsigned` artifact of the workflow run. In
  LibreWolf (or Firefox Developer Edition / Nightly) set
  `xpinstall.signatures.required` to `false` in `about:config`, then install
  it from `about:addons` > gear > *Install Add-on From File*. For a quick try
  in any Firefox, `about:debugging` > *Load Temporary Add-on* (gone at
  restart). For Zen, use the signed build.

## Set up

1. Send `/pair` to Herald in chat. It replies with a code (works once, ten
   minutes) and the bridge URL.
2. Open the extension's options (`about:addons` > Herald Canvas Bridge >
   Options), enter the bridge URL and the code, and press **Pair**.
3. If you sign in to Canvas inside a Firefox container, choose it under
   **Container**.
4. Press **Send now** while signed in to Canvas; the status line says what
   Herald answered.
5. For login pings, open `<bridge URL>/push/` in the same browser, enter a new
   `/pair` code, and allow notifications. **LibreWolf turns Web Push off by
   default:** first set `dom.push.enabled` and `dom.push.connection.enabled` to
   `true` in `about:config`.

## LibreWolf and privacy settings

- **First-party isolation** (`privacy.firstparty.isolate`) and **dynamic
  first-party isolation** (partitioned cookies) are handled: the extension
  asks for cookies across first parties and partitions and keeps only the ones
  set with Canvas itself as the top-level site. With first-party isolation on,
  the extension's own "is this session signed in" check cannot see your
  session; turn that option off in the extension and let Herald check.
- **Clearing cookies on shutdown** (LibreWolf's default) is fine: Herald keeps
  its own copy alive with a request every ten minutes once it has one.

## Development

    node --test browser/canvas-bridge/test/lib.test.js
    npx web-ext lint --source-dir browser/canvas-bridge --ignore-files "test/**"
    npx web-ext run  --source-dir browser/canvas-bridge     # a scratch Firefox

`lib.js` holds the pure logic (origins, which cookies count, the wire format)
and is what the unit tests cover. `manifest.json` is Manifest V2 with a
non-persistent background page: in Firefox that grants the Canvas host
permission at install (MV3 makes host permissions opt-in afterwards) and
`cookies.onChanged` still wakes it. `strict_min_version` is 140.0, the oldest
supported Firefox ESR; Zen and LibreWolf track current Firefox releases.
