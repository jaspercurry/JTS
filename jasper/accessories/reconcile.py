# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Runtime reconciler for optional accessory-backed mic sources.

Accessory profiles declare what extra pipeline they can add. This module owns
the runtime decision: if BlueZ says an adapter-backed remote profile is paired,
publish the matching ``JASPER_MANUAL_MIC_SOURCES`` entry; otherwise publish
none. That keeps rare hardware from imposing resident cost on every speaker.

Adapters run as tasks inside the always-on ``jasper-input`` process
(ADR-0225), which reads this module's adapter plan at startup and runs exactly
the adapters it names. The plan leads the armed file voice reads: a source is
armed only once the restarted host reports its adapter up, and leaves the
armed file before its adapter stops (ADR-0372). This module's only systemd
action for the mic half is to ``try-restart`` that host when the plan changes,
or when the install asks (``--restart-hosts``) so the host loads new code —
never enable, disable or stop it, which would take the HID button bridge
(volume, push-to-talk) down with it.

Where wake detection runs, it owns the *accessory* fact alone: the voice-input
gate marker is the AND of "no local mic" and "no accessory mic", so moving this
half hands the decision to that marker's single writer, ``jasper-aec-reconcile``
(see ``refresh_voice_input``). Where wake detection does not run, no such owner
is installed and the remote is the only microphone, so this reconciler runs
``jasper-voice`` itself — see ``voice_follows_accessory_mic``.
"""
from __future__ import annotations

import argparse
import asyncio
import logging
import subprocess
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from jasper.bluetooth.accessory_request import (
    DEFAULT_RECONCILE_REQUEST_FILE,
    claim_reconcile_request,
)
from jasper.platform.atomic_io import atomic_write_text
from jasper.identity.install_profile import (
    install_profile_supports_wake_detection,
    read_install_profile,
)
from jasper.local_sources.markers import local_sources_allowed
from jasper.platform.log_event import log_event
from jasper.local_sources.music_sources import Source
from jasper.platform.service_units import (
    AEC_RECONCILE_SERVICE,
    JASPER_VOICE_SERVICE,
    SYSTEMCTL_TIMEOUT_SEC,
    run_systemctl as _systemctl,
    show_blocks,
)
from jasper.local_sources.source_intent import source_intent_enabled
from jasper.platform.systemd_probe import unit_state

from . import status as accessory_status
from ._dbus import variant_value
from .mic_env import (
    ADAPTER_PLAN_HEADER,
    DEFAULT_ACCESSORY_MIC_ENV_FILE,
    adapter_plan_path,
    parse_manual_mic_sources,
    render_manual_mic_env,
)
from .registry import adapter_mic_profiles, lookup_by_name
from jasper.platform.logging_setup import configure_logging

logger = logging.getLogger(__name__)

BLUEZ_BUS = "org.bluez"
DEVICE_IFACE = "org.bluez.Device1"
VOICE_UNIT = JASPER_VOICE_SERVICE
# Owns the voice-input gate marker and the voice start/park decision where wake
# detection runs. See refresh_voice_input.
VOICE_INPUT_GATE_UNIT = AEC_RECONCILE_SERVICE
BLUEZ_DISCOVERY_TIMEOUT_SEC = 5.0
# One try-restart, then one active-state probe of the result.
_ADAPTER_SYSTEMCTL_CALLS = 2
_ADAPTER_TIMEOUT_BUDGET_SEC = (
    _ADAPTER_SYSTEMCTL_CALLS * SYSTEMCTL_TIMEOUT_SEC
)
# One state probe, then exactly one verb. See refresh_voice_input and
# converge_voice_unit.
_VOICE_REFRESH_SYSTEMCTL_CALLS = 2
_VOICE_REFRESH_TIMEOUT_BUDGET_SEC = (
    _VOICE_REFRESH_SYSTEMCTL_CALLS * SYSTEMCTL_TIMEOUT_SEC
)
# A host restart returns once the process exists; its adapter still has to import
# and ask BlueZ before a source may be armed. Unmeasured on a Pi Zero 2 W.
_ADAPTER_VERIFY_TIMEOUT_SEC = 10.0
_ADAPTER_VERIFY_POLL_SEC = 0.25
_OWNER_OPERATION_TIMEOUT_BUDGET_SEC = (
    BLUEZ_DISCOVERY_TIMEOUT_SEC
    + _ADAPTER_TIMEOUT_BUDGET_SEC
    + _ADAPTER_VERIFY_TIMEOUT_SEC
    + _VOICE_REFRESH_TIMEOUT_BUDGET_SEC
)


class AccessoryReconcileError(RuntimeError):
    """Accessory state could not converge."""


class BluetoothSourceIntentError(AccessoryReconcileError):
    """Bluetooth intent was unreadable, so the accessory sources were withdrawn."""


class AdapterHostRefreshError(AccessoryReconcileError):
    """An adapter host did not accept the refresh that applies the new plan."""


@dataclass(frozen=True)
class AccessoryMicPlan:

    sources: Mapping[str, str]
    active_profiles: tuple[str, ...]


def _is_truthy(value) -> bool:
    return bool(variant_value(value))


def adapter_mic_hosts() -> tuple[str, ...]:
    """Every process that must re-read the published sources."""

    return tuple(sorted({
        str(profile.mic.adapter_host_service)
        for profile in adapter_mic_profiles()
    }))


def _device_name(props: Mapping[str, object]) -> str:
    for key in ("Alias", "Name"):
        value = variant_value(props.get(key))
        if value:
            return str(value)
    return ""


def plan_from_bluez_objects(
    managed: Mapping[str, Mapping[str, Mapping[str, object]]],
) -> AccessoryMicPlan:
    """The manual mic sources implied by BlueZ devices.

    Only a PAIRED record for a matching advertised name counts; a nearby scan
    result does not open a voice mic source.
    """

    sources: dict[str, str] = {}
    active_profiles: set[str] = set()
    for ifaces in managed.values():
        props = ifaces.get(DEVICE_IFACE)
        if not props or not _is_truthy(props.get("Paired")):
            continue
        profile = lookup_by_name(_device_name(props))
        if profile is None or profile.mic.status != "adapter":
            continue
        source_id = profile.mic.capture_profile_id
        device = profile.mic.device
        host = profile.mic.adapter_host_service
        if not source_id or not device or not host:
            continue
        sources[source_id] = device
        active_profiles.add(profile.id)
    return AccessoryMicPlan(
        sources=dict(sorted(sources.items())),
        active_profiles=tuple(sorted(active_profiles)),
    )


def write_manual_mic_env(
    sources: Mapping[str, str],
    *,
    path: str = DEFAULT_ACCESSORY_MIC_ENV_FILE,
    header: str = "",
) -> bool:
    """Returns True when on-disk state changed."""

    target = Path(path)
    body = render_manual_mic_env(sources, header=header)
    if not body:
        try:
            existing_body = target.read_text(encoding="utf-8")
        except FileNotFoundError:
            return False
        if existing_body == "":
            return False
        target.unlink()
        return True
    current: str | None
    try:
        current = target.read_text(encoding="utf-8")
    except FileNotFoundError:
        current = None
    if current == body:
        return False
    atomic_write_text(path, body, mode=0o644)
    return True


def _publish(sources: Mapping[str, str], path: str, *, header: str = "") -> bool:
    """``write_manual_mic_env``; a failed write fails the pass."""
    try:
        return write_manual_mic_env(sources, path=path, header=header)
    except OSError as exc:
        raise AccessoryReconcileError(
            f"could not publish accessory mic sources: {exc}"
        ) from exc


def _body(path: str) -> str:
    """A published file's body, "" when there is none. A failed read fails the
    pass."""
    try:
        return Path(path).read_text(encoding="utf-8", errors="replace")
    except FileNotFoundError:
        return ""
    except OSError as exc:
        raise AccessoryReconcileError(f"could not read {path}: {exc}") from exc


async def _verify_adapters(sources: Sequence[str]) -> tuple[str, ...]:
    """Wait, bounded, for each source's adapter to report a BlueZ answer, the
    remote connected or asleep. That is the readiness check a source passes before
    it is armed (ADR-0372). Returns failure lines."""
    deadline = time.monotonic() + _ADAPTER_VERIFY_TIMEOUT_SEC
    while True:
        snap = accessory_status.snapshot()
        unverified = {
            source: why for source in sources
            if (why := accessory_status.mic_not_ready_reason(
                source, snap, armed=False,
            )) != accessory_status.MIC_NOT_READY_NOT_ARMED
        }
        if not unverified:
            return ()
        if time.monotonic() >= deadline:
            return tuple(
                f"{source}: adapter not verified ({why})"
                for source, why in sorted(unverified.items())
            )
        await asyncio.sleep(_ADAPTER_VERIFY_POLL_SEC)


Systemctl = Callable[[Sequence[str]], subprocess.CompletedProcess]


def _invoke_systemctl(
    args: Sequence[str],
    *,
    systemctl: Systemctl,
) -> subprocess.CompletedProcess:
    result = systemctl(args)
    if result.returncode != 0:
        log_event(
            logger,
            "accessory_mic.systemctl_failed",
            command="systemctl " + " ".join(args),
            returncode=result.returncode,
            level=logging.WARNING,
        )
    return result


def _result_detail(result: subprocess.CompletedProcess) -> str:
    return str(
        getattr(result, "stderr", "")
        or getattr(result, "stdout", "")
        or f"rc={result.returncode}"
    ).strip()


def _unit_command_failure(
    unit: str,
    command: Sequence[str],
    *,
    systemctl: Systemctl,
) -> str | None:
    """The failure line, or None."""

    try:
        result = _invoke_systemctl(command, systemctl=systemctl)
    except (
        OSError,
        RuntimeError,
        TimeoutError,
        subprocess.SubprocessError,
    ) as exc:
        return f"{unit}: systemctl {' '.join(command)} raised {exc}"
    if result.returncode != 0:
        return (
            f"{unit}: systemctl {' '.join(command)} failed: "
            f"{_result_detail(result)}"
        )
    return None


def refresh_adapter_hosts(
    hosts: Sequence[str],
    *,
    restart: bool,
    require_active: bool,
    systemctl: Systemctl = _systemctl,
) -> tuple[str, ...]:
    """Restart the adapter hosts when asked, then check that they run. Returns
    failure lines.

    ``try-restart`` only, never enable/disable/stop: the host is the always-on HID
    bridge, and stopping it for an unpaired accessory would take volume and
    push-to-talk with it.

    ``require_active`` runs on every pass, changed set or not: ``try-restart``
    succeeds against a stopped or ``failed`` host, while voice, ``/state`` and the
    doctor keep reporting the microphone the published file names. The restart is
    blocking, not ``--no-block``, so the probe observes the restart it asked for.
    """

    failures: list[str] = []
    for host in hosts:
        if restart:
            failure = _unit_command_failure(
                host, ("try-restart", host), systemctl=systemctl,
            )
            if failure is not None:
                failures.append(failure)
                continue
        if require_active and not _unit_active(host):
            failures.append(f"{host}: expected is-active=active")
    return tuple(failures)


def _gate_owner_state(*, systemctl: Systemctl) -> str:
    """``enabled`` / ``parked`` / ``absent`` / ``masked`` for the gate owner. Only
    ``enabled`` may be started; the others are separate because each one sends an
    operator somewhere different.

    * **absent**: ``LoadState=not-found``, as on a streambox install.
    * **masked**: a deliberate operator act; the remedy is ``systemctl unmask``,
      not the installer.
    * **parked**: installed but not enabled, which a full speaker converted to a
      streambox leaves behind. ``systemctl start`` on such a unit *succeeds*, so
      never start one: its pass runs ``systemctl enable jasper-voice.service``, and
      a box whose voice follows the accessory mic owns that unit with start/stop
      only (ADR-0217).

    Any unexpected failure answers ``absent``: we do not start anything.
    """
    try:
        result = systemctl(
            ("show", VOICE_INPUT_GATE_UNIT,
             "--property=LoadState", "--property=UnitFileState"),
        )
    except (OSError, RuntimeError, TimeoutError, subprocess.SubprocessError):
        return "absent"
    if result.returncode != 0:
        return "absent"
    properties = {
        key.strip(): value.strip().lower()
        for block in show_blocks(result.stdout or "")
        for key, value in block.items()
    }
    load_state = properties.get("LoadState")
    if load_state == "masked":
        return "masked"
    if load_state != "loaded":
        return "absent"
    if properties.get("UnitFileState") in ("enabled", "enabled-runtime"):
        return "enabled"
    return "parked"


def refresh_voice_input(*, systemctl: Systemctl = _systemctl) -> str:
    """Converge jasper-voice after the accessory half of the voice-input gate moved.

    A voice restart is not enough: with no local microphone the unit is gated off
    by ``ConditionPathExists=!/var/lib/jasper/voice-input-absent``, so a freshly
    paired remote would never be read (issue #2205).

    **The gate owner is enabled** → start it. It is the marker's single writer and
    re-derives "is there usable voice input?" across BOTH halves. ``--no-block``
    because the owner may restart outputd and the AEC bridge, and this oneshot is
    ordered ``Before=jasper-voice.service``: it must queue the work, not wait on
    it.

    **Otherwise** → ``try-restart`` jasper-voice, so a running daemon picks up the
    new source and a parked one is never started by us. Measured on jts4: it
    returns rc=0 and does nothing against a loaded-``inactive`` unit and a
    ``failed`` one.

    At most two ``systemctl`` calls on every path, which the unit's
    ``TimeoutStartSec`` relies on. Returns the action taken, for the log line.
    """
    owner = _gate_owner_state(systemctl=systemctl)
    if owner == "enabled":
        started = _invoke_systemctl(
            ("--no-block", "start", VOICE_INPUT_GATE_UNIT),
            systemctl=systemctl,
        )
        return "gate_reconcile" if started.returncode == 0 else "none"
    log_event(
        logger,
        "accessory_mic.gate_owner_unavailable",
        unit=VOICE_INPUT_GATE_UNIT,
        state=owner,
    )
    restarted = _invoke_systemctl(
        ("--no-block", "try-restart", VOICE_UNIT),
        systemctl=systemctl,
    )
    return "voice_try_restart" if restarted.returncode == 0 else "none"


def voice_follows_accessory_mic() -> bool:
    """True exactly when the install profile lacks wake detection: the paired
    remote is then the only microphone, and this reconciler owns
    ``jasper-voice.service`` outright. See ADR-0217.

    An unreadable install role answers False: the gate-owner path never starts a
    stopped voice daemon.
    """

    try:
        profile = read_install_profile()
    except (OSError, RuntimeError, ValueError) as exc:
        log_event(
            logger,
            "accessory_mic.role_probe_failed",
            error=str(exc),
            level=logging.WARNING,
        )
        return False
    return not install_profile_supports_wake_detection(profile)


def _unit_active(unit: str) -> bool:
    try:
        result = unit_state("is-active", unit, timeout=SYSTEMCTL_TIMEOUT_SEC)
    except (OSError, RuntimeError, TimeoutError, subprocess.SubprocessError):
        return False
    return result.rc == 0 and result.word == "active"


def converge_voice_unit(
    *,
    wanted: bool,
    env_changed: bool,
    systemctl: Systemctl = _systemctl,
) -> tuple[str, tuple[str, ...]]:
    """Run jasper-voice for exactly as long as an accessory mic is published.

    Start and stop only, never enable or disable: re-arming ``WantedBy`` here
    would make a box that boots with no remote paired start a voice daemon with no
    microphone. ``restart`` only when the sources changed under a live daemon,
    which reads them at startup.

    Returns the action taken plus any systemctl failures.
    """

    action: str
    command: tuple[str, ...]
    if not wanted:
        action, command = "stop", ("stop", VOICE_UNIT)
    elif env_changed and _unit_active(VOICE_UNIT):
        action, command = "restart", ("--no-block", "restart", VOICE_UNIT)
    else:
        action, command = "start", ("--no-block", "start", VOICE_UNIT)

    failure = _unit_command_failure(VOICE_UNIT, command, systemctl=systemctl)
    if failure is not None:
        return "none", (failure,)
    return action, ()


async def bluez_managed_objects() -> Mapping[str, Mapping[str, Mapping[str, object]]]:
    from dbus_next import BusType  # type: ignore
    from dbus_next.aio import MessageBus  # type: ignore

    bus = MessageBus(bus_type=BusType.SYSTEM)
    try:
        await bus.connect()
        intro = await bus.introspect(BLUEZ_BUS, "/")
        om = bus.get_proxy_object(
            BLUEZ_BUS, "/", intro,
        ).get_interface("org.freedesktop.DBus.ObjectManager")
        return await om.call_get_managed_objects()
    finally:
        bus.disconnect()


async def reconcile_once(
    *,
    env_file: str = DEFAULT_ACCESSORY_MIC_ENV_FILE,
    systemctl: Systemctl = _systemctl,
    reason: str = "manual",
    restart_hosts: bool = False,
) -> AccessoryMicPlan:
    intent_error: BluetoothSourceIntentError | None = None
    try:
        bluetooth_enabled = source_intent_enabled(Source.BLUETOOTH)
    except RuntimeError as exc:
        # An explicit malformed value must never fall back to Bluetooth's
        # shipped-on default: withdraw every source, then fail the oneshot so the
        # operator sees it.
        bluetooth_enabled = False
        intent_error = BluetoothSourceIntentError(
            f"cannot read Bluetooth source intent: {exc}"
        )

    role_allowed = bluetooth_enabled and local_sources_allowed()[0]
    if role_allowed:
        try:
            managed = await asyncio.wait_for(
                bluez_managed_objects(),
                timeout=BLUEZ_DISCOVERY_TIMEOUT_SEC,
            )
        except TimeoutError as exc:
            log_event(
                logger,
                "accessory_mic.bluez_discovery_failed",
                reason=reason,
                error="timeout",
                timeout_sec=BLUEZ_DISCOVERY_TIMEOUT_SEC,
                level=logging.ERROR,
            )
            raise AccessoryReconcileError(
                "BlueZ accessory discovery timed out after "
                f"{BLUEZ_DISCOVERY_TIMEOUT_SEC:g}s"
            ) from exc
        plan = plan_from_bluez_objects(managed)
    else:
        # Bluetooth Off and role parking win even when BlueZ still has paired
        # records. BlueZ may be powered down, so do not query D-Bus.
        plan = AccessoryMicPlan(sources={}, active_profiles=())

    # Withdraw, instruct the host, then arm (ADR-0372): a source stays armed only
    # while its adapter runs untouched. A failed read or write fails the pass: a
    # failed unlink under Bluetooth Off would leave the adapter streaming behind a
    # green oneshot.
    plan_file = adapter_plan_path(env_file)
    armed_body = _body(env_file)
    host_changed = restart_hosts or render_manual_mic_env(
        plan.sources, header=ADAPTER_PLAN_HEADER,
    ) != _body(plan_file)
    try:
        armed_before = () if host_changed else parse_manual_mic_sources(armed_body)
    except ValueError:  # corrupt: arms nothing, and this pass rewrites it
        armed_before = ()
    armed = {
        source: device for source, device in plan.sources.items()
        if source in armed_before
    }
    _publish(armed, env_file)
    _publish(plan.sources, plan_file, header=ADAPTER_PLAN_HEADER)
    hosts = adapter_mic_hosts()
    adapter_failures = refresh_adapter_hosts(
        hosts,
        restart=host_changed,
        require_active=bool(plan.sources),
        systemctl=systemctl,
    )
    pending = sorted(plan.sources.keys() - armed.keys())
    if pending and not adapter_failures:
        adapter_failures += await _verify_adapters(pending)
        if not adapter_failures:
            armed = dict(plan.sources)
            _publish(armed, env_file)
    # Voice read the armed file when it last started, so only a pass that
    # leaves it different has anything for voice to converge on.
    env_changed = render_manual_mic_env(armed) != armed_body
    if voice_follows_accessory_mic():
        voice, voice_failures = converge_voice_unit(
            wanted=bool(armed),
            env_changed=env_changed,
            systemctl=systemctl,
        )
        adapter_failures += voice_failures
    else:
        voice = refresh_voice_input(systemctl=systemctl) if env_changed else "none"
    if intent_error is not None:
        log_event(
            logger,
            "accessory_mic.intent_invalid",
            reason=reason,
            action="parked",
            env_changed=int(env_changed),
            voice=voice,
            err=str(intent_error),
            level=logging.ERROR,
        )
    if adapter_failures:
        log_event(
            logger,
            "accessory_mic.host_refresh_failed",
            reason=reason,
            failures=" | ".join(adapter_failures),
            env_changed=int(env_changed),
            voice=voice,
            level=logging.ERROR,
        )
    if intent_error is not None:
        if adapter_failures:
            raise BluetoothSourceIntentError(
                f"{intent_error}; adapter host refresh failed: "
                + " | ".join(adapter_failures)
            )
        raise intent_error
    if adapter_failures:
        raise AdapterHostRefreshError(" | ".join(adapter_failures))
    log_event(
        logger,
        "accessory_mic.reconciled",
        reason=reason,
        bluetooth_intent="enabled" if bluetooth_enabled else "disabled",
        role_allowed=int(role_allowed),
        profiles=",".join(plan.active_profiles) or "(none)",
        sources=",".join(plan.sources) or "(none)",
        armed=",".join(sorted(armed)) or "(none)",
        hosts=",".join(hosts) or "(none)",
        host_restarted=int(host_changed),
        env_changed=int(env_changed),
        voice=voice,
    )
    return plan


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--env-file", default=DEFAULT_ACCESSORY_MIC_ENV_FILE)
    parser.add_argument("--reason", default="manual")
    parser.add_argument("--reason-file", default=DEFAULT_RECONCILE_REQUEST_FILE)
    parser.add_argument(
        "--restart-hosts", action="store_true",
        help="restart the adapter hosts even when the plan is unchanged, "
        "withdrawing their sources first (the install's new code)",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    from dbus_next.errors import DBusError  # type: ignore

    args = _parse_args(argv)
    configure_logging()
    # A claimed request names its own requester; the direct boot/install starts
    # carry no request file.
    reason = claim_reconcile_request(args.reason_file) or args.reason
    try:
        asyncio.run(reconcile_once(
            env_file=args.env_file, reason=reason,
            restart_hosts=args.restart_hosts,
        ))
        return 0
    except AccessoryReconcileError as exc:
        log_event(
            logger,
            "accessory_mic.reconcile_failed",
            reason=reason,
            err=str(exc),
            level=logging.ERROR,
        )
        return 1
    except (DBusError, OSError, RuntimeError, subprocess.SubprocessError) as exc:
        log_event(
            logger,
            "accessory_mic.reconcile_failed",
            reason=reason,
            err=str(exc),
            level=logging.WARNING,
        )
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
