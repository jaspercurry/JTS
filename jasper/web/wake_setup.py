# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Microphone + wake page at /assistant/wake/.

The page is backend-driven. `jasper-control` owns the microphone/AEC
truth, including the user-facing `mic_settings` view model layered over
the storage/runtime profile ids. Browser JavaScript renders that model
and posts intent back through the existing proxy routes; it does not
decide what hardware can safely run.

Three stacked sections, one page:

  1. **Microphone** — compact read-only hardware/capability summary
     hydrated from `/aec.mic_settings.mic`.

  2. **Echo cancellation** — read-only status, the firmware-update
     prompt and the chip-AEC commission button.

  3. **Wake word** — wake model picker + sensitivity.

The model picker and the sensitivity slider write the same
/var/lib/jasper/wake_model.env so a model save preserves any
JASPER_WAKE_THRESHOLD the slider wrote, and vice versa. Both kick
jasper-voice directly.

Persistence: wake_model.env at mode 0644 (path + a number, not a
secret). The jasper-voice systemd unit sources it AFTER
/etc/jasper/jasper.env so wizard-written values win over operator-
managed defaults — same pattern as voice_provider.env.

Presentation runs on the canonical design system: the page renders
through ``canonical_page`` + ``canonical_header`` (app.css from
/assets/), and its behaviour lives in the ES module at
deploy/assets/wake/js/main.js (loaded as ``type="module"``). The
page-specific card / slider / model-picker visuals are in
deploy/assets/wake/wake.css. There is no inline ``<script>``.

URL surface (after nginx strips the /assistant/wake/ prefix):
  GET  /                page render
  GET  /detection.json  proxy jasper-control /aec — includes the
                        backend-owned mic_settings view model
  POST /firmware/update proxy jasper-control /aec/firmware/update — start
                        a required mic firmware update job
  POST /commission      proxy jasper-control /aec/commission — start the
                        audible chip-AEC re-measurement oneshot
  POST /usb-mic         body {enabled: bool} — expose/remove the cleaned mic
                        as the UAC2 host-input direction
  POST /usb-mic-leg     body {leg: str} — choose the server-advertised source
                        sent to the computer microphone
  POST /sensitivity     body {value: float}  — proxy jasper-control
                        /aec/threshold on 127.0.0.1:8780
  POST /save            write wake_model.env + restart voice daemon
"""
from __future__ import annotations

import html
import json
import logging
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from jasper.control.service_restart import restart_voice_daemon
from ..platform import systemd
from jasper.platform.log_event import log_event
from jasper.service_state import wake_models
from jasper.platform.env_file import read_env_file
from jasper.platform.env_load import BASE_ENV_PATH, WAKE_MODEL_ENV_PATH
from ._common import (
    pair_banner_html,
    DEFAULT_CONTROL_BASE,
    RESTART_CLAUSE,
    begin_request,
    csrf_field_html,
    dispatch_get,
    dispatch_post,
    form_guarded,
    header_guarded,
    json_body,
    proxy_get,
    proxy_post,
    read_json_body,
    send_html_response,
    send_proxy_json,
    send_see_other,
)
from .chrome import canonical_banner, canonical_header, canonical_page, toggle_html

logger = logging.getLogger(__name__)


# Cache-busted link to this page's own stylesheet. canonical_page() links
# app.css itself; page CSS rides in via page_css_href.
WAKE_PAGE_CSS_HREF = "/assets/wake/wake.css"


# ----------------------------------------------------------------------
# State helpers — pure where possible.
# ----------------------------------------------------------------------


def _load_state(path: str = WAKE_MODEL_ENV_PATH) -> dict[str, str]:
    """Read the wizard-managed env file ({} on missing/blank)."""
    return read_env_file(path)


def _active_model(state: dict[str, str]) -> str:
    """The wake-model string the daemon would actually load right now.

    Order of preference:
      1. wake_model.env (wizard-managed)
      2. process env (systemd already merged /etc/jasper/jasper.env)
      3. compiled-in default ("hey_jarvis")
    """
    val = state.get("JASPER_WAKE_MODEL", "").strip()
    if val:
        return val
    return os.environ.get("JASPER_WAKE_MODEL", "").strip() or "hey_jarvis"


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
    them from /detection.json. The USB export action lives beside the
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


def _sensitivity_html() -> str:
    return """
