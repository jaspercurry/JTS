// SPDX-FileCopyrightText: 2026 Jasper Curry
//
// SPDX-License-Identifier: Apache-2.0

// The Home Assistant wizard page. home_assistant_setup.py renders it in one of
// three states (none / partial / connected); this module serves the first and
// the last.
//
// The page never holds the HA token, only its masked form: the copy button fills
// the prompt with placeholders.
//
// Untrusted strings (mDNS-advertised instance names/URLs) are written via
// textContent / escaped data-* attributes, never innerHTML.

import { copyText } from "/assets/shared/js/copy.js";
import { csrfHeaders } from "/assets/shared/js/http.js";
import { wireConfirmForms } from "/assets/shared/js/confirm-forms.js";

function spinner() {
  const s = document.createElement("span");
  s.className = "spinner";
  return s;
}

function setLoading(el, label) {
  el.replaceChildren(spinner(), document.createTextNode(label));
}

async function postForm(path) {
  return fetch(path, { method: "POST", headers: csrfHeaders({}) });
}

// ---- state 1: discover + recent-URL fill

function wireDiscover() {
  const btn = document.getElementById("discover-btn");
  const status = document.getElementById("discover-status");
  const results = document.getElementById("discover-results");
  const urlField = document.getElementById("url");
  if (!btn || !results || !urlField) return; // not state 1

  function fillUrl(value) {
    urlField.value = value;
    urlField.focus();
    urlField.scrollIntoView({ behavior: "smooth", block: "center" });
  }

  function makeRow(item) {
    const row = document.createElement("button");
    row.type = "button";
    row.className = "discover-row";
    row.dataset.url = item.url || "";

    const nameLine = document.createElement("span");
    nameLine.className = "row-name";
    nameLine.textContent = item.location_name || "Home Assistant";
    if (item.version) {
      const ver = document.createElement("span");
      ver.className = "row-version";
      ver.textContent = ` (${item.version})`;
      nameLine.appendChild(ver);
    }

    const urlLine = document.createElement("span");
    urlLine.className = "row-url";
    urlLine.textContent = item.url || "";

    row.append(nameLine, urlLine);
    row.addEventListener("click", () => fillUrl(row.dataset.url));
    return row;
  }

  btn.addEventListener("click", async () => {
    btn.disabled = true;
    if (status) setLoading(status, "Scanning the network…");
    results.replaceChildren();
    try {
      const r = await postForm("./discover");
      const data = await r.json();
      const items = (data && data.instances) || [];
      if (items.length === 0) {
        const empty = document.createElement("p");
        empty.className = "discover-empty";
        empty.textContent =
          "No Home Assistant instances found on this network. " +
          "Use the manual URL field below.";
        results.replaceChildren(empty);
      } else {
        results.replaceChildren(...items.map(makeRow));
      }
      if (status) status.textContent = "";
    } catch (e) {
      if (status) status.textContent = "Scan failed: " + e.message;
    }
    btn.disabled = false;
  });

  for (const chip of document.querySelectorAll(".recent-link")) {
    chip.addEventListener("click", () => fillUrl(chip.dataset.url || ""));
  }
}

// ---- state 3: connected

function readPageData() {
  const el = document.getElementById("ha-page-data");
  if (!el) return null;
  try {
    return JSON.parse(el.textContent || "{}");
  } catch (e) {
    return {};
  }
}

