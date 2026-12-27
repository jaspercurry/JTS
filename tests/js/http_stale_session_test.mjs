// SPDX-FileCopyrightText: 2026 Jasper Curry
//
// SPDX-License-Identifier: Apache-2.0

// Issue #1926: a stale wizard page's mutating POST 403'd with a bare
// synthesized "HTTP 403" / "Request rejected (HTTP 403)..." string — the
// shared fetch helper (deploy/assets/shared/js/http.js) discarded the
// server's own honest expiry copy (jasper.web._common.reject_csrf's HTML
// "Session expired" page) entirely, since it only ever tried r.json().
//
// This pins postJSON's fix: a mutating-POST 403 with a non-JSON body (the
// only shape reject_csrf / guard_mutating_host produce) shows the honest
// "went stale, reloading" copy and reloads, instead of surfacing a synthetic
// status-code string. It also pins that this is scoped correctly — a JSON
// 403/500 error payload still surfaces the route's own message untouched
// (regression guard: JSON error payloads must keep surfacing their own
// copy) and is never classified as a stale session.
//
// Run via tests/web/test_web_http_helper.py against the canonical module
// (deploy/assets/shared/js/http.js). http.js has no internal imports, so a
// direct dynamic import works here (mirrors tests/js/dom_test.mjs).
import assert from "node:assert/strict";

let reloadCalled = false;
let bannerNode = null;
const bodyChildren = [];
globalThis.document = {
  querySelector() { return null; }, // no <meta name=jts-csrf> in this harness
  createElement(tag) {
    return { tagName: tag, className: "", textContent: "", attrs: {},
      setAttribute(k, v) { this.attrs[k] = v; } };
  },
  body: {
    prepend(node) { bannerNode = node; bodyChildren.unshift(node); },
  },
};
globalThis.location = { reload() { reloadCalled = true; } };
let pageAgeMs = 60000;
Object.defineProperty(globalThis, "performance", { value: { now: () => pageAgeMs } });

let nextResponse = null;
let lastInit = null;
let lastPath = null;
globalThis.fetch = async (path, init) => {
  lastPath = path;
  lastInit = init;
  if (nextResponse instanceof Error) throw nextResponse;
  return nextResponse;
};

function jsonResponse(status, jsonBody) {
  return { ok: status >= 200 && status < 300, status, async json() { return jsonBody; } };
}
function htmlResponse(status) {
  return {
    ok: status >= 200 && status < 300, status,
    async json() { throw new SyntaxError("Unexpected token < in JSON"); },
  };
}

const { getJSON, postJSON, isLostAnswer, isStaleSessionRejection } = await import(
  "../../deploy/assets/shared/js/http.js"
);

let passed = 0;
function check(condition, message) {
  assert.ok(condition, message);
  passed += 1;
}

// --- isStaleSessionRejection: classification unit coverage -----------------
check(
  isStaleSessionRejection({ status: 403, body: null }) === true,
  "403 with a non-JSON (null) body classifies as a stale session",
);
check(
  isStaleSessionRejection({ status: 403, body: { error: "some_domain_reason" } }) === false,
  "403 with any other JSON body is NOT a stale session (route keeps its own copy)",
);
check(
  isStaleSessionRejection({ status: 500, body: null }) === false,
  "a non-403 status is never classified as a stale session",
);

// --- postJSON integration: the stale-session 403 path -----------------------
{
  reloadCalled = false;
  bannerNode = null;
  nextResponse = htmlResponse(403); // reject_csrf's shape: 403, HTML body
  let thrown = null;
  try {
    await postJSON("/sound/speaker/crossover/capture-cancel", {});
  } catch (err) {
    thrown = err;
  }
  check(thrown !== null, "postJSON still throws on the stale-session 403 (callers keep their try/catch)");
  check(reloadCalled === true, "postJSON triggers location.reload() on a stale-session 403");
  check(
    bannerNode !== null && bannerNode.textContent === "This page went stale while idle — reloading…",
    "postJSON shows the honest stale-session copy, not a bare status code",
  );
  check(
    thrown.message === "This page went stale while idle — reloading…",
    `thrown error carries the honest copy, not a generic string (got: ${JSON.stringify(thrown && thrown.message)})`,
  );
  check(
    thrown.message !== "HTTP 403" &&
      thrown.message !== "Request rejected (HTTP 403). Reload the page and try again.",
    "thrown error is NOT the old generic synthesized string",
  );
}