<div class="sensitivity-panel">
  <div class="sensitivity-copy">
    <div class="sensitivity-title">Sensitivity</div>
    <div class="sensitivity-desc">
      Lower fires more easily; higher needs a more confident wake match.
    </div>
  </div>
  <div class="sensitivity-control">
    <input type="range" id="sensitivity-input"
           min="0.05" max="0.95" step="0.05" value="0.5" disabled>
    <span class="sensitivity-value" id="sensitivity-value">—</span>
    <button class="btn btn--ghost" id="sensitivity-save"
            type="button" disabled>Save</button>
  </div>
</div>"""


def _row_html(
    entry: wake_models.WakeModelEntry,
    *,
    is_active: bool,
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
    if is_active:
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


def _index_html(state: dict[str, str], csrf_token: str = "", *, status_msg: str = "") -> bytes:
    active = _active_model(state)
    active_entry = wake_models.by_model(active)
    rows: list[str] = []
    if active_entry is None and active:
        # Custom row at the top so the household sees what's currently
        # in effect before the registered alternatives.
        rows.append(_custom_row_html(active, is_active=True))
    for entry in wake_models.REGISTRY:
        rows.append(_row_html(
            entry,
            is_active=(active_entry is entry),
            available=wake_models.is_available(entry),
        ))
    # The CSRF meta tag (read by the detection-card module for state-changing
    # fetches) is emitted by canonical_page() when csrf_token is given; the
    # model-picker form additionally carries a hidden field via
    # csrf_field_html(). The page's behaviour ships as the ES module at
    # /assets/wake/js/main.js — no inline <script>.
    body = f"""
{canonical_header("Wake word", back_href="/assistant/", back_label="Assistant")}
{pair_banner_html()}
<main class="page">
  {canonical_banner(status_msg)}
  {_mic_status_card_html()}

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
    {_sensitivity_html()}

    <form method="post" action="save" id="wake-form">
      {csrf_field_html(csrf_token) if csrf_token else ''}
      {''.join(rows)}
      <div class="form-actions">
        <button type="submit" class="btn btn--primary" id="wake-save">Save and restart voice</button>
      </div>
    </form>

    {_privacy_disclosure_html()}
  </section>
</main>
<script type="module" src="/assets/wake/js/main.js"></script>
"""
    return canonical_page(
        "Wake word", body,
        csrf_token=csrf_token,
        page_css_href=WAKE_PAGE_CSS_HREF,
    )


# ----------------------------------------------------------------------
# Detection-card request handlers — proxy to jasper-control.
# ----------------------------------------------------------------------

# Maximum JSON body length accepted on the JSON POST routes. Real
# payloads are ~20 B ({"enabled": true} / {"value": 0.5}); anything
# bigger is malformed or abusive and rejected before we proxy upstream.
_JSON_BODY_LIMIT = 4096

# /aec/usb-mic, /aec/usb-mic-leg and /aec/commission each kick a unit through
# jasper.control.restart_broker.reset_then_manage: up to two broker round
# trips (a reset-failed leg, then the verb leg), each waiting its own exec
# bound plus the broker's client socket margin
# (source_intent_units._CLIENT_SOCKET_MARGIN_SEC, 5 s) rather than the bare exec
# bound. jasper-control bounds both legs at
# handlers.aec._ONESHOT_KICK_TIMEOUT_SEC (2 s), so the worst case is
# 2 * (2 + 5) = 14 s; this proxy timeout must clear that or a merely-slow
# broker leg becomes a 502 after the kick is already enqueued.
_AEC_BROKER_KICK_PROXY_TIMEOUT_SEC = 15.0


def _apply_sensitivity(
    value: float, *, control_base: str,
) -> tuple[int, bytes]:
    """Forward a /sensitivity POST to jasper-control's
    /aec/threshold. Wire-level vocabulary translates: wizard says
    `value`, jasper-control's API says `threshold`."""
    return proxy_post(
        "/aec/threshold",
        control_base=control_base, timeout=5.0,
        body=json.dumps({"threshold": value}).encode(),
    )


