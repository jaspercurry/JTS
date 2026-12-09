# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Household shared secret for device-to-device control (the bond fan-out).

ONE secret per household, minted at the human pairing moment (the
``/sound/pair/`` bond fan-out), distributed to each member over the trusted
LAN, and presented on the cross-device grouping path as a STATIC bearer in
the ``X-JTS-Household`` header. The read/write/verify mechanics live in
:mod:`jasper.control._secret_file`; this module keeps its own path, env
override and these choices:

- **Minted at /bond, never at install/startup.** A lone speaker never needs a
  household secret; absence simply means "not yet paired." :func:`ensure`
  runs only when a human bonds speakers (``rooms_setup._save_bond``).
- **:func:`adopt` (new): trust-on-first-use distribution.** A follower receiving
  the bond fan-out persists the leader's secret so subsequent cross-device
  calls verify against it. It refuses to OVERWRITE an existing secret.
- **:func:`clear` (new): drop on unbond** so a speaker can later re-pair.

Design invariants (from ``_secret_file``):

- **Constant-time compare.** :func:`verify` uses :func:`hmac.compare_digest`,
  never ``==`` — equality would leak the secret's length/prefix via timing.
- **Secret never logged.** Nothing here logs the secret value; callers that
  emit observability log only the *transition* (adopted / cleared), never the
  bytes.
- **Fail-SAFE (absent ⇒ accept).** :func:`verify` returns True when no secret is
  stored. This is the OPPOSITE of a blanket fail-closed, and deliberate: the
  secret is DISTRIBUTED over the very ``/grouping/set`` route it gates, so an
  unpaired follower fail-closing would 403 the request that installs it
  (bootstrap deadlock) and a follower that lost its secret could never be
  re-bonded (bricked self-heal). The narrow, stated exposure of the absent
  window is documented on :func:`verify`.
- **Fresh read per call.** :data:`SECRET_FILE` is read on every call —
  jasper-control is not restarted on a bond/unbond, so a cached value would go
  stale after a re-bond.
"""
from __future__ import annotations

import os

from jasper.control import _secret_file

# The household-secret file. Seeded from the env var at import; callers read the
# module attribute (not the env var) so tests can monkeypatch this single
# constant. /var/lib/jasper is the shared state directory (root:jasper 0770),
# the same home as the Wi-Fi guardian stash. The service
# users' primary group is jasper, so daemon-created files land group jasper; the
# install migration widens any older owner-only copy on upgrade.
#
# Mode 0640 group jasper (NOT 0600): TWO non-root daemons in the shared `jasper`
# group read+write this file. jasper-web mints it
# (rooms_setup._save_bond -> ensure()), while jasper-control adopts, clears, and
# verifies it (handlers.grouping._post_grouping_set). A 0600 file written by
# one would be unreadable by the other. Group-read suffices:
# writes go through atomic_write_text (a new tempfile the writer owns, renamed
# over the old — needs dir-write on the group-writable state dir, not
# file-write), and the reader needs only group-read.
SECRET_FILE = os.environ.get(
    "JASPER_HOUSEHOLD_SECRET_FILE", "/var/lib/jasper/household_secret"
)


def is_paired() -> bool:
    """True iff a non-empty household secret exists (this speaker is bonded).

    An absent or empty file means "not yet paired."
    """
    return _secret_file.is_set(SECRET_FILE)


def current() -> str:
    """The active household secret, or "" if none exists yet.

    Public reader for the LEADER's fan-out (``post_grouping_to_member`` attaches
    it as ``X-JTS-Household``) and for ``/state`` / doctor posture surfaces. Same
    read path as :func:`verify`, so the presented value and the verified value
    never disagree.
    """
    return _secret_file.read(SECRET_FILE)


def ensure() -> str:
    """Generate + persist a household secret if none exists; return the active one.

    Minted by the LEADER at the pairing moment (``rooms_setup._save_bond``) —
    NOT at install or daemon startup. Idempotent and atomic (tempfile +
    ``os.replace`` at mode 0640, group jasper via the setgid dir — see the
    SECRET_FILE note): an existing secret is returned unchanged, so re-bonding
    the same household reuses it.
    """
    return _secret_file.ensure(SECRET_FILE)


def adopt(secret: str | None) -> bool:
    """Persist a secret distributed by a paired peer, trust-on-first-use.

    A follower receiving the bond fan-out's ``/grouping/set`` (carrying the
    leader's ``X-JTS-Household``) adopts that secret so every subsequent
    cross-device grouping call verifies against it — turning the fail-safe-open
    bootstrap window into the locked-down steady state. Returns True iff it
    wrote a new secret.

    Refuses to OVERWRITE an existing secret: a member already paired must not be
    silently re-keyed by a different ``X-JTS-Household`` (the residual a shared
    secret cannot close — a malicious LAN device initiating its own bond). An
    empty/None value is a no-op. To re-key, the household unbonds (which
    :func:`clear`s) then re-bonds.
    """
    return _secret_file.adopt(SECRET_FILE, secret)


def clear() -> None:
    """Drop the household secret (this speaker is no longer paired).

    Called when a bond dissolves (the ``/unbond`` fan-out POSTs
    ``/grouping/set`` ``enabled=false``). Idempotent — a missing file is fine —
    and best-effort: a permission/IO error must not crash the grouping handler,
    so it is swallowed (the stale secret simply persists; a re-bond of the same
    household reuses it). After clearing, :func:`verify` returns to fail-safe
    accept, so the speaker can be re-bonded over the trusted LAN.
    """
    _secret_file.clear(SECRET_FILE)


def verify(provided: str | None) -> bool:
    """True iff this cross-device request may pass the ``/grouping/set`` gate.

    FAIL-SAFE: when no secret is stored (not yet paired, or lost), returns True
    for any input — so the first-bond fan-out that DISTRIBUTES the secret over
    ``/grouping/set`` is not rejected by the gate it is installing, and a
    follower that lost its secret can be re-bonded. When a secret IS stored,
    compares ``provided`` against it in CONSTANT time via
    :func:`hmac.compare_digest`; a missing header (``None``) compares as "" and
    fails.

    Deliberately NOT a blanket fail-closed: absence is a legitimate
    "not-yet-paired" state, not an attack signal. The stated, narrow exposure:
    during the window between secret loss and re-bond a follower's
    ``/grouping/set`` is briefly open to an in-scope casual-curl actor —
    acceptable (annoyance-class; the LAN is the trust boundary, ADR-0451). Pinned by tests so a refactor can't flip it to fail-closed and
    brick re-bonding.
    """
    return _secret_file.verify(SECRET_FILE, provided)
