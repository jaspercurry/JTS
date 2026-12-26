# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Microphone + wake page at /assistant/wake/.

This module serves the page and the wake-word form (the model and the
sensitivity, one save and one restart). `jasper-control` owns the microphone/AEC truth, including the user-facing `mic_settings` view model
layered over the storage/runtime profile ids. The page's JavaScript renders
that model from `/aec` and posts intent to the routes under it, which nginx
sends straight to jasper-control; it does not decide what hardware can safely
run.

wake_model.env is mode 0644 (path + a number, not a secret) and jasper-voice
sources it AFTER /etc/jasper/jasper.env so wizard-written values win.

Behaviour lives in deploy/assets/wake/js/main.js; there is no inline
``<script>``.
"""
from __future__ import annotations

import functools
import html
import logging
import os
from collections.abc import Mapping
from http.server import BaseHTTPRequestHandler

from jasper.control.service_restart import restart_voice_daemon
from jasper.voice import wake_models
from jasper.platform.env_file import read_env_file
from jasper.platform.env_load import BASE_ENV_PATH, WAKE_MODEL_ENV_PATH
from ._common import (
    pair_banner_html,
    WizardHandler,
    Flash,
    Refused,
    begin_request,
    csrf_field_html,
    form_guarded,
    saving,
    send_html_response,
)
from .chrome import canonical_page, toggle_html

logger = logging.getLogger(__name__)


# ----------------------------------------------------------------------
# State helpers — pure where possible.
# ----------------------------------------------------------------------


def _active_model(state: dict[str, str]) -> str:
    """The wake-model string the daemon would actually load right now.

    Order of preference:
      1. wake_model.env (wizard-managed)
      2. process env (systemd already merged /etc/jasper/jasper.env)
      3. the registry default (``wake_models.default()``)
    """
    val = state.get("JASPER_WAKE_MODEL", "").strip()
    if val:
        return val
    return os.environ.get("JASPER_WAKE_MODEL", "").strip() or wake_models.default().model


def _slider_position(threshold: float) -> str:
    """Where the sensitivity slider stands for a threshold. Right is easier to
    wake, so the position is ``1 - threshold``, on the slider's 0.05 steps."""
    return f"{min(max(round((1 - threshold) * 20), 1), 19) / 20:.2f}"


# ----------------------------------------------------------------------
# HTML rendering.
# ----------------------------------------------------------------------


def _echo_card_html() -> str:
    return """
<section class="section echo-card">
  <div class="section__head">
    <h2 class="section__title">Echo cancellation</h2>
  </div>
  <div class="info-card">
    <div class="echo-status">
      <div class="echo-status__title" id="echo-status-title">checking…</div>
      <div class="echo-status__detail" id="echo-status-detail">—</div>
      <div class="echo-status__action" id="echo-status-action" hidden></div>
      <button class="btn btn--primary echo-status__commission" type="button"
              id="echo-commission-button" hidden
              disabled>Align echo cancellation</button>
      <div class="echo-status__commission-detail"
           id="echo-commission-detail" hidden></div>
    </div>
    <div class="firmware-update" id="firmware-update-card" hidden>
      <div class="firmware-update__copy">
        <div class="firmware-update__title" id="firmware-update-title">Firmware update</div>
        <div class="firmware-update__detail" id="firmware-update-detail">—</div>
        <div class="firmware-update__meta" id="firmware-update-meta">—</div>
      </div>
      <button class="btn btn--primary" type="button"
              id="firmware-update-button" disabled>Download and update firmware</button>
    </div>
  </div>
</section>"""


