// SPDX-FileCopyrightText: 2026 Jasper Curry
//
// SPDX-License-Identifier: Apache-2.0

// main.js — /speaker/: a new name restarts audio, Bluetooth and voice, so its
// save asks first; a new room restarts nothing. The default speaker name rides
// in the form's data-default attribute (escaped server-side) rather than being
// baked into this cacheable module.

import { wireConfirmForms } from "/assets/shared/js/confirm-forms.js";

const form = document.getElementById("speaker-name-form");
const input = document.getElementById("speaker-name");

form.addEventListener("submit", () => {
  const name = input.value.trim() || form.dataset.default;
  if (name === input.defaultValue) {
    delete form.dataset.confirm;
  } else {
    form.dataset.confirm =
      `Rename speaker to "${name}"? This restarts audio, Bluetooth, and ` +
      "voice services. You may need to reconnect from your phone or computer.";
  }
});
wireConfirmForms();