def _apply_usb_mic(
    enabled: bool,
    *,
    control_base: str,
) -> tuple[int, bytes]:
    """Forward the computer-microphone switch to jasper-control."""

    return proxy_post(
        "/aec/usb-mic",
        control_base=control_base,
        timeout=_AEC_BROKER_KICK_PROXY_TIMEOUT_SEC,
        body=json.dumps({"enabled": enabled}).encode(),
    )


def _apply_usb_mic_leg(
    leg: str,
    *,
    control_base: str,
) -> tuple[int, bytes]:
    """Forward a server-provided computer-microphone source choice."""

    return proxy_post(
        "/aec/usb-mic-leg",
        control_base=control_base,
        timeout=_AEC_BROKER_KICK_PROXY_TIMEOUT_SEC,
        body=json.dumps({"leg": leg}).encode(),
    )


def _start_firmware_update(
    *,
    control_base: str,
) -> tuple[int, bytes]:
    """Forward the mic firmware-update action to jasper-control."""
    return proxy_post(
        "/aec/firmware/update",
        control_base=control_base,
        timeout=5.0,
        body=b"{}",
    )


def _start_commission(
    *,
    control_base: str,
) -> tuple[int, bytes]:
    """Forward the chip-AEC re-measurement action to jasper-control."""
    return proxy_post(
        "/aec/commission",
        control_base=control_base,
        timeout=_AEC_BROKER_KICK_PROXY_TIMEOUT_SEC,
        body=b"{}",
    )


# ----------------------------------------------------------------------
# HTTP handler.
# ----------------------------------------------------------------------