def _mic_status_card_html() -> str:
    """Render the compact mic/topology card and related USB export switch.

    Values are placeholders until deploy/assets/wake/js/main.js hydrates
    them from /aec. The USB export action lives beside the
    physical microphone prerequisites it depends on.
    """
    return f"""
<section class="section mic-status-card">
  <div class="section__head">
    <h2 class="section__title">Microphone</h2>
  </div>
  <div class="info-card">
    <div class="mic-status-grid">
      <div class="mic-status-item mic-status-item--wide">
        <div class="mic-status-label">Detected mic</div>
        <div class="mic-status-value" id="mic-status-name">checking…</div>
      </div>
      <div class="mic-status-item">
        <div class="mic-status-label">Firmware</div>
        <div class="mic-status-value" id="mic-status-firmware">checking…</div>
      </div>
      <div class="mic-status-item">
        <div class="mic-status-label">Mode</div>
        <div class="mic-status-value" id="mic-status-mode">checking…</div>
      </div>
      <div class="mic-status-item mic-status-item--wide">
        <div class="mic-status-label">Session audio</div>
        <div class="mic-status-value" id="mic-status-session-source">checking…</div>
      </div>
      <div class="mic-status-item mic-status-item--wide">
        <div class="mic-status-label">Wake phrase</div>
        <div class="mic-status-value" id="mic-status-wake-word">checking…</div>
      </div>
    </div>
    <div class="mic-status-warning" id="mic-status-warning" hidden></div>
    <div class="usb-mic-row is-disabled" id="usb-mic-row">
      <div class="usb-mic-copy">
        <div class="usb-mic-name">Use JTS as a computer microphone</div>
        <div class="usb-mic-desc">
          Exports a selectable microphone to the same USB connection. This
          never changes what JTS uses for voice or wake.
        </div>
        <div class="usb-mic-status" id="usb-mic-status">checking…</div>
      </div>
      {toggle_html("usb-mic-toggle", disabled=True)}
    </div>
    <div class="usb-mic-notice" id="usb-mic-notice">—</div>
    <div class="field usb-mic-source">
      <label for="usb-mic-leg-select">Computer microphone source</label>
      <select id="usb-mic-leg-select" disabled>
        <option value="">checking…</option>
      </select>
      <div class="usb-mic-source-description"
           id="usb-mic-leg-description">checking…</div>
      <div class="usb-mic-source-status" id="usb-mic-leg-status">checking…</div>
    </div>
  </div>
</section>"""


def _sensitivity_html(position: str) -> str:
    return f"""
<div class="sensitivity-panel">
  <div>
    <label class="sensitivity-title" for="sensitivity-input">Sensitivity</label>
    <div class="sensitivity-desc">
      Right: wakes more easily, but also by mistake. Left: needs a clearer
      wake word.
    </div>
  </div>
  <input type="range" id="sensitivity-input" name="sensitivity"
         min="0.05" max="0.95" step="0.05" value="{html.escape(position)}">
</div>"""


def _row_html(
    entry: wake_models.WakeModelEntry,
    *,
    is_active: bool,
    is_picked: bool,
    available: bool,
) -> str:
    """Render one model row. Disabled state shows a "not downloaded"
    badge instead of "recommended" / "active" so the household can
    tell at a glance why they can't pick it."""
    classes = ["wake-row"]
    if is_active:
        classes.append("is-active")
    if not available:
        classes.append("is-unavailable")

    badges = []
    if is_active:
        badges.append('<span class="badge badge--ok">active</span>')
    if entry.recommended and not is_active:
        badges.append('<span class="badge badge--ok">recommended</span>')
    if not available:
        badges.append('<span class="badge badge--idle">not downloaded</span>')

    radio_attrs = ['type="radio"', 'name="model"', f'value="{html.escape(entry.key)}"']
    if is_picked:
        radio_attrs.append("checked")
    if not available:
        radio_attrs.append("disabled")
    radio = f'<input {" ".join(radio_attrs)}>'

    stats_bits: list[str] = []
    if entry.fa_per_hour is not None:
        stats_bits.append(
            f"~{entry.fa_per_hour:.2f} false fires/hour (author-reported)"
        )
    if entry.bundled:
        stats_bits.append("bundled with openWakeWord")
    else:
        stats_bits.append("downloaded at install time")
    stats_bits.append(
        f'<a href="{html.escape(entry.source_url)}" target="_blank" rel="noopener">source ↗</a>'
    )

    return f"""
<label class="{' '.join(classes)}">
  <div class="wake-row__head">
    {radio}
    <span class="wake-row__label">{html.escape(entry.label)}</span>
    {' '.join(badges)}
  </div>
  <div class="pronunciation">{html.escape(entry.pronunciation)}</div>
  <div class="wake-row__desc">{html.escape(entry.description)}</div>
  <div class="wake-row__stats">{' · '.join(stats_bits)}</div>
</label>"""


def _custom_row_html(model: str, *, is_active: bool) -> str:
    """Operator set JASPER_WAKE_MODEL by hand to something outside the
    curated registry — show it as a non-clickable info row so the
    wizard never silently overwrites their choice. They keep it by
    leaving the radio alone; they replace it by picking a registered
    row and hitting Save."""
    active_cls = " is-active" if is_active else ""
    active_badge = '<span class="badge badge--ok">active</span>' if is_active else ""
    return f"""
<label class="wake-row wake-row--static{active_cls}">
  <div class="wake-row__head">
    <input type="radio" name="model" value="__custom__" checked disabled>
    <span class="wake-row__label">Custom: {html.escape(model)}</span>
    {active_badge}
  </div>
  <div class="wake-row__desc">
    Set via <code>JASPER_WAKE_MODEL</code> in
    <code>{html.escape(BASE_ENV_PATH)}</code>. The wizard won't touch this
    unless you pick one of the rows above and hit Save (which writes
    <code>{html.escape(WAKE_MODEL_ENV_PATH)}</code>, layered on top).
  </div>
</label>"""


