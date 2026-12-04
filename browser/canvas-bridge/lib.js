/* Pure logic, shared by background.js and options.js and tested under Node
 * (test/lib.test.js). No browser APIs in here. */
(function (root) {
  "use strict";

  const DEFAULT_ORIGIN = "https://umd.instructure.com";
  const SESSION_COOKIE = "canvas_session";

  /** A bare https origin, or null. */
  function normalizeOrigin(value) {
    let url;
    try { url = new URL(String(value || "").trim()); } catch (e) { return null; }
    if (url.protocol !== "https:" || url.username || url.password || url.port) return null;
    if (url.pathname !== "/" || url.search || url.hash) return null;
    return "https://" + url.hostname.toLowerCase();
  }

  /** A bridge base URL: https (or http on localhost for testing), no trailing slash. */
  function normalizeBridge(value) {
    let url;
    try { url = new URL(String(value || "").trim()); } catch (e) { return null; }
    const local = ["localhost", "127.0.0.1"].includes(url.hostname);
    if (!(url.protocol === "https:" || (local && url.protocol === "http:"))) return null;
    if (url.username || url.password || url.search || url.hash) return null;
    return url.origin + url.pathname.replace(/\/+$/, "");
  }

  function hostOf(origin) { return new URL(origin).hostname; }

  /** The registrable "site" (scheme + last two labels). Good for
   * instructure.com and most .edu hosts; a two-label public suffix such as
   * co.uk would need a real suffix list. */
  function siteOf(origin) {
    const labels = hostOf(origin).split(".");
    return "https://" + labels.slice(-2).join(".");
  }

  /** Whether a cookie from cookies.getAll belongs to the Canvas host as the
   * top-level site (not a copy partitioned under some other site). */
  function cookieMatches(cookie, origin) {
    if (!cookie || typeof cookie.name !== "string") return false;
    const domain = String(cookie.domain || "").replace(/^\./, "").toLowerCase();
    if (domain !== hostOf(origin)) return false;
    const pk = cookie.partitionKey;
    if (pk && pk.topLevelSite && pk.topLevelSite !== siteOf(origin)) return false;
    const fpd = cookie.firstPartyDomain;
    if (fpd && fpd !== siteOf(origin).replace("https://", "")) return false;
    return true;
  }

  /** The cookies to hand over: the Canvas host's own, one per name. */
  function selectCookies(cookies, origin) {
    const byName = new Map();
    for (const c of cookies || []) {
      if (!cookieMatches(c, origin)) continue;
      const prior = byName.get(c.name);
      // Prefer an unpartitioned cookie over a partitioned copy.
      if (!prior || (prior.partitionKey && !c.partitionKey)) byName.set(c.name, c);
    }
    return [...byName.values()];
  }

  /** What goes over the wire: no store ids, partition keys or other
   * browser-local detail. */
  function wireCookie(c) {
    const out = { name: c.name, value: c.value, domain: String(c.domain || "").replace(/^\./, ""),
                  path: c.path || "/", secure: !!c.secure, httpOnly: !!c.httpOnly,
                  sameSite: c.sameSite || "lax" };
    if (typeof c.expirationDate === "number") out.expirationDate = c.expirationDate;
    return out;
  }

  function sessionCookie(cookies) {
    return (cookies || []).find((c) => c.name === SESSION_COOKIE) || null;
  }

  /** The body of /api/v1/users/self, with Canvas's JSON guard removed if present. */
  function parseCanvasJson(text) {
    const body = String(text || "");
    const clean = body.startsWith("while(1);") ? body.slice(9) : body;
    try { return JSON.parse(clean); } catch (e) { return null; }
  }

  function isUser(value) {
    return !!value && typeof value === "object" && Number.isInteger(value.id);
  }

  function pairingCode(value) {
    const raw = String(value || "").toUpperCase().replace(/[^A-Z0-9]/g, "");
    return raw.length === 8 ? raw.slice(0, 4) + "-" + raw.slice(4) : null;
  }

  async function sha256(text) {
    const data = new TextEncoder().encode(String(text));
    const digest = await root.crypto.subtle.digest("SHA-256", data);
    return [...new Uint8Array(digest)].map((b) => b.toString(16).padStart(2, "0")).join("");
  }

  const api = { DEFAULT_ORIGIN, SESSION_COOKIE, normalizeOrigin, normalizeBridge, hostOf, siteOf,
                cookieMatches, selectCookies, wireCookie, sessionCookie, parseCanvasJson, isUser,
                pairingCode, sha256 };
  root.CanvasBridge = api;
  if (typeof module !== "undefined" && module.exports) module.exports = api;
})(typeof globalThis !== "undefined" ? globalThis : this);
