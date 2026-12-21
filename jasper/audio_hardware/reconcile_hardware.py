# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""What the reconcile pass starts from: the classifier's record of the
attached output hardware, the management-transport marker it publishes, and
the role policy that turns the record into the pass's output DAC.

Each step takes the pass and leaves its verdict in the pass's state for the
steps after it; ``Pass.execute`` decides the order.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from jasper.audio_hardware.output_probe import observe
from jasper.audio_hardware.reconcile_common import _ensure_dir, _log_token
from jasper.output.classify import ObservedOutput
from jasper.output.topology_observation import observed_output

if TYPE_CHECKING:
    from jasper.audio_hardware.reconcile import Pass

def observe_output_hardware_state(run: Pass, *, write: bool) -> None:
    action = "written" if write else "observed"
    try:
        state, cards, record_changed = observe(write=write)
        observed = observed_output(state, cards, record_changed=record_changed)
    # noqa reason: the classifier walks sysfs, /proc and an `aplay` spawn; a
    # failure of ANY shape must still leave the DAC-role policy below to run.
    except Exception:  # noqa: BLE001
        run.mark_degraded()
        run.log(f"state_{action}_failed", path=run.state_path)
        return
    # A record missing either of the two facts the whole thing hangs off is
    # not one anything below may read.
    if not observed.valid:
        run.observed = ObservedOutput()
        run.log(
            f"state_{action}_failed",
            reason="invalid_payload",
            path=run.state_path,
        )
        return
    run.observed = observed
    if observed.record_changed:
        run.record_changed = True
    if observed.apple_card_ids:
        run.dongle_card = observed.apple_card_ids[0]
        run.apple_dongle_present = True
    if write:
        # Never fatal: a full /run must not skip the DAC-role policy the
        # caller runs next. --print-env promises no mutations, which is why
        # this is gated on the write.
        try:
            publish_management_transport_marker(
                run, observed.management_transport_available
            )
        except OSError:
            pass
    run.log(
        f"state_{action}",
        path=run.state_path,
        profile_id=observed.profile_id or "unknown",
        status=observed.status or "unknown",
        blockers=_log_token(",".join(observed.blocker_codes) or "none"),
    )


def publish_management_transport_marker(run: Pass, available: bool | None) -> None:
    """Read by jasper-usbgadget's composition with ``test -e``. In /run so
    a reboot clears it before the boot config it describes can change.
    Truncated in place rather than replaced: an unlink would leave a window
    where a true->true republish reads as false."""
    marker = run.management_transport_marker
    if not available:
        marker.unlink(missing_ok=True)
        return
    _ensure_dir(marker.parent, 0o755)
    marker.open("w").close()


def apply_observed_single_policy(run: Pass) -> None:
    """Consume the classifier's verdict for ordinary single devices, so a
    newly registered DAC needs no second hardware rule here."""
    if run.observed.status != "ready":
        return
    if not run.observed.selected_card_id:
        return
    run.output_dac_card = run.observed.selected_card_id
    run.output_dac_id = run.observed.profile_id
    run.output_dac_recognized = True
