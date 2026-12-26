// SPDX-FileCopyrightText: 2026 Jasper Curry
//
// SPDX-License-Identifier: Apache-2.0

// The /assistant/google/ wizard is server-rendered forms. With JS off the forms
// still submit; you just lose the localStorage step tracker, the copy buttons,
// the Client-ID reveal, and the pre-submit confirms.
//
// Everything binds via delegated listeners on escaped data-* hooks: no inline
// handlers, no untrusted strings baked into JS.

import { jtsConfirm } from "/assets/shared/js/dialog.js";
import { wireConfirmForms } from "/assets/shared/js/confirm-forms.js";
import { wireCopyButtons } from "/assets/shared/js/copy.js";

wireConfirmForms();
wireCopyButtons();

document.addEventListener("click", async (event) => {
  const target = event.target;
  if (!(target instanceof Element)) return;

  if (target instanceof HTMLInputElement && target.hasAttribute("data-select-on-click")) {
    target.select();
    return;
  }

  // "Show full" Client ID, from data-full (escaped server-side).
  const revealBtn = target.closest('[data-action="reveal-client-id"]');
  if (revealBtn) {
    const display = document.getElementById("client-id-display");
    if (display) display.textContent = revealBtn.dataset.full || "";
    revealBtn.style.display = "none";
    return;
  }

  const resetBtn = target.closest('[data-action="reset-progress"]');
  if (resetBtn) {
    const ok = await jtsConfirm(
      "Forget which steps you marked done? The form at the bottom still works either way."
    );
    if (ok) {
      try {
        localStorage.removeItem(STORAGE_KEY);
      } catch (e) {
        /* private mode / quota — ignore */
      }
      location.reload();
    }
    return;
  }

  const markBtn = target.closest("button.mark-done");
  if (markBtn) {
    event.preventDefault();
    const stepEl = markBtn.closest("li.setup-step");
    if (stepEl) markDone(stepEl);
  }
});

// Setup-wizard progress: the numbers of the done steps are a JSON array in
// localStorage. The browser's native <details> toggle still works after
// initWizard(), which sets the state once.
const STORAGE_KEY = "jts.google.wizard.done";

function loadDone() {
  try {
    const raw = localStorage.getItem(STORAGE_KEY);
    const arr = raw ? JSON.parse(raw) : [];
    return Array.isArray(arr) ? arr : [];
  } catch (e) {
    return [];
  }
}

function saveDone(arr) {
  try {
    localStorage.setItem(STORAGE_KEY, JSON.stringify(arr));
  } catch (e) {
    /* private mode / quota — silent */
  }
}

function initWizard() {
  const done = loadDone();
  let firstNotDoneOpened = false;
  document.querySelectorAll("li.setup-step").forEach((el) => {
    const step = el.dataset.step;
    const details = el.querySelector("details");
    if (!details) return;
    const isDone = done.indexOf(step) !== -1;
    if (isDone) {
      el.classList.add("done");
      details.removeAttribute("open");
    } else if (!firstNotDoneOpened) {
      firstNotDoneOpened = true;
      el.classList.add("active");
      details.setAttribute("open", "");
    }
  });
}

function markDone(stepEl) {
  const step = stepEl.dataset.step;
  const done = loadDone();
  if (done.indexOf(step) === -1) done.push(step);
  saveDone(done);
  stepEl.classList.add("done");
  stepEl.classList.remove("active");
  const details = stepEl.querySelector("details");
  if (details) details.removeAttribute("open");
  let next = stepEl.nextElementSibling;
  while (next && next.classList.contains("done")) {
    next = next.nextElementSibling;
  }
  if (next) {
    next.classList.add("active");
    const nDetails = next.querySelector("details");
    if (nDetails) nDetails.setAttribute("open", "");
    setTimeout(() => {
      next.scrollIntoView({ behavior: "smooth", block: "start" });
    }, 80);
  }
}

// The read-only guide on the management page has the same li.setup-step rows, so
// it gets the same collapse and expand.
initWizard();
