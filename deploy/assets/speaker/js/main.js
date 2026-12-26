// SPDX-FileCopyrightText: 2026 Jasper Curry
//
// SPDX-License-Identifier: Apache-2.0

// A new name restarts audio, Bluetooth and voice, so its save asks first; a new room restarts
// nothing, and the server refuses an empty name. The form carries the saved name (data-saved)
// because after a refused save the box holds a name that is not saved.

import { wireConfirmForms } from "/assets/shared/js/confirm-forms.js";

const form = document.getElementById("speaker-name-form");
const input = document.getElementById("speaker-name");

form.addEventListener("submit", () => {
  const name = input.value.trim();
  if (!name || name === form.dataset.saved) {
    delete form.dataset.confirm;
  } else {
    form.dataset.confirm =
      `Rename speaker to "${name}"? This restarts audio, Bluetooth, and ` +
      "voice services. You may need to reconnect from your phone or computer.";
  }
});
wireConfirmForms();