// --- a refusal right after the load is not a stale page: no reload loop -----
{
  reloadCalled = false;
  pageAgeMs = 500;
  nextResponse = htmlResponse(403);
  let thrown = null;
  try {
    await postJSON("/wifi/scan");
  } catch (err) {
    thrown = err;
  }
  pageAgeMs = 60000;
  check(thrown.status === 403, "a refusal right after the load still reaches the caller");
  check(reloadCalled === false, "a refusal right after the load does not reload the page");
}

// --- regression: a JSON error payload still surfaces its own copy ----------
{
  reloadCalled = false;
  nextResponse = jsonResponse(500, { error: "solve failed: singular matrix" });
  let thrown = null;
  try {
    await postJSON("/sound/speaker/crossover/v2/session", {});
  } catch (err) {
    thrown = err;
  }
  check(thrown !== null, "postJSON still throws on a JSON error payload");
  check(
    thrown.message === "solve failed: singular matrix",
    `JSON error payloads keep surfacing their own message (got: ${JSON.stringify(thrown && thrown.message)})`,
  );
  check(reloadCalled === false, "a JSON error payload never triggers the stale-session reload");
}

// --- regression: a JSON 403 with its own domain error is not reload-hijacked
{
  reloadCalled = false;
  nextResponse = jsonResponse(403, { error: "capture_geometry not permitted here" });
  let thrown = null;
  try {
    await postJSON("/sound/speaker/crossover/v2/session", {});
  } catch (err) {
    thrown = err;
  }
  check(thrown !== null, "postJSON still throws on a JSON 403 with its own error field");
  check(
    thrown.message === "capture_geometry not permitted here",
    `a route's own JSON 403 copy survives untouched (got: ${JSON.stringify(thrown && thrown.message)})`,
  );
  check(reloadCalled === false, "a route's own JSON 403 never triggers the stale-session reload");
}

// --- keepalive: a teardown POST must be able to outlive the page -----------
// A pagehide handler's stop/restore is only worth sending if the browser is
// allowed to finish it after the page is gone. Without this on postJSON, every
// such caller drops back to a hand-rolled fetch and loses the shared plumbing.
{
  nextResponse = jsonResponse(200, { ok: true });
  await postJSON("/sound/settings", { match_loudness: true });
  check(lastInit.keepalive === false, "postJSON does not set keepalive by default");

  await postJSON("/sound/apply", { curve_id: "harman" }, { keepalive: true });
  check(lastInit.keepalive === true, "postJSON({keepalive:true}) rides it onto the fetch");
  check(
    lastInit.method === "POST" && lastInit.body === JSON.stringify({ curve_id: "harman" }),
    "the options bag leaves the method and JSON body alone",
  );
}

// --- getJSON: success body, the server's verdict, and non-JSON fallbacks ---
{
  nextResponse = jsonResponse(200, { value: 7 });
  const body = await getJSON("/probe");
  check(JSON.stringify(body) === JSON.stringify({ value: 7 }), "getJSON returns the success body");
  check(
    lastPath === "/probe" && JSON.stringify(lastInit) === JSON.stringify({ cache: "no-store" }),
    "getJSON fetches the path with cache: no-store",
  );
}
async function getJSONError(response) {
  nextResponse = response;
  try {
    await getJSON("/probe");
  } catch (err) {
    return err;
  }
  return null;
}
{
  const err = await getJSONError(jsonResponse(409, { error: "not_ready" }));
  check(
    err && err.message === "not_ready" && err.status === 409 && err.body.error === "not_ready",
    "getJSON keeps the server's JSON error verdict",
  );
}
{
  const err = await getJSONError(htmlResponse(500));
  check(
    err && err.message === "HTTP 500" && err.status === 500 && err.body === null,
    "getJSON falls back to the status for a non-JSON error",
  );
}
{
  // The browser's own words for a broken connection differ. The proxy's 502 or 504 is one, and so is a good
  // answer that breaks in its body.
  const lost = await Promise.all([
    new TypeError("Failed to fetch"), new TypeError("Load failed"), htmlResponse(502), htmlResponse(504),
    htmlResponse(200),
  ].map(getJSONError));
  check(lost.every(isLostAnswer), "a lost answer is not a refusal");
  check(new Set(lost.map((err) => err.message)).size === 1, "every lost answer has the same text");
  const refused = await getJSONError(jsonResponse(502, { error: "nmcli timed out" }));
  check(
    !isLostAnswer(refused) && refused.message === "nmcli timed out",
    "a 502 with a reason is the speaker's own refusal",
  );
}
{
  const err = await getJSONError(htmlResponse(403));
  check(
    err && err.status === 403 && err.body === null &&
      err.message === "Request rejected (HTTP 403). Reload the page and try again.",
    "a non-JSON 403 is actionable, not a JSON parse error",
  );
}

console.log(JSON.stringify({ ok: true, passed }));
