# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Resolve and persist the USB combo; the reconciler owns daemon ordering."""

from __future__ import annotations

import logging
import os
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from jasper.fanin.coupling import switch_is_on
from jasper.route.settings import RuntimeEnvAction
from jasper.platform.env_file import env_value
from jasper.platform.env_load import FANIN_ENV_PATH
from jasper.route.fanin_env_actions import _apply_actions, _write_env_actions
from jasper.route.latency_mode import (
    DEFAULT_MODE, STATE_ENV_KEY, normalize_mode,
    read_requested_mode as read_usb_latency_mode,
)
from jasper.platform.log_event import log_event
from jasper.local_sources.music_sources import Source
from jasper.output.classify import current_usb_data_role
from jasper.platform.systemd_probe import unit_state

logger = logging.getLogger(__name__)

# The USB low-latency combo's feature flags; this module is their SINGLE writer.
# Off a combo box each is written the EXPLICIT off literal, NOT unset: an unset
# key lets a stale ``enabled`` in /etc/jasper/jasper.env, loaded BEFORE fanin.env,
# win.
USB_DIRECT_ENV_VAR = "JASPER_FANIN_USB_DIRECT"
HOST_CLOCK_ENV_VAR = "JASPER_FANIN_HOST_CLOCK"
USB_COMBO_ENABLED_VALUE = "enabled"
USB_COMBO_DISABLED_VALUE = "disabled"


def combo_is_armed(*, gadget_present: bool, usb_intent_enabled: bool) -> bool:
    """The combo arms iff BOTH the gadget stack is available AND the household
    turned USB audio on.

    Gadget availability alone is not SUFFICIENT: a peripheral overlay or an
    active management transport does not authorize audio on a shared-port Zero,
    and gating on the controller state alone would arm a split-brain combo.
    """
    return gadget_present and usb_intent_enabled


def combo_armed_from_env(env: str | Mapping[str, str]) -> bool:
    """The OBSERVED counterpart to ``combo_is_armed``'s INTENT: does this
    ``fanin.env`` content show the combo already armed?"""
    return switch_is_on(env_value(env, USB_DIRECT_ENV_VAR))


def usb_combo_actions(
    *, armed: bool, latency_mode: str = DEFAULT_MODE,
) -> tuple[RuntimeEnvAction, ...]:
    mode = normalize_mode(latency_mode)
    feature_value = USB_COMBO_ENABLED_VALUE if armed else USB_COMBO_DISABLED_VALUE
    return (
        RuntimeEnvAction("set", USB_DIRECT_ENV_VAR, feature_value),
        RuntimeEnvAction("set", HOST_CLOCK_ENV_VAR, feature_value),
        RuntimeEnvAction("set", STATE_ENV_KEY, mode),
        RuntimeEnvAction("unset", "JASPER_FANIN_RESAMPLER_CUSHION_DECAY"),
        RuntimeEnvAction("unset", "JASPER_FANIN_RESAMPLER_CUSHION_DECAY_FLOOR_FRAMES"),
    )


def read_usb_gadget_available() -> bool:
    """The shared resolver's gadget availability; a failed read is False."""

    try:
        return current_usb_data_role().gadget_available
    except (OSError, RuntimeError, ValueError) as exc:
        logger.debug("USB data-role read failed: %s", exc)
        return False


def _usbsink_lifecycle_ready() -> bool:
    """The derived USB lifecycle mirror: systemd's own ``is-enabled`` verdict, so
    a failed probe reads as not ready."""

    return unit_state("is-enabled", "jasper-usbsink.service", timeout=5.0).rc == 0


def usbsink_effectively_enabled() -> bool:
    """True iff USB Audio is authorized and its lifecycle mirror is ready.

    A desired-on USB source on a bonded follower remains persisted On but its
    direct fan-in lane stays disarmed until unparked. Desired-On with stale or
    failed derived enablement also stays disarmed rather than opening capture for
    an unadvertised UAC2 function. A malformed or unreadable intent raises
    visibly.
    """
    from jasper.local_sources.markers import local_sources_allowed  # lazy: test patch boundary (tests/test_fanin_coupling_auto.py)
    from jasper.local_sources.source_intent import source_intent_enabled  # lazy: test patch boundary (tests/test_fanin_coupling_auto.py)

    if not source_intent_enabled(Source.USBSINK):
        return False
    if not local_sources_allowed()[0]:
        return False
    return _usbsink_lifecycle_ready()