def _make_handler(cfg: dict[str, Any]) -> type[BaseHTTPRequestHandler]:
    # The POST guard varies per route, so each body declares its own.
    def _get_index(handler: BaseHTTPRequestHandler) -> None:
        state = _load_state(cfg["state_path"])
        ctx = begin_request(handler)
        send_html_response(handler, _index_html(
            state, ctx["csrf_token"], status_msg=ctx["flash"],
        ))

    def _get_detection(handler: BaseHTTPRequestHandler) -> None:
        status, body = proxy_get(
            "/aec", control_base=cfg["control_base"], timeout=5.0,
        )
        send_proxy_json(handler, body, status=status)

    _GET_ROUTES = {"/": _get_index, "/detection.json": _get_detection}

    @header_guarded
    @json_body
    def _post_sensitivity(
        handler: BaseHTTPRequestHandler, body: dict[str, Any],
    ) -> None:
        value = body.get("value", "")
        try:
            value = float(value)
        except (TypeError, ValueError):
            send_proxy_json(
                handler,
                b'{"error":"value must be a number"}',
                status=400,
            )
            return
        if not 0.0 <= value <= 1.0:
            send_proxy_json(
                handler,
                b'{"error":"value must be between 0 and 1"}',
                status=400,
            )
            return
        log_event(
            logger,
            "wake.sensitivity",
            value=f"{value:.2f}",
            client=handler.address_string(),
        )
        status, resp = _apply_sensitivity(
            value, control_base=cfg["control_base"],
        )
        send_proxy_json(handler, resp, status=status)

    @header_guarded
    @json_body
    def _post_usb_mic(
        handler: BaseHTTPRequestHandler, body: dict[str, Any],
    ) -> None:
        enabled = body.get("enabled")
        if not isinstance(enabled, bool):
            send_proxy_json(
                handler,
                b'{"error":"enabled must be a boolean"}',
                status=400,
            )
            return
        log_event(
            logger,
            "wake.usb_mic",
            enabled=enabled,
            client=handler.address_string(),
        )
        status, resp = _apply_usb_mic(
            enabled,
            control_base=cfg["control_base"],
        )
        send_proxy_json(handler, resp, status=status)

    @header_guarded
    @json_body
    def _post_usb_mic_leg(
        handler: BaseHTTPRequestHandler, body: dict[str, Any],
    ) -> None:
        leg = body.get("leg")
        if not isinstance(leg, str) or not leg.strip():
            send_proxy_json(
                handler,
                b'{"error":"leg must be a non-empty string"}',
                status=400,
            )
            return
        leg = leg.strip()
        log_event(
            logger,
            "wake.usb_mic_leg",
            leg=leg,
            client=handler.address_string(),
        )
        status, resp = _apply_usb_mic_leg(
            leg,
            control_base=cfg["control_base"],
        )
        send_proxy_json(handler, resp, status=status)

    @header_guarded
    def _post_firmware_update(handler: BaseHTTPRequestHandler) -> None:
        status, body = _start_firmware_update(
            control_base=cfg["control_base"],
        )
        send_proxy_json(handler, body, status=status)

    @header_guarded
    def _post_commission(handler: BaseHTTPRequestHandler) -> None:
        log_event(logger, "wake.commission", client=handler.address_string())
        status, body = _start_commission(
            control_base=cfg["control_base"],
        )
        send_proxy_json(handler, body, status=status)

    @form_guarded
    def _post_save(
        handler: BaseHTTPRequestHandler, form: dict[str, str],
    ) -> None:
        key = (form.get("model") or "").strip()
        if not key:
            # A Custom model's radio renders disabled, so the browser posts none.
            send_see_other(handler, "./", flash="No model selected.")
            return
        try:
            picked = wake_models.select_wake_model(
                key, via="wizard", client=handler.address_string(),
                path=cfg["state_path"],
            )
        except wake_models.WakeModelRefused as e:
            send_see_other(handler, "./", flash=str(e))
            return
        except OSError as e:
            logger.exception("could not write wake-model env file")
            send_see_other(handler, "./", flash=f"Could not save: {e}")
            return
        clause = RESTART_CLAUSE[restart_voice_daemon().outcome]
        extra = f" (sensitivity {picked.threshold})" if picked.threshold else ""
        send_see_other(
            handler, "./",
            flash=f"Saved {picked.entry.label}{extra}.{clause}",
        )

    _POST_ROUTES = {
        "/sensitivity": _post_sensitivity,
        "/usb-mic": _post_usb_mic,
        "/usb-mic-leg": _post_usb_mic_leg,
        "/firmware/update": _post_firmware_update,
        "/commission": _post_commission,
        "/save": _post_save,
    }

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *args: Any) -> None:  # noqa: A003
            logger.info("%s - %s", self.address_string(), fmt % args)

        def _read_json(self) -> dict[str, Any] | None:
            """The adapter `@json_body` calls: the parsed body, or None
            after answering the client the same 400 the route bodies used
            to send by hand."""
            body, err = read_json_body(self, max_bytes=_JSON_BODY_LIMIT)
            if err is not None:
                send_proxy_json(
                    self, json.dumps({"error": err}).encode(), status=400,
                )
                return None
            return body

        def do_GET(self) -> None:  # noqa: N802
            dispatch_get(self, _GET_ROUTES)

        def do_POST(self) -> None:  # noqa: N802
            dispatch_post(self, _POST_ROUTES, guard="per-body")

    return Handler


# ----------------------------------------------------------------------
# Entry points.
# ----------------------------------------------------------------------


def make_server(
    target,
    *,
    state_path: str = WAKE_MODEL_ENV_PATH,
    control_base: str = DEFAULT_CONTROL_BASE,
) -> ThreadingHTTPServer:
    cfg = {"state_path": state_path, "control_base": control_base}
    return systemd.make_http_server(target, _make_handler(cfg))
