// SPDX-FileCopyrightText: 2026 Jasper Curry
//
// SPDX-License-Identifier: Apache-2.0

// CSRF-aware fetch helpers for the canonical pages.
//
// The CSRF token rides in the <meta name="jts-csrf"> tag that canonical_page() renders into
// the (no-store) HTML; it is read at call time, so the cacheable module never bakes in a
// secret.

function csrfToken() {
  const meta = document.querySelector("meta[name=jts-csrf]");
  return meta ? meta.content : "";
}

// True for a rejection by jasper.web._common's reject_csrf (stale or missing CSRF token) or
// guard_mutating_host (a Host/Origin outside the allowlist). Both answer with a tiny HTML
// page, so `err.body === null` tells them from a route's own JSON {error:"..."} 403. A
// reload mints a valid token (issue #1926).
export function isStaleSessionRejection(err) {
  return !!(err && err.status === 403 && err.body === null);
}

// A page this young cannot be stale: another cause refuses it (blocked cookies,
// a forwarded port), and a reload would repeat a request that the page sends by
// itself at load, without end.
const MIN_STALE_AGE_MS = 10000;

const STALE_SESSION_MESSAGE = "This page went stale while idle — reloading…";

const NO_ANSWER_MESSAGE = "The speaker did not answer. Try again.";

// The connection broke, or the proxy sent its own 502 or 504. The speaker can still have done
// the work, so this is not a refusal.
export function isLostAnswer(err) {
  return !err.status || (err.body === null && (err.status === 502 || err.status === 504));
}

// Returns the copy so the caller can also set it as the thrown error's message, in case a
// page's own catch renders err.message before the reload takes effect.
function reloadForStaleSession() {
  if (typeof document !== "undefined" && document.body) {
    try {
      const banner = document.createElement("div");
      banner.className = "banner banner--info";
      banner.setAttribute("role", "status");
      banner.textContent = STALE_SESSION_MESSAGE;
      document.body.prepend(banner);
    } catch (_) { /* defensive — reload still proceeds */ }
  }
  if (typeof location !== "undefined" && typeof location.reload === "function") {
    location.reload();
  }
  return STALE_SESSION_MESSAGE;
}

export function csrfHeaders(headers) {
  const out = headers || {};
  const token = csrfToken();
  if (token) out["X-CSRF-Token"] = token;
  return out;
}

export function jsonHeaders() {
  return csrfHeaders({ "Content-Type": "application/json" });
}

// fetch() rejects with the browser's own words.
async function send(path, init) {
  try {
    return await fetch(path, init);
  } catch (cause) {
    throw new Error(NO_ANSWER_MESSAGE, { cause });
  }
}

export async function getJSON(path) {
  return parseResponse(await send(path, { cache: "no-store" }));
}

// Failures throw an Error with the server's JSON verdict on `.body` and the status on
// `.status`.
async function parseResponse(r) {
  if (!r.ok) {
    let parsed = null;
    try { parsed = await r.json(); } catch (_) { /* non-JSON error page */ }
    const message = (parsed && parsed.error)
      ? parsed.error
      : r.status === 403
        ? "Request rejected (HTTP 403). Reload the page and try again."
        : "HTTP " + r.status;
    const err = new Error(message);
    err.status = r.status;
    err.body = parsed;
    if (isLostAnswer(err)) err.message = NO_ANSWER_MESSAGE;
    throw err;
  }
  return r.json().catch((cause) => { throw new Error(NO_ANSWER_MESSAGE, { cause }); });
}

// APIs put their actionable failure detail IN the body (per-member results, precondition
// reasons, rolled_back flags), and the thrown Error carries it on `.body`.
//
// `keepalive` lets a teardown POST (a pagehide stop or restore) outlive the page.
export async function postJSON(path, body, { keepalive = false } = {}) {
  const payload = JSON.stringify(body === undefined ? {} : body);
  try {
    return await parseResponse(await send(path, {
      method: "POST", headers: jsonHeaders(), body: payload, keepalive: !!keepalive,
    }));
  } catch (err) {
    if (isStaleSessionRejection(err) && performance.now() > MIN_STALE_AGE_MS) {
      err.message = reloadForStaleSession();
    }
    throw err;
  }
}

// POST a control action without a body, for callers that reflect the raw status into a
// button label. `body` is the parsed JSON response ({} when non-JSON).
export async function postControlAction(path) {
  const r = await fetch(path, { method: "POST", headers: csrfHeaders() });
  const body = await r.json().catch(() => ({}));
  return { ok: r.ok, status: r.status, body };
}

// One scheduler for every live surface. A backgrounded tab (a phone in a pocket) otherwise
// keeps a 1 GB Pi answering the same request every few seconds, so a hidden tab slows to
// hiddenIntervalMs and comes current the moment it is looked at again.
const HIDDEN_INTERVAL_MS = 60000;

// Run fn() now, then every intervalMs until the returned stop() is called.
// Ticks never overlap (fn is awaited) and a rejected fn is retried on the next
// tick, so one failed request can't end the poll.
export function startPolling(fn, { intervalMs, hiddenIntervalMs = HIDDEN_INTERVAL_MS } = {}) {
  let timer = null;
  let running = false;
  let stopped = false;
  let wakePending = false;
  const hidden = () => document.visibilityState === "hidden";

  function schedule(delayMs) {
    if (timer !== null) clearTimeout(timer);
    if (stopped) return;
    timer = setTimeout(tick, hidden() ? Math.max(delayMs, hiddenIntervalMs) : delayMs);
  }

  async function tick() {
    timer = null;
    // A tick landing mid-run is handed to the run in flight, which comes
    // current the moment it settles instead of waiting out another interval.
    if (running) {
      wakePending = true;
      return;
    }
    running = true;
    try {
      await fn();
    } catch (err) {
      console.error("poll failed", err);
    }
    running = false;
    const soon = wakePending;
    wakePending = false;
    schedule(soon ? 0 : intervalMs);
  }

  function onVisibility() { schedule(hidden() ? intervalMs : 0); }

  document.addEventListener("visibilitychange", onVisibility);
  tick();
  return function stop() {
    stopped = true;
    if (timer !== null) clearTimeout(timer);
    timer = null;
    document.removeEventListener("visibilitychange", onVisibility);
  };
}
