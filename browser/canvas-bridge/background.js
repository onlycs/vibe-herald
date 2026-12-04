/* Herald Canvas Bridge: watch the Canvas session cookie and hand it to Herald.
 *
 * Passive only. It never opens a tab or a URL; Herald's login pings are Web
 * Push notifications handled by the page Herald serves at <bridge>/push/.
 * It reads cookies only for the configured Canvas origin's host, and sends
 * nothing until it is paired.
 *
 * When: whenever canvas_session changes (cookies.onChanged), at browser
 * startup, every 30 minutes as a light re-check, and on "Send now". A value
 * already handed over is not sent again (only its SHA-256 is remembered).
 */
"use strict";

const B = globalThis.CanvasBridge;
const RECHECK = "recheck";
const DEFAULTS = { bridgeUrl: "", token: "", device: "", origin: B.DEFAULT_ORIGIN,
                   storeId: "firefox-default", verify: true, lastHash: "", lastSent: 0,
                   status: "Not paired yet." };

async function settings() {
  return browser.storage.local.get(DEFAULTS);
}

async function setStatus(status, extra = {}) {
  await browser.storage.local.set({ status: `${new Date().toLocaleString()}: ${status}`, ...extra });
}

async function canvasCookies(cfg) {
  const query = { domain: B.hostOf(cfg.origin), storeId: cfg.storeId,
                  // First-party isolation (LibreWolf: privacy.firstparty.isolate)
                  // needs firstPartyDomain; null means every first party.
                  firstPartyDomain: null,
                  // Partitioned (dFPI) and unpartitioned cookies alike.
                  partitionKey: {} };
  let all;
  try {
    all = await browser.cookies.getAll(query);
  } catch (e) {
    // An older build without partitionKey support, or no FPI: ask plainly.
    all = await browser.cookies.getAll({ domain: B.hostOf(cfg.origin), storeId: cfg.storeId });
  }
  return B.selectCookies(all, cfg.origin);
}

/** Canvas's own word on whether the session is signed in. Only meaningful in
 * the default container without first-party isolation, where a background
 * fetch carries the same cookies; elsewhere Herald's own check decides. */
async function signedIn(cfg) {
  if (!cfg.verify || cfg.storeId !== "firefox-default") return true;
  try {
    const r = await fetch(cfg.origin + "/api/v1/users/self", {
      credentials: "include", redirect: "manual", headers: { Accept: "application/json" } });
    if (r.status === 401 || r.type === "opaqueredirect") return false;
    if (r.status !== 200) return true;   // unknown: let Herald decide
    return B.isUser(B.parseCanvasJson(await r.text()));
  } catch (e) {
    return true;
  }
}

let running = null;

async function sync(reason, force = false) {
  if (running) return running;
  running = (async () => {
    const cfg = await settings();
    if (!cfg.token || !cfg.bridgeUrl) return "Not paired yet.";
    const cookies = await canvasCookies(cfg);
    const session = B.sessionCookie(cookies);
    if (!session) { await setStatus("No Canvas session in this browser."); return "no session"; }
    const hash = await B.sha256(session.value);
    if (!force && hash === cfg.lastHash) return "unchanged";
    if (!(await signedIn(cfg))) { await setStatus("Canvas says you are signed out."); return "signed out"; }
    let r;
    try {
      r = await fetch(cfg.bridgeUrl + "/v1/cookies/canvas", {
        method: "POST",
        headers: { "Content-Type": "application/json", Authorization: "Bearer " + cfg.token },
        body: JSON.stringify({ cookies: cookies.map(B.wireCookie) }) });
    } catch (e) {
      await setStatus("Herald's bridge is unreachable.");
      return "unreachable";
    }
    let reply = {};
    try { reply = await r.json(); } catch (e) { reply = {}; }
    if (r.status === 200) {
      await setStatus(`Sent (${reason}). ${reply.message || ""}`.trim(),
                      { lastHash: hash, lastSent: Date.now() });
      return "sent";
    }
    if (r.status === 401) {
      await setStatus("Herald no longer knows this browser: pair it again.", { token: "" });
      return "unpaired";
    }
    await setStatus(`Herald did not take it (${r.status}): ${reply.error || "unknown"}`);
    return "refused";
  })();
  try { return await running; } finally { running = null; }
}

let pending = null;
browser.cookies.onChanged.addListener(async ({ cookie, removed }) => {
  if (removed || !cookie || cookie.name !== B.SESSION_COOKIE) return;
  const cfg = await settings();
  if (cookie.storeId && cookie.storeId !== cfg.storeId) return;
  if (!B.cookieMatches(cookie, cfg.origin)) return;
  // A login sets several cookies in a burst; send once it settles.
  clearTimeout(pending);
  pending = setTimeout(() => sync("changed"), 3000);
});

browser.runtime.onStartup.addListener(() => sync("startup"));
browser.runtime.onInstalled.addListener(() => {
  browser.alarms.create(RECHECK, { periodInMinutes: 30 });
});
browser.alarms.onAlarm.addListener((alarm) => { if (alarm.name === RECHECK) sync("periodic"); });

browser.runtime.onMessage.addListener(async (msg) => {
  if (!msg || typeof msg !== "object") return undefined;
  if (msg.type === "sendNow") return sync("manual", true);
  if (msg.type === "pair") {
    const bridge = B.normalizeBridge(msg.bridgeUrl);
    const code = B.pairingCode(msg.code);
    if (!bridge || !code) return "Enter the bridge URL and the eight-character code from /pair.";
    let r;
    try {
      r = await fetch(bridge + "/v1/pair", { method: "POST", headers: { "Content-Type": "application/json" },
                                             body: JSON.stringify({ code, name: "Canvas Bridge extension" }) });
    } catch (e) {
      return "Herald's bridge is unreachable at that URL.";
    }
    if (r.status !== 200) return "That code was not accepted (wrong, used or older than ten minutes).";
    const { token, device } = await r.json();
    await browser.storage.local.set({ bridgeUrl: bridge, token, device, lastHash: "" });
    await setStatus(`Paired as ${device}.`);
    browser.alarms.create(RECHECK, { periodInMinutes: 30 });
    sync("paired", true);
    return "Paired.";
  }
  return undefined;
});
