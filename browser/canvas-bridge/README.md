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

The extension is signed by Mozilla as an **unlisted** add-on: Mozilla signs
it, but it is not listed or published on addons.mozilla.org. It is
distributed from this repository's GitHub releases and updates itself from
there. Being signed, it installs in Firefox, Zen and LibreWolf with no
`about:config` change.

Download `canvas-bridge.xpi` from the latest release,
<https://github.com/onlycs/vibe-herald/releases/latest/download/canvas-bridge.xpi>,
and open it in the browser: drag the file into a window, or `about:addons` >
gear > *Install Add-on From File*. Confirm the permissions prompt.

**Updates are automatic.** The manifest's `update_url` is
`https://github.com/onlycs/vibe-herald/releases/latest/download/updates.json`;
the browser checks it about once a day (or `about:addons` > gear > *Check for
Updates*) and installs a newer signed version from that release. The update's
SHA-256 is in `updates.json` and checked before installing.

**An update that asks for more permissions waits for you.** If a new version
adds a permission or host permission, the browser does not install it
silently: it asks Angad to approve the new permissions first (a badge on the
menu / `about:addons`). This is deliberate, a human check on anything that
widens what the extension can read; check the commit before approving.

For a quick try without installing, `about:debugging` > *Load Temporary
Add-on* in any Firefox (gone at restart).

### Fallback: the unsigned build

Only for when there is no signed build: signing failed, or Mozilla has not
approved the version yet (a new add-on's first versions can wait for a human
reviewer). CI then publishes a pre-release named "Canvas Bridge <version>
(UNSIGNED: signing failed)" or "(UNSIGNED: awaiting Mozilla's approval)", tag
`canvas-bridge-v<version>-unsigned`, with `canvas-bridge-<version>-unsigned.xpi`
(every run's unsigned build is also a workflow artifact). It never becomes the
latest release, so installed copies are not updated to it, and it is deleted
once a signed release of that version or a later one exists.

To install it, the browser must accept unsigned add-ons: in `about:config` set
`xpinstall.signatures.required` to `false`.

- **Zen:** `about:config` (Zen is built with `MOZ_REQUIRE_SIGNING` off, so the
  pref is honoured).
- **LibreWolf:** `about:config`, or
  `defaultPref("xpinstall.signatures.required", false);` in
  `librewolf.overrides.cfg`.
- Release Firefox ignores the pref (Developer Edition and Nightly honour it).

While an unsigned copy is installed the pref must **stay `false`**: set back
to `true`, the browser disables the unsigned add-on at its next signature
check. An unsigned copy has the same id and `update_url`, so it moves to the
next signed release by itself; after that the pref can go back to `true`.

### How releases are made

`.github/workflows/canvas-bridge.yml` runs when anything under
`browser/canvas-bridge/` changes on main:

1. `tools/ext_release.py` stamps the version
   `1.<commits on main>.<workflow run number>` (plus `.<attempt>` on a
   re-run). AMO signs a version only once and only above earlier ones, so
   every submission, re-runs included, gets a new, higher one.
2. web-ext lint (`--self-hosted`), the unit tests, web-ext build.
3. `web-ext sign --channel=unlisted` with the AMO API key (repository
   secrets `AMO_JWT_ISSUER`, `AMO_JWT_SECRET`), waiting up to 15 minutes for
   the signature. Never `--channel=listed`.
4. Signed in time: release `canvas-bridge-v<version>`, marked latest, with
   `canvas-bridge-<version>.xpi`, `canvas-bridge.xpi` (same file, stable
   name) and `updates.json` (Firefox's update manifest, `update_link` = that
   release's versioned .xpi, plus its SHA-256).
   - Still awaiting approval: the unsigned pre-release above, and the run
     passes. `.github/workflows/canvas-bridge-collect.yml` (on every push to
     main, on a schedule where GitHub runs it, and by hand) asks AMO about each pending version (`GET
     /api/v5/addons/addon/<id>/versions/v<version>/`); once it is approved
     it downloads the signed file, checks it (Mozilla signature, version, id,
     update_url) and publishes the signed release as in 4. A rejection
     renames the pre-release "(UNSIGNED: rejected by Mozilla)".
   - Signing failed: the unsigned pre-release, and the run fails, with AMO's
     answer as an error annotation.

The collect workflow also keeps "latest" on the highest signed release. It
runs on every push to main because GitHub does not run scheduled workflows in
a fork (this repository is one) by default; to collect without pushing, use
Actions > canvas-bridge-collect > Run workflow.

The `version` in `manifest.json` in the repository is a placeholder. Rules
that keep updates working:

- The gecko id `canvas-bridge@vibe-herald.onlycs` never changes: updates
  match on it (and AMO's signing record is keyed on it).
- These are the only releases in the repository: `releases/latest` must be
  the newest signed extension release.
- Firefox follows GitHub's redirects for both the update check and the
  download (`AddonUpdateChecker` uses a redirect-following request; its
  certificate check, where `extensions.update.requireBuiltInCerts` is on,
  only needs a built-in root CA, which github.com and its asset host have),
  so Herald does not need to mirror anything.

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
    python3 tools/ext_release.py stage browser/canvas-bridge build/src 1.0.0
    npx web-ext lint  --source-dir build/src --self-hosted --warnings-as-errors
    npx web-ext build --source-dir build/src --artifacts-dir dist
    npx web-ext run   --source-dir browser/canvas-bridge     # a scratch Firefox

(`--self-hosted`: without it the linter rejects `update_url`, which only
add-ons hosted on addons.mozilla.org must not have.)

`lib.js` holds the pure logic (origins, which cookies count, the wire format)
and is what the unit tests cover. `manifest.json` is Manifest V2 with a
non-persistent background page: in Firefox that grants the Canvas host
permission at install (MV3 makes host permissions opt-in afterwards) and
`cookies.onChanged` still wakes it. `strict_min_version` is 140.0, the oldest
supported Firefox ESR; Zen and LibreWolf track current Firefox releases.