@dataclass(frozen=True)
class UsbComboResult:
    gadget_present: bool
    usb_intent_enabled: bool
    combo_armed: bool
    usb_latency_mode: str
    changed: bool
    intent_failure: str
    latency_failure: str
    write_error: str | None = None


def converge_usb_combo(
    *,
    reason: str,
    logger: logging.Logger,
    env_path: str | Path = FANIN_ENV_PATH,
    gadget_present: bool | None = None,
    usb_intent_enabled: bool | None = None,
) -> UsbComboResult:
    from jasper.route.ring_readiness import read_snapshot  # lazy: import cost; doctor uses the decision helpers without ring readers

    fanin_snapshot = read_snapshot(env_path)
    gadget = (
        read_usb_gadget_available() if gadget_present is None else gadget_present
    )
    usb_intent_failure = ""
    if usb_intent_enabled is None:
        try:
            usb_intent = usbsink_effectively_enabled()
        except (OSError, UnicodeError, ValueError, RuntimeError) as exc:
            # A previously armed fan-in process retains its DIRECT lane until this
            # owner writes + applies the explicit-off combo plan. So complete the
            # ordinary ordered write below, and only then return failure.
            usb_intent = False
            usb_intent_failure = f"USB source intent invalid or unreadable: {exc}"[:500]
            log_event(
                logger,
                "fanin.coupling_reconcile",
                result="auto_usb_intent_invalid",
                reason=reason,
                usb_intent_enabled=False,
                detail=usb_intent_failure,
                level=logging.ERROR,
            )
    else:
        usb_intent = usb_intent_enabled
    usb_latency_failure = ""
    try:
        latency_mode = read_usb_latency_mode()
    except (OSError, UnicodeError, ValueError) as exc:
        latency_mode = "high"
        usb_latency_failure = (
            f"USB latency preference invalid or unreadable: {exc}"[:500]
        )
        log_event(
            logger,
            "fanin.coupling_reconcile",
            result="auto_usb_latency_invalid",
            reason=reason,
            usb_latency_mode=latency_mode,
            detail=usb_latency_failure,
            level=logging.ERROR,
        )

    combo_armed = not usb_intent_failure and combo_is_armed(
        gadget_present=gadget, usb_intent_enabled=usb_intent
    )
    combo_actions = usb_combo_actions(armed=combo_armed, latency_mode=latency_mode)

    _, combo_changed = _apply_actions(fanin_snapshot.text, combo_actions)
    if combo_changed:
        try:
            _write_env_actions(fanin_snapshot.path, lambda _text: combo_actions)
        except OSError as e:
            log_event(
                logger,
                "fanin.coupling_reconcile",
                result="auto_usb_combo_write_failed",
                reason=reason,
                gadget_present=gadget,
                error=e,
                level=logging.ERROR,
            )
            return UsbComboResult(
                gadget_present=gadget,
                usb_intent_enabled=usb_intent,
                combo_armed=combo_armed,
                usb_latency_mode=latency_mode,
                changed=False,
                intent_failure=usb_intent_failure,
                latency_failure=usb_latency_failure,
                write_error=str(e),
            )
        # Keep the live env coherent for the ring convergence's own re-read.
        for a in combo_actions:
            if a.action == "set":
                os.environ[a.key] = a.value
            else:
                os.environ.pop(a.key, None)
        log_event(
            logger,
            "fanin.coupling_reconcile",
            result="auto_usb_combo_written",
            reason=reason,
            gadget_present=gadget,
            usb_intent_enabled=usb_intent,
            combo_armed=combo_armed,
            usb_latency_mode=latency_mode,
            keys=",".join(a.key for a in combo_actions),
        )

    return UsbComboResult(
        gadget_present=gadget,
        usb_intent_enabled=usb_intent,
        combo_armed=combo_armed,
        usb_latency_mode=latency_mode,
        changed=combo_changed,
        intent_failure=usb_intent_failure,
        latency_failure=usb_latency_failure,
    )