function wireConnected() {
  const testBtn = document.getElementById("test-btn");
  const agentSelect = document.getElementById("agent_id");
  if (!testBtn && !agentSelect) return; // not state 3

  const pageData = readPageData() || {};
  const currentAgent = pageData.currentAgent || "";

  // ./ready is one HA call (GET /api/), for the poll loop; ./verify is three, for
  // the agent picker.
  async function pollReady() {
    try {
      const r = await postForm("./ready");
      const data = await r.json();
      return Boolean(data && data.ok);
    } catch (e) {
      return false;
    }
  }
  async function fullVerify() {
    try {
      const r = await postForm("./verify");
      return await r.json();
    } catch (e) {
      return null;
    }
  }

  function populateAgents(data) {
    if (!data || !data.ok || !agentSelect) return;
    while (agentSelect.options.length > 1) agentSelect.remove(1);
    for (const a of data.agents || []) {
      const opt = document.createElement("option");
      opt.value = a.entity_id;
      opt.textContent = a.name + " (" + a.entity_id + ")";
      if (a.entity_id === currentAgent) opt.selected = true;
      agentSelect.appendChild(opt);
    }
    if (data.instance_name && data.instance_name !== "Home Assistant") {
      document.title = data.instance_name + " · Home Assistant · JTS speaker";
    }
  }

  // restarting=1: the page just landed from a successful ./save. Poll ./ready
  // every 1 s for up to 15 s, behind a "Configuring…" chip. ./ready asks Home
  // Assistant only, not jasper-voice.
  const isRestarting =
    new URLSearchParams(window.location.search).get("restarting") === "1";

  (async () => {
    if (!isRestarting) {
      populateAgents(await fullVerify());
      return;
    }
    const card = document.querySelector(".info-card");
    const chip = document.createElement("div");
    chip.className = "ha-chip ha-chip--busy";
    chip.append(
      spinner(),
      Object.assign(document.createElement("span"), {
        textContent:
          "Configuring… the speaker is finishing its restart. " +
          "Voice commands will work in a few seconds.",
      }),
    );
    if (card) card.insertAdjacentElement("afterend", chip);

    const deadline = Date.now() + 15000;
    while (Date.now() < deadline) {
      if (await pollReady()) {
        const data = await fullVerify();
        chip.className = "ha-chip ha-chip--ok";
        chip.replaceChildren(
          Object.assign(document.createElement("strong"), {
            textContent: "Ready.",
          }),
          document.createTextNode(" Smart-home commands work now."),
        );
        populateAgents(data);
        history.replaceState(null, "", window.location.pathname);
        return;
      }
      await new Promise((r) => setTimeout(r, 1000));
    }
    chip.className = "ha-chip ha-chip--warn";
    chip.replaceChildren(
      document.createTextNode(
        "The restart is taking longer than expected. ",
      ),
    );
    const retry = document.createElement("button");
    retry.type = "button";
    retry.className = "btn btn--default";
    retry.textContent = "Test connection";
    retry.addEventListener("click", async () => populateAgents(await fullVerify()));
    chip.append(retry, document.createTextNode(" in a moment."));
    history.replaceState(null, "", window.location.pathname);
  })();

  const testStatus = document.getElementById("test-status");
  if (testBtn) {
    testBtn.addEventListener("click", async () => {
      testBtn.disabled = true;
      if (testStatus) setLoading(testStatus, "Checking…");
      try {
        const r = await postForm("./verify");
        const data = await r.json();
        if (testStatus) {
          testStatus.className = "form-hint";
          if (data.ok) {
            testStatus.textContent =
              "Connected to " +
              (data.instance_name || "Home Assistant") +
              (data.version ? " (" + data.version + ")" : "") +
              ".";
            testStatus.classList.add("ha-ok");
          } else {
            testStatus.textContent = data.error || "Connection failed.";
            testStatus.classList.add("ha-err");
          }
        }
      } catch (e) {
        if (testStatus) testStatus.textContent = "Network error: " + e.message;
      }
      testBtn.disabled = false;
    });
  }

  wireCopyButton(pageData.voicePackPrompt || "");
}

const URL_PLACEHOLDER_FOR_SHARING =
  "<your HA URL, e.g. http://homeassistant.local:8123>";
const TOKEN_PLACEHOLDER_FOR_SHARING =
  "<paste a long-lived access token from HA → Profile → Security → " +
  "Long-Lived Access Tokens>";

function wireCopyButton(template) {
  const feedback = document.getElementById("copy-voice-prompt-feedback");
  function showFeedback(msg, ok) {
    if (!feedback) return;
    feedback.textContent = msg;
    feedback.classList.toggle("ha-ok", ok);
    feedback.classList.toggle("ha-err", !ok);
    feedback.classList.add("shown");
    setTimeout(() => feedback.classList.remove("shown"), 3000);
  }

  const plainBtn = document.getElementById("copy-voice-prompt-btn");
  if (plainBtn) {
    plainBtn.addEventListener("click", async () => {
      const text = template
        .replace("{HA_URL_PLACEHOLDER}", URL_PLACEHOLDER_FOR_SHARING)
        .replace("{HA_TOKEN_PLACEHOLDER}", TOKEN_PLACEHOLDER_FOR_SHARING);
      const ok = await copyText(text);
      showFeedback(
        ok
          ? "Prompt copied — paste into your coding agent"
          : "Copy failed — try selecting the page text manually",
        ok,
      );
    });
  }
}

wireDiscover();
wireConnected();
wireConfirmForms();
