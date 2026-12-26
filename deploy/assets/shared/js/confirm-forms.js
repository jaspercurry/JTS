// SPDX-FileCopyrightText: 2026 Jasper Curry
//
// SPDX-License-Identifier: Apache-2.0

// What every POST form of a page does on submit. A form with data-confirm="<message>"
// (data-confirm-danger="1" for the red style) asks first; then the submit button shows a busy
// label (data-busy-label) until the next page arrives. A disabled button still posts to its
// formaction, but not its own name=value.

import { jtsConfirm } from "/assets/shared/js/dialog.js";

function showBusy(btn) {
  const label = [...btn.childNodes];
  btn.disabled = true;
  btn.textContent = btn.dataset.busyLabel || "Working…";
  // Back can show this same document again.
  window.addEventListener("pageshow", () => {
    btn.disabled = false;
    btn.replaceChildren(...label);
  }, { once: true });
}

export function wireConfirmForms(root = document) {
  root.addEventListener("submit", async (event) => {
    const form = event.target;
    if (event.defaultPrevented || form.method !== "post") return;
    const btn = event.submitter || form.querySelector('[type="submit"]');
    if (form.dataset.confirm) {
      event.preventDefault();
      if (!(await jtsConfirm(form.dataset.confirm, {
        danger: form.dataset.confirmDanger === "1",
      }))) return;
      // Does not fire "submit" again.
      form.submit();
    }
    if (btn) showBusy(btn);
  });
}