def _privacy_disclosure_html() -> str:
    return """
<details class="disclosure">
  <summary>Wake recordings and privacy</summary>
  <div class="disclosure__body">
    <p>
      JTS stores short wake-event WAV windows and SQLite metadata locally
      under <code>/var/lib/jasper/wake-events/</code> for reliability review.
    </p>
    <p>
      Nothing leaves the speaker automatically. Export with
      <code>scripts/fetch-wake-events.sh</code>.
      <code>scripts/reset-wake-events.sh</code> archives before resetting;
      delete old archives manually when you want erasure.
    </p>
  </div>
</details>"""


def _index_html(
    state: dict[str, str], csrf_token: str = "", *,
    status_msg: str = "", submitted: Mapping[str, str] | None = None,
) -> bytes:
    active = _active_model(state)
    active_entry = wake_models.by_model(active)
    picked = wake_models.by_key((submitted or {}).get("model", ""))
    if picked is None or not wake_models.is_available(picked):
        picked = active_entry
    rows: list[str] = []
    if active_entry is None and active:
        # Custom row at the top so the household sees what's currently
        # in effect before the registered alternatives.
        rows.append(_custom_row_html(active, is_active=True))
    for entry in wake_models.REGISTRY:
        rows.append(_row_html(
            entry,
            is_active=(active_entry is entry),
            is_picked=(picked is entry),
            available=wake_models.is_available(entry),
        ))
    position = (submitted or {}).get("sensitivity") or _slider_position(
        wake_models.read_wake_threshold(),
    )
    body = f"""  {_mic_status_card_html()}

  {_echo_card_html()}

  <section class="section">
    <div class="section__head">
      <h2 class="section__title">Wake word</h2>
    </div>
    <p class="wake-help">
      Choose the wake phrase and sensitivity. Saving restarts voice; it listens
      again in about 4 seconds. Re-run deploy to retry models marked
      <em>not downloaded</em>.
    </p>
    <form method="post" action="save">
      {csrf_field_html(csrf_token)}
      {_sensitivity_html(position)}
      {''.join(rows)}
      <div class="form-actions">
        <button type="submit" class="btn btn--primary"
                data-busy-label="Saving…">Save and restart voice</button>
      </div>
    </form>

    {_privacy_disclosure_html()}
  </section>"""
    return canonical_page(
        "Wake word", body,
        page_css_href="/assets/wake/wake.css",
        back_href="/assistant/", back_label="Assistant",
        status_msg=status_msg, notice_html=pair_banner_html(),
        module="/assets/wake/js/main.js",
    )


# ----------------------------------------------------------------------
# HTTP handler.
# ----------------------------------------------------------------------


def _make_handler() -> type[WizardHandler]:
    def _get_index(handler: BaseHTTPRequestHandler) -> None:
        state = read_env_file(wake_models.WAKE_MODEL_FILE)
        ctx = begin_request(handler)
        send_html_response(handler, _index_html(
            state, ctx["csrf_token"], status_msg=ctx["flash"],
        ))

    @form_guarded
    def _post_save(handler: BaseHTTPRequestHandler, form: dict[str, str]) -> Flash:
        page = functools.partial(
            _index_html, read_env_file(wake_models.WAKE_MODEL_FILE), submitted=form,
        )
        key = (form.get("model") or "").strip()
        position = form.get("sensitivity")
        client = handler.address_string()
        with saving(render=page):
            # An unmoved slider keeps a stored threshold that lies between two steps.
            unmoved = _slider_position(wake_models.read_wake_threshold())
            threshold = (
                1 - float(position)
                if position and float(position) != float(unmoved) else None
            )
            if key:
                try:
                    picked = wake_models.select_wake_model(
                        key, via="wizard", client=client, threshold=threshold,
                    )
                except wake_models.WakeModelRefused as e:
                    raise Refused(str(e), render=page) from e
                saved = picked.entry.label
            elif threshold is not None:
                # A Custom model's radio renders disabled, so the browser posts none.
                wake_models.select_wake_threshold(threshold, via="wizard", client=client)
                saved = "the sensitivity"
            else:
                raise Refused(
                    "Nothing to save. Pick a wake word or move the slider.", render=page,
                )
        return Flash(f"Saved {saved}.", restart=restart_voice_daemon().outcome)

    _GET_ROUTES = {"/": _get_index}
    _POST_ROUTES = {"/save": _post_save}

    class Handler(WizardHandler):
        get_routes = _GET_ROUTES
        post_routes = _POST_ROUTES
        post_guard = "per-body"

    return Handler
