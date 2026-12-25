# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""The request file that asks ``jasper-accessory-reconcile`` for one pass."""

from __future__ import annotations

import contextlib
import os
from pathlib import Path

from jasper.platform.atomic_io import atomic_write_text


# The path unit jasper-accessory-reconcile.path watches this file. Every
# writer and the claiming reader go through the two functions below.
DEFAULT_RECONCILE_REQUEST_FILE = "/var/lib/jasper/accessory-reconcile.request"
_CLAIMED_SUFFIX = ".claimed"
# 0664, not 0600: the reconciler runs as root with an empty
# CapabilityBoundingSet, so it has no DAC override and reads this like any
# other group/other member.
_REQUEST_FILE_MODE = 0o664


def request_reconcile(reason: str, *, path: str | None = None) -> None:
    """Ask for one fresh accessory pass. Any member of group ``jasper`` may call
    this; no systemd privilege is involved.

    Published atomically, so a request that races a pass lands either before the
    claim (this pass carries it) or after (the path unit re-triggers). Raises
    ``OSError`` if it could not be published: a silent failure here is a lost
    refresh.
    """
    atomic_write_text(
        path or DEFAULT_RECONCILE_REQUEST_FILE, reason, mode=_REQUEST_FILE_MODE,
    )


def claim_reconcile_request(path: str | None = None) -> str | None:
    """Consume a pending request at the START of a pass; return its reason.

    The rename is the claim, and it must happen before the pass reads any
    BlueZ state: a request written after it survives under the original name
    and re-triggers the path unit. Reading and then unlinking would destroy
    that racing request. A failed claim other than "no request" propagates, so
    the oneshot ends `failed` and systemd's path trigger limit stops the
    watcher; swallowed, it would re-run full BlueZ passes forever.
    """
    target = path or DEFAULT_RECONCILE_REQUEST_FILE
    claimed = target + _CLAIMED_SUFFIX
    try:
        os.replace(target, claimed)
    except FileNotFoundError:
        return None
    try:
        # Best-effort: the claim, not the label, is what makes the pass fresh.
        reason = Path(claimed).read_text(encoding="utf-8").strip()
    except OSError:
        reason = ""
    finally:
        with contextlib.suppress(OSError):
            os.unlink(claimed)
    return reason or None
