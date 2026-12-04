// node --test browser/canvas-bridge/test
"use strict";
const test = require("node:test");
const assert = require("node:assert/strict");
const B = require("../lib.js");

const ORIGIN = "https://umd.instructure.com";

test("origins are bare https origins", () => {
  assert.equal(B.normalizeOrigin("https://UMD.instructure.com/"), ORIGIN);
  for (const bad of ["http://umd.instructure.com", "https://umd.instructure.com/login",
                     "https://u:p@umd.instructure.com", "https://umd.instructure.com:8443", "nonsense"]) {
    assert.equal(B.normalizeOrigin(bad), null, bad);
  }
  assert.equal(B.normalizeBridge("https://bridge.example.org/"), "https://bridge.example.org");
  assert.equal(B.normalizeBridge("http://bridge.example.org"), null);
  assert.equal(B.normalizeBridge("http://localhost:8791"), "http://localhost:8791");
});

test("only the Canvas host's own cookies, as top-level site", () => {
  const cookies = [
    { name: "canvas_session", value: "S", domain: "umd.instructure.com" },
    { name: "_csrf_token", value: "T", domain: ".umd.instructure.com" },
    { name: "other", value: "x", domain: "instructure.com" },
    { name: "evil", value: "x", domain: "evil.example" },
    { name: "embedded", value: "x", domain: "umd.instructure.com",
      partitionKey: { topLevelSite: "https://example.com" } },
    { name: "fpi", value: "x", domain: "umd.instructure.com", firstPartyDomain: "example.com" },
    { name: "fpi_ok", value: "y", domain: "umd.instructure.com", firstPartyDomain: "instructure.com" },
  ];
  const names = B.selectCookies(cookies, ORIGIN).map((c) => c.name).sort();
  assert.deepEqual(names, ["_csrf_token", "canvas_session", "fpi_ok"]);
});

test("an unpartitioned cookie wins over a partitioned copy", () => {
  const picked = B.selectCookies([
    { name: "canvas_session", value: "partitioned", domain: "umd.instructure.com",
      partitionKey: { topLevelSite: "https://instructure.com" } },
    { name: "canvas_session", value: "plain", domain: "umd.instructure.com" },
  ], ORIGIN);
  assert.equal(B.sessionCookie(picked).value, "plain");
});

test("the wire format carries no browser-local detail", () => {
  const wire = B.wireCookie({ name: "canvas_session", value: "S", domain: ".umd.instructure.com",
                              storeId: "firefox-container-1", partitionKey: {}, firstPartyDomain: "",
                              secure: true, httpOnly: true, sameSite: "lax", expirationDate: 123 });
  assert.deepEqual(Object.keys(wire).sort(),
                   ["domain", "expirationDate", "httpOnly", "name", "path", "sameSite", "secure", "value"]);
  assert.equal(wire.domain, "umd.instructure.com");
});

test("Canvas JSON with and without the guard", () => {
  assert.deepEqual(B.parseCanvasJson('while(1);{"id":7}'), { id: 7 });
  assert.deepEqual(B.parseCanvasJson('{"id":7}'), { id: 7 });
  assert.equal(B.parseCanvasJson("<html>"), null);
  assert.ok(B.isUser({ id: 7 }));
  assert.ok(!B.isUser({ id: "7" }));
});

test("pairing codes are normalised", () => {
  assert.equal(B.pairingCode("k4f2 9qxm"), "K4F2-9QXM");
  assert.equal(B.pairingCode("short"), null);
});

test("sha256 of a value", async () => {
  assert.equal(await B.sha256("abc"),
               "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad");
});
