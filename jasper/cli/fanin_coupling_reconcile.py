# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""The ``jasper-fanin-coupling-reconcile`` console script: argument parsing,
the entry flock and the verb dispatch over :mod:`jasper.route.coupling`."""

from __future__ import annotations

import argparse
import logging
import sys
from contextlib import ExitStack

from jasper.fanin.coupling import COUPLING_SHM_RING
from jasper.platform.log_event import log_event
from jasper.platform import (
    env_load, )
from jasper.platform.atomic_io import advisory_file_lock
from jasper.platform.logging_setup import configure_logging
from jasper.route.coupling import (
    ENTRY_LOCK_PATH,
    ENTRY_LOCK_TIMEOUT_SECONDS,
    logger,
    reconcile_auto,
    reconcile_coupling,
)


def main(argv: "list[str] | None" = None) -> int:
    """``jasper-fanin-coupling-reconcile shm_ring`` is an operator asking for the ring
    convergence now; ``--auto`` is the unattended boot/deploy pass, which also converges the USB
    combo from household intent. Both run under the shared entry flock
    (:func:`_acquire_entry_lock`), so two passes can never interleave their ordered daemon
    convergences.
    """
    # Without a configured handler the root logger falls back to Python's lastResort handler
    # (WARNING+), and the INFO-level transition evidence never reaches the journal.
    configure_logging()

    # `reconcile_current_dsp` swaps the live graph from this process, so its swap duck needs a
    # canonical target to release to.
    from jasper.volume.volume_process import (  # lazy: import cost, CLI-only (ADR-0226)
        install_env_canonical_target_provider,
    )

    install_env_canonical_target_provider()

    parser = argparse.ArgumentParser(
        prog="jasper-fanin-coupling-reconcile",
        description="Converge the fan-in -> CamillaDSP ring coupling in order.",
    )
    parser.add_argument(
        "coupling",
        nargs="?",
        choices=[COUPLING_SHM_RING],
        help=(
            "converge the box onto the ring now: Ring A plus the post-DSP SHM "
            "ring (Ring B, or the ACTIVE ring on an armed roleful box). "
            "Mutually exclusive with --auto."
        ),
    )
    parser.add_argument(
        "--auto",
        action="store_true",
        help=(
            "the unattended boot/deploy pass: converge the USB combo from "
            "household source intent, then converge the ring."
        ),
    )
    parser.add_argument("--reason", default="cli")
    args = parser.parse_args(argv)
    _modes = [args.auto, args.coupling is not None]
    if sum(bool(m) for m in _modes) > 1:
        parser.error("--auto and an explicit coupling are mutually exclusive")
    if not any(_modes):
        parser.error("give an explicit coupling or --auto")

    with ExitStack() as held:
        try:
            held.enter_context(
                advisory_file_lock(
                    ENTRY_LOCK_PATH,
                    mode=0o600,
                    timeout_sec=ENTRY_LOCK_TIMEOUT_SECONDS,
                )
            )
        except TimeoutError:
            return _handle_entry_lock_contention(args)
        except OSError as e:
            # A broken lock path must not brick the reconcile: go on without it.
            log_event(
                logger,
                "fanin.coupling_reconcile",
                result="entry_lock_unavailable",
                lock_path=ENTRY_LOCK_PATH,
                error=e,
                level=logging.WARNING,
            )
        return _run_entry_verb(args)


def _handle_entry_lock_contention(args) -> int:
    """Stop a verb that lost the entry lock, before any env write or daemon op.

    ``--auto`` exits 0 at WARNING: the pass holding the lock converges the box
    (#5868). The operator verb keeps ERROR and exit 1: a person is watching.
    """
    log_event(
        logger,
        "fanin.coupling_reconcile",
        result="entry_lock_contended",
        reason=args.reason,
        lock_path=ENTRY_LOCK_PATH,
        timeout_seconds=ENTRY_LOCK_TIMEOUT_SECONDS,
        level=logging.WARNING if args.auto else logging.ERROR,
    )
    if args.auto:
        return 0
    print(
        "fan-in coupling reconcile: another reconcile pass holds "
        f"{ENTRY_LOCK_PATH}; aborted after {ENTRY_LOCK_TIMEOUT_SECONDS:g}s "
        "without touching env or daemons.",
        file=sys.stderr,
    )
    return 1


def _run_entry_verb(args) -> int:
    # Before reconciling, so the camilla reconcile this triggers emits with the persisted
    # JASPER_CAMILLA_{CHUNKSIZE,TARGET_LEVEL} and not the defaults (chunksize 1024). setdefault
    # semantics keep an explicit shell override winning.
    env_load.load_env_files()

    # Converge the ACTIVE endpoint before the ring convergence reads it, UNATTENDED PATH ONLY. A
    # refusal is NOT an abort: it leaves the box as it found it.
    if args.auto:
        from jasper.control.fanin_converge import converge_active_endpoint  # lazy: test patch boundary (tests/test_active_endpoint_convergence.py); --auto only

        # Guarded because this step runs BEFORE the rest of the pass: a convergence that cannot
        # decide must cost the box its convergence, never its reconcile. A corrupt fanin.env
        # arrives as ``UnicodeDecodeError`` (a ``ValueError``).
        try:
            converge_active_endpoint(reason=args.reason)
        except (OSError, ValueError) as exc:
            log_event(
                logger,
                "fanin.converge",
                result="converge_raised",
                reason=args.reason,
                detail=f"{type(exc).__name__}: {exc}",
                level=logging.ERROR,
            )

    if args.auto:
        auto = reconcile_auto(reason=args.reason)
        print(
            f"coupling auto: gadget={auto.gadget_present} "
            f"usb_intent={auto.usb_intent_enabled} "
            f"combo_armed={auto.combo_armed} "
            f"usb_combo_changed={auto.usb_combo_changed} ok={auto.ok}"
            + (
                f" fanin_restarted_for_combo={auto.restarted_fanin_for_combo}"
                if auto.usb_combo_changed
                else ""
            )
            + (f" reason={auto.reason}" if auto.reason else "")
            + (f" detail={auto.detail}" if auto.detail else "")
        )
        return 0 if auto.ok else 1

    result = reconcile_coupling(reason=args.reason)
    print(
        f"coupling reconcile: ok={result.ok} changed={result.changed} "
        f"outputd={result.restarted_outputd} fanin={result.restarted_fanin} "
        f"camilla={result.reconciled_camilla}"
        + (f" detail={result.detail}" if result.detail else "")
    )
    return 0 if result.ok else 1


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
