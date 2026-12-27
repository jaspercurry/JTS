# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""/speaker/ — the name shown in the AirPlay, Spotify Connect, Bluetooth and USB
Audio pickers.

Separate from ``JASPER_HOSTNAME``: renaming the speaker does not change the address
used to reach it.
"""

from __future__ import annotations

import asyncio
import functools
import html
import logging
import os
import re
from collections.abc import Mapping
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from typing import Any

from ..identity.speaker_name import (
    DEFAULT_SPEAKER_NAME,
    MAX_SPEAKER_NAME_CHARS,
    SpeakerNameError,
    read_state,
    validate_name,
    validate_room,
    write_state,
)
from jasper.bluetooth import adapter as bluetooth_adapter
from jasper.control.service_restart import RestartOutcome, restart_voice_daemon
from jasper.platform.atomic_io import atomic_write_text
from jasper.platform.env_load import SPEAKER_NAME_ENV_PATH
from ..identity.reader import resolve_hostname
from jasper.platform.restart_broker import manage_units
from jasper.identity import control_advert
from jasper.platform.log_event import log_event
from ..identity.speaker_name_discovery import NameConflict, find_name_conflicts
from jasper.local_sources.source_intent import kick_source_reconcile
from ._common import (
    Flash,
    Refused,
    WizardHandler,
    begin_request,
    csrf_field_html,
    form_guarded,
    saving,
    send_html_response,
)
from .chrome import canonical_page
from jasper.platform.service_units import (
    FANIN_SERVICE,
    LIBRESPOT_SERVICE,
    SHAIRPORT_SYNC_SERVICE,
    USBGADGET_SERVICE,
    read_unit_states,
    unit_active as _unit_state_active,
)

logger = logging.getLogger(__name__)


def _unit_active(unit: str) -> bool:
    """Whether systemd currently reports ``unit`` active, read fresh. An unavailable
    probe is logged, so a skipped USB-gadget rebuild leaves evidence."""
    states = read_unit_states((unit,), timeout=5.0)
    if states is None:
        log_event(
            logger,
            "speaker_setup.unit_state_unreadable",
            unit=unit,
            level=logging.WARNING,
        )
        return False
    return _unit_state_active(states.get(unit))


BLUEZ_MAIN_CONF = "/etc/bluetooth/main.conf"

RESTART_UNITS = ["jasper-control.service", "jasper-mux.service"]

# Optional household sources. A plain `restart` starts an inactive unit even when it
# is disabled, so these get the active-only `try-restart`.
SOURCE_TRY_RESTART_UNITS = [
    LIBRESPOT_SERVICE,
    SHAIRPORT_SYNC_SERVICE,
    "bluealsa.service",
    "bluealsa-aplay.service",
    "bt-agent.service",
]

# 33.64 s is the worst FULL RESTART (Stopping -> Finished) measured for
# jasper-usbgadget.service alone. Every blocking restart here shares this bound.
_BLOCKING_RESTART_TIMEOUT_SEC = 60.0


def _restart_units(
    units: list[str],
    *,
    verb: str = "restart",
    no_block: bool = True,
    timeout: float = 5.0,
) -> bool:
    resp = manage_units(
        *units,
        verb=verb,
        reason="speaker rename",
        no_block=no_block,
        timeout=timeout,
    )
    ok = bool(resp.get("ok"))
    if not ok:
        log_event(
            logger,
            "speaker_name.restart_failed",
            verb=verb,
            units=",".join(units),
            detail=str(resp.get("error") or f"rc={resp.get('rc')}"),
            level=logging.WARNING,
        )
    return ok


def _write_bluez_main_conf_name(name: str, path: str = BLUEZ_MAIN_CONF) -> None:
    conf = Path(path)
    try:
        original = conf.read_text(encoding="utf-8")
    except FileNotFoundError:
        log_event(
            logger, "speaker_name.bluez_conf_missing", path=path, level=logging.WARNING
        )
        return
    except (OSError, UnicodeError) as e:
        log_event(
            logger,
            "speaker_name.bluez_conf",
            path=path,
            result="failed",
            operation="read",
            error=e,
            level=logging.WARNING,
        )
        return

    replacement = f"Name = {name}"
    updated, count = re.subn(
        r"(?m)^#?\s*Name\s*=.*$",
        replacement,
        original,
        count=1,
    )
    if count == 0:
        updated = original.rstrip() + "\n" + replacement + "\n"
    if updated == original:
        return

    try:
        atomic_write_text(
            conf,
            updated,
            mode=0o644,
        )
    except (OSError, UnicodeError) as e:
        log_event(
            logger,
            "speaker_name.bluez_conf",
            path=path,
            result="failed",
            operation="write",
            error=e,
            level=logging.WARNING,
        )
        return
    log_event(logger, "speaker_name.bluez_conf", path=path, result="ok")


def _format_conflicts(conflicts: list[NameConflict]) -> str:
    if not conflicts:
        return ""
    first = conflicts[0]
    if len(conflicts) == 1:
        return (
            f'"{first.name}" is already in use on {first.protocol}. '
            "Choose a different speaker name."
        )
    protocols = ", ".join(sorted({c.protocol for c in conflicts}))
    return (
        f"That name is already in use ({protocols}). Choose a different speaker name."
    )


def _find_conflicts(name: str) -> list[NameConflict]:
    try:
        return asyncio.run(find_name_conflicts(name))
    except Exception as e:  # noqa: BLE001
        log_event(
            logger,
            "speaker_name.duplicate_check_failed",
            error=e,
            level=logging.WARNING,
        )
        return []


def _refresh_gadget_consumers_after_rebuild() -> bool:
    """Rebuild the USB gadget for a new name, then refresh the consumers a real
    rebuild leaves stale.

    The gadget owns the host-visible device strings (product = speaker name). Its
    audio label can land one restart later, where the module index does not yet name
    the override (first enable, first boot after a kernel update); jasper-doctor's
    `usbsink name` check warns for that window (#2176).

    jasper-usbgadget-converge does not see a changed string: the token it reconciles
    on covers the composition only. So this path does the rebuild for a rename, and
    owes the converger's post-rebuild refresh: a real rebuild destroys and recreates
    the UAC2Gadget ALSA card, and jasper-fanin/jasper-usbmic hold the stale handle
    until bounced.

    Active state is read here, not from an earlier snapshot: the blocking restarts
    before this can take up to ~120 s.

    False only when a rebuild was attempted and failed.
    """
    if not _unit_active(USBGADGET_SERVICE):
        return True
    # Blocking: the rebuild must be finished, not merely accepted by systemd, before
    # the consumers below may be touched.
    gadget_restarted = _restart_units(
        [USBGADGET_SERVICE],
        no_block=False,
        timeout=_BLOCKING_RESTART_TIMEOUT_SEC,
    )
    if not gadget_restarted:
        return False
    # Same order as jasper-usbgadget-converge's refresh: fan-in before usbmic. Best
    # effort: a failure is logged and does not change this function's return.
    _restart_units(
        [FANIN_SERVICE],
        verb="try-restart",
        no_block=False,
        timeout=_BLOCKING_RESTART_TIMEOUT_SEC,
    )
    _restart_units(
        ["jasper-usbmic.service"],
        verb="try-restart",
        no_block=False,
        timeout=_BLOCKING_RESTART_TIMEOUT_SEC,
    )
    return True


def _refresh_advert(name: str) -> None:
    """Publish the saved name and room to the other speakers. Best effort."""
    try:
        ok = control_advert.render_control_advert(name)
        log_event(
            logger,
            "speaker_name.avahi",
            name=repr(name),
            result="ok" if ok else "soft_fail",
        )
    except Exception as e:  # noqa: BLE001
        log_event(
            logger,
            "speaker_name.avahi",
            name=repr(name),
            result="failed",
            error=e,
            level=logging.WARNING,
        )


def _apply_name(name: str) -> bool:
    _write_bluez_main_conf_name(name)
    bluetooth_alias_applied = False
    try:
        asyncio.run(bluetooth_adapter.set_alias(name))
        bluetooth_alias_applied = True
        log_event(logger, "speaker_name.bluetooth_alias", name=repr(name), result="ok")
    except Exception as e:  # noqa: BLE001
        log_event(
            logger,
            "speaker_name.bluetooth_alias",
            name=repr(name),
            result="failed",
            error=e,
            level=logging.WARNING,
        )

    _refresh_advert(name)
    log_event(
        logger,
        "speaker_name.restart",
        units=",".join(RESTART_UNITS),
        try_restart_units=",".join(SOURCE_TRY_RESTART_UNITS),
    )
    # A successful D-Bus alias update needs no bluetoothd restart. If it failed,
    # reload the persisted main.conf first and WAIT: a later source pass must be the
    # final Bluetooth lifecycle mutation.
    if not bluetooth_alias_applied:
        _restart_units(
            ["bluetooth.service"],
            no_block=False,
            timeout=_BLOCKING_RESTART_TIMEOUT_SEC,
        )

    # Refresh the active source advertisements.
    _restart_units(
        SOURCE_TRY_RESTART_UNITS,
        verb="try-restart",
        no_block=False,
        timeout=_BLOCKING_RESTART_TIMEOUT_SEC,
    )
    # Then re-assert canonical source state, so inactive/Off sources stay Off and a
    # restarted Bluetooth control plane cannot leave desired-On dependents down.
    # Twice: a start can join a source oneshot that was already activating before the
    # refresh. The first bounded call drains that one; the second pass began after the
    # Bluetooth mutations above.
    source_result: Mapping[str, Any] = {"ok": False, "error": "not run"}
    for _ in range(2):
        source_result = kick_source_reconcile(reason="speaker rename")
    if not source_result.get("ok"):
        log_event(
            logger,
            "speaker_name.source_reconcile_failed",
            detail=str(source_result.get("error") or source_result),
            level=logging.WARNING,
        )

    gadget_ok = _refresh_gadget_consumers_after_rebuild()

    voice = restart_voice_daemon().outcome
    # Last, and apart from the sources: jasper-control holds the restart broker, which
    # handles its own restart only for the plain non-blocking verb.
    core_ok = _restart_units(RESTART_UNITS)
    return (
        bool(source_result.get("ok"))
        and gadget_ok
        and core_ok
        and voice is not RestartOutcome.REFUSED
    )


def _index_html(
    *,
    saved_name: str,
    current_name: str,
    current_room: str,
    hostname: str,
    csrf_token: str,
    status_msg: str = "",
) -> bytes:
    saved_attr = html.escape(saved_name, quote=True)
    value = html.escape(current_name, quote=True)
    room_value = html.escape(current_room, quote=True)
    default_text = html.escape(DEFAULT_SPEAKER_NAME)
    host_text = html.escape(hostname)
    body = f"""  <p class="form-hint">Change the name shown in AirPlay, Spotify Connect,
  Bluetooth, and USB Audio. The address stays <code>{host_text}</code>.</p>

  <form method="post" action="./save" id="speaker-name-form"
        data-saved="{saved_attr}">
    {csrf_field_html(csrf_token)}
    <div class="field">
      <label for="speaker-name">Speaker name</label>
      <input id="speaker-name" type="text" name="name" value="{value}"
             maxlength="{MAX_SPEAKER_NAME_CHARS}"
             autocomplete="off" autocapitalize="words" spellcheck="false">
      <p class="form-hint">Default: {default_text}. Use {MAX_SPEAKER_NAME_CHARS}
      characters or fewer.</p>
    </div>
    <div class="field">
      <label for="speaker-room">Room (optional)</label>
      <input id="speaker-room" type="text" name="room" value="{room_value}"
             maxlength="{MAX_SPEAKER_NAME_CHARS}"
             autocomplete="off" autocapitalize="words" spellcheck="false">
      <p class="form-hint">Which room this speaker is in, e.g. Kitchen.
      Leave blank to clear.</p>
    </div>
    <div class="form-actions">
      <button type="submit" class="btn btn--primary" data-busy-label="Saving…">Save</button>
    </div>
  </form>"""
    return canonical_page(
        "Speaker name", body, csrf_token=csrf_token, status_msg=status_msg,
        back_href="/", module="/assets/speaker/js/main.js",
    )


def _make_handler(overrides: Mapping[str, Any] | None = None) -> type[WizardHandler]:
    cfg = {
        "state_path": os.environ.get("JASPER_SPEAKER_NAME_FILE", SPEAKER_NAME_ENV_PATH),
        **(overrides or {}),
    }

    def _get_index(handler: BaseHTTPRequestHandler) -> None:
        ctx = begin_request(handler)
        state = read_state(cfg["state_path"])
        send_html_response(
            handler,
            _index_html(
                saved_name=state.name,
                current_name=state.name,
                current_room=state.room,
                hostname=resolve_hostname(),
                csrf_token=ctx["csrf_token"],
                status_msg=ctx["flash"],
            ),
        )

    @form_guarded
    def _post_save(_handler: BaseHTTPRequestHandler, form: dict[str, str]) -> Flash:
        state = read_state(cfg["state_path"])
        current = state.name
        name = form.get("name", "")
        room = form.get("room", "")
        page = functools.partial(
            _index_html,
            saved_name=current,
            current_name=name,
            current_room=room,
            hostname=resolve_hostname(),
        )

        try:
            requested = validate_name(name)
            # Room is optional; "" is a valid "unset" answer, not an error.
            requested_room = validate_room(room)
        except SpeakerNameError as e:
            raise Refused(str(e), render=page) from e

        if requested == current and requested_room == state.room:
            return Flash(
                "Nothing to save. If a device still shows an old name, open the "
                "Status page and press Reboot speaker.", "info",
            )

        # Two speakers can be in one room, so a room has no conflict check. No
        # renderer shows it, so nothing restarts below.
        if requested != current:
            conflicts = _find_conflicts(requested)
            if conflicts:
                log_event(
                    logger,
                    "speaker_name.conflict",
                    requested=repr(requested),
                    conflicts=",".join(
                        f"{c.protocol}:{c.detail}" for c in conflicts
                    ),
                )
                raise Refused(_format_conflicts(conflicts), render=page)

        with saving(render=page):
            saved = write_state(
                requested,
                requested_room,
                path=cfg["state_path"],
                mode=0o644,
            )

        log_event(
            logger,
            "speaker_name.save",
            previous=repr(current),
            requested=repr(requested),
            saved=repr(saved),
            room=repr(requested_room),
        )
        if saved == current:
            _refresh_advert(saved)
            return Flash("Saved the room.")
        if not _apply_name(saved):
            return Flash(
                f'Saved the name "{saved}", but some services could '
                "not restart. Open the Status page and press Reboot speaker.",
                "danger",
            )
        return Flash(f'Saved. Speaker renamed to "{saved}". Services restarting.')

    _GET_ROUTES = {"/": _get_index}
    _POST_ROUTES = {"/save": _post_save}

    class Handler(WizardHandler):
        get_routes = _GET_ROUTES
        post_routes = _POST_ROUTES
        post_guard = "per-body"

    return Handler
