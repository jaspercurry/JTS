// SPDX-FileCopyrightText: 2026 Jasper Curry
//
// SPDX-License-Identifier: Apache-2.0

// Accessible stand-ins for the browser's native confirm()/alert().
//
// The browser can suppress the native ones ("prevent this page from creating more dialogs"),
// which silently defeats a restart or reboot guard, so there is no fallback to them. A
// <dialog>.showModal() (Chrome 37, Firefox 98, Safari 15.4) can't be suppressed and gives a
// focus trap, ESC-to-cancel, an inert backdrop and aria-modal for free.
//
//     if (await jtsConfirm("Reboot the speaker?", { danger: true })) { … }
//     await jtsAlert("Enter the password first.");
//
// These DO NOT block: a non-awaited call returns while the modal is open.

function openDialog({ message, title, buttons }) {
  const dlg = document.createElement("dialog");
  dlg.className = "jts-dialog";

  // <form method="dialog">: a submit button closes the dialog and sets dialog.returnValue to
  // its value.
  const form = document.createElement("form");
  form.method = "dialog";
  form.className = "jts-dialog__form";

  if (title) {
    const heading = document.createElement("h2");
    heading.className = "jts-dialog__title";
    heading.textContent = title;
    form.appendChild(heading);
  }

  // textContent, never innerHTML: messages interpolate untrusted strings (SSIDs, device
  // names, profile names).
  const body = document.createElement("p");
  body.className = "jts-dialog__body";
  body.textContent = message;
  form.appendChild(body);

  const actions = document.createElement("div");
  actions.className = "jts-dialog__actions";
  for (const spec of buttons) {
    const btn = document.createElement("button");
    btn.type = "submit";
    btn.value = spec.value;
    btn.textContent = spec.label;
    btn.className = "btn " + spec.btnClass;
    if (spec.autofocus) btn.autofocus = true;
    actions.appendChild(btn);
  }
  form.appendChild(actions);
  dlg.appendChild(form);
  document.body.appendChild(dlg);

  return new Promise((resolve) => {
    // ESC closes with an empty returnValue.
    dlg.addEventListener("close", () => {
      const value = dlg.returnValue;
      dlg.remove();
      resolve(value);
    }, { once: true });
    dlg.showModal();
  });
}

// Resolves true/false. `danger: true` styles the confirm button red and autofocuses Cancel, so
// a stray Enter can't fire it.
export function jtsConfirm(message, opts = {}) {
  const {
    title = "",
    confirmLabel = "Confirm",
    cancelLabel = "Cancel",
    danger = false,
  } = opts;
  return openDialog({
    message,
    title,
    buttons: [
      { label: cancelLabel, value: "cancel", btnClass: "btn--ghost", autofocus: danger },
      {
        label: confirmLabel,
        value: "confirm",
        btnClass: danger ? "btn--danger" : "btn--primary",
        autofocus: !danger,
      },
    ],
  }).then((value) => value === "confirm");
}

// Resolves when acknowledged.
export function jtsAlert(message, opts = {}) {
  const { title = "", okLabel = "OK" } = opts;
  return openDialog({
    message,
    title,
    buttons: [{ label: okLabel, value: "ok", btnClass: "btn--primary", autofocus: true }],
  }).then(() => undefined);
}
