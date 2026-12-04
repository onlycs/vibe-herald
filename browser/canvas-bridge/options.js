"use strict";

const B = globalThis.CanvasBridge;
const $ = (id) => document.getElementById(id);

async function load() {
  const cfg = await browser.storage.local.get({
    bridgeUrl: "", origin: B.DEFAULT_ORIGIN, storeId: "firefox-default", verify: true,
    status: "Not paired yet.", token: "" });
  $("bridgeUrl").value = cfg.bridgeUrl;
  $("origin").value = cfg.origin;
  $("verify").checked = cfg.verify;
  const stores = [{ cookieStoreId: "firefox-default", name: "Default (no container)" }];
  try { stores.push(...(await browser.contextualIdentities.query({}))); } catch (e) { /* containers off */ }
  $("storeId").replaceChildren(...stores.map((s) => {
    const o = document.createElement("option");
    o.value = s.cookieStoreId;
    o.textContent = s.name;
    o.selected = s.cookieStoreId === cfg.storeId;
    return o;
  }));
  $("status").textContent = (cfg.token ? "Paired. " : "") + cfg.status;
}

async function save() {
  const origin = B.normalizeOrigin($("origin").value);
  if (!origin) { $("status").textContent = "The Canvas address must be a plain https:// origin."; return false; }
  if (!B.hostOf(origin).endsWith(".instructure.com")) {
    const granted = await browser.permissions.request({ origins: [origin + "/*"] });
    if (!granted) { $("status").textContent = "Without permission for that site the bridge cannot read its cookies."; return false; }
  }
  const bridgeUrl = $("bridgeUrl").value.trim() ? B.normalizeBridge($("bridgeUrl").value) : "";
  if (bridgeUrl === null) { $("status").textContent = "The bridge URL must be https://."; return false; }
  await browser.storage.local.set({ origin, bridgeUrl, storeId: $("storeId").value,
                                    verify: $("verify").checked, lastHash: "" });
  $("status").textContent = "Saved.";
  return true;
}

$("save").addEventListener("click", save);
$("pair").addEventListener("click", async () => {
  if (!(await save())) return;
  $("status").textContent = await browser.runtime.sendMessage(
    { type: "pair", bridgeUrl: $("bridgeUrl").value, code: $("code").value });
  $("code").value = "";
});
$("send").addEventListener("click", async () => {
  const result = await browser.runtime.sendMessage({ type: "sendNow" });
  await load();
  if (result) $("status").textContent += ` (${result})`;
});
browser.storage.onChanged.addListener(load);
load();
