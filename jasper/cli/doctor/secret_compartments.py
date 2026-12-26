# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""jasper-doctor checks — secret-compartment on-disk posture.

The secret-side complement to :mod:`~jasper.cli.doctor.privsep`, whose one-sided check
passes an over-readable secret. A secret's contract is two-sided:

1. **Availability.** Daemons IN the compartment must be able to read it; a ``0600``-root
   or wrong-group secret silently breaks the Gmail / Calendar / Spotify /
   Home-Assistant tools and looks like "not configured".
2. **Confidentiality.** Nothing outside the compartment may read it. With ``o+r`` or the
   shared ``jasper`` group, every daemon regains the LLM keys and OAuth tokens.

The compartments live OUTSIDE the ``/var/lib/jasper`` StateDirectory, whose recursive
chown would force them back to group ``jasper``.

Under-permission WARNs (a re-deploy heals it); over-permission FAILs. Reports show
metadata only, never secret content.
"""
from __future__ import annotations

import glob as _glob
import grp
import os
import stat as _stat
from collections.abc import Callable
from dataclasses import dataclass, field

from jasper.local_sources.spotify_accounts import DEFAULT_CACHE_DIR, registry_path
from jasper.platform.env_load import (
    GOOGLE_CREDENTIALS_ENV_PATH,
    SPOTIFY_CREDENTIALS_ENV_PATH,
    GOOGLE_ROUTES_ENV_PATH as GOOGLE_ROUTES_SECRET_FILE,
)
from jasper.tools.home_assistant_client import HA_ENV_FILE
from ...voice.provider_state import KEYS_FILE
from jasper.tools.google_creds import DEFAULT_TOKEN_DIR as GOOGLE_DEFAULT_TOKEN_DIR
from jasper.tools.google_creds import registry_path as google_registry_path
from . import privsep
from ._registry import doctor_check
from ._shared import CheckResult, systemctl_unavailable_result

REASON_COMPARTMENT_ABSENT = "compartment_absent"
REASON_COMPARTMENT_OVER_EXPOSED = "compartment_over_exposed"
REASON_COMPARTMENT_EXPOSED_AND_UNAVAILABLE = "compartment_exposed_and_unavailable"
REASON_COMPARTMENT_UNDER_AVAILABLE = "compartment_under_available"


@dataclass(frozen=True)
class SecretCompartment:
    """One secret compartment's on-disk contract.

    ``member_units`` are the non-root daemons that MUST be able to read the secrets;
    ``tests/test_doctor_secrets.py`` pins them against the units. ``files`` may hold an
    env-override resolver, read at check time, so the audit stats the path in force
    rather than the compartment default.
    """

    group: str
    directory: str
    member_units: tuple[str, ...]
    files: tuple[str | Callable[[], str], ...] = field(default_factory=tuple)

    def resolved_files(self) -> tuple[tuple[str, bool], ...]:
        """``(path, may_glob)`` — a resolver yields one literal path, so an
        override containing ``*?[`` is still stat'd as a file."""
        return tuple(
            (f(), False) if callable(f) else (f, True) for f in self.files
        )


# A compartment's NON-members are this universe minus its members. Units that share a
# compartment-holding Unix identity are members even when their own unit file does not
# repeat SupplementaryGroups: the wizard units all run as the jasper-web user, which is in
# both compartment groups on disk. The recon-tier oneshots
# (privsep.OUT_OF_SCOPE_NONROOT_UNITS) are in no compartment group; the o-bit test
# catches world exposure.
_UNIVERSE_UNITS: tuple[str, ...] = tuple(sorted(s.unit for s in privsep.MANIFEST))


COMPARTMENTS: tuple[SecretCompartment, ...] = (
    SecretCompartment(
        group="jasper-secrets",
        directory="/var/lib/jasper-secrets",
        member_units=(
            "jasper-correction-web",
            "jasper-voice",
            "jasper-web",
        ),
        files=(
            KEYS_FILE,
            GOOGLE_CREDENTIALS_ENV_PATH,
            GOOGLE_ROUTES_SECRET_FILE,
            google_registry_path,
            f"{GOOGLE_DEFAULT_TOKEN_DIR}/*.json",
        ),
    ),
    SecretCompartment(
        group="jasper-intsecrets",
        directory="/var/lib/jasper-intsecrets",
        member_units=(
            "jasper-control",
            "jasper-correction-web",
            "jasper-mux",
            "jasper-voice",
            "jasper-web",
        ),
        files=(
            HA_ENV_FILE,
            SPOTIFY_CREDENTIALS_ENV_PATH,
            registry_path,
            f"{DEFAULT_CACHE_DIR}/*.json",
        ),
    ),
)

_COMPARTMENT_BY_GROUP: dict[str, SecretCompartment] = {c.group: c for c in COMPARTMENTS}

_EXPECTED_DIR_MODE = 0o2770


@dataclass(frozen=True)
class _Identity:

    uid: int
    gids: frozenset[int]
    user: str


def _unique_names(names: list[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for name in names:
        if name in seen:
            continue
        seen.add(name)
        out.append(name)
    return out


def _file_over_exposed_to(
    st: os.stat_result, non_members: list[_Identity]
) -> list[str]:
    """Which NON-member daemons (or the world) can read this stat'd file.

    One POSIX evaluation catches both regressions: a broad group (``jasper``) and a
    world-read bit. ``world`` is added explicitly so the FAIL still fires on a host where
    the non-member daemons do not resolve.
    """
    exposed: list[str] = []
    if st.st_mode & (_stat.S_IROTH | _stat.S_IWOTH):
        exposed.append("world")
    for nm in non_members:
        if privsep.process_can_read(st, nm.uid, nm.gids):
            exposed.append(nm.user)
    return _unique_names(exposed)


def _file_unreadable_by(st: os.stat_result, members: list[_Identity]) -> list[str]:
    """Which member daemons CANNOT read this stat'd file."""
    return _unique_names([
        m.user for m in members if not privsep.process_can_read(st, m.uid, m.gids)
    ])


def _classify_compartment(
    label: str,
    comp: SecretCompartment,
    members: list[_Identity],
    non_members: list[_Identity],
    *,
    stat_fn=os.stat,
    glob_fn=_glob.glob,
) -> CheckResult:
    """One row for the dir and every present secret file: FAIL on any over-exposure, else
    WARN on any under-availability or dir drift, else OK. An absent file is skipped:
    absent is "not configured", not the present-but-drifted bug.
    """
    fails: list[str] = []  # over-exposure (confidentiality)
    warns: list[str] = []  # under-availability + dir posture drift

    try:
        dir_st = stat_fn(comp.directory)
    except OSError:
        return CheckResult(
            label,
            "skipped",
            f"{comp.directory} absent — compartment not present (nothing configured)",
            reason=REASON_COMPARTMENT_ABSENT,
        )

    try:
        dir_group = grp.getgrgid(dir_st.st_gid).gr_name
    except (KeyError, OSError):
        dir_group = str(dir_st.st_gid)
    dir_mode = dir_st.st_mode & 0o7777

    # A non-member that can TRAVERSE (execute) the dir, or any world bit, is
    # over-exposure: combined with a file bit it reaches the secret.
    dir_world = bool(dir_st.st_mode & (_stat.S_IROTH | _stat.S_IWOTH | _stat.S_IXOTH))
    dir_exposed_to = _unique_names([
        nm.user for nm in non_members if _dir_traversable_by(dir_st, nm.uid, nm.gids)
    ])
    if dir_world or dir_exposed_to:
        who = ", ".join(dir_exposed_to + (["world"] if dir_world else []))
        fails.append(
            f"dir {comp.directory} ({dir_group} {oct(dir_mode)}) grants traverse to "
            f"{who} beyond `{comp.group}` — the compartment gate is open "
            f"(expected 2770 group `{comp.group}`); re-deploy to re-tighten"
        )
    elif dir_group != comp.group or dir_mode != _EXPECTED_DIR_MODE:
        warns.append(
            f"dir {comp.directory} is {dir_group} {oct(dir_mode)}, expected group "
            f"`{comp.group}` mode 2770 (setgid → new files inherit the compartment "
            "group); re-deploy to heal"
        )
    else:
        unreach = _unique_names([
            m.user for m in members if not _dir_traversable_by(dir_st, m.uid, m.gids)
        ])
        if unreach:
            warns.append(
                f"dir {comp.directory} ({dir_group} {oct(dir_mode)}) not traversable "
                f"by {', '.join(unreach)}; re-deploy to heal"
            )

    checked = 0
    for pattern, may_glob in comp.resolved_files():
        matches = (
            sorted(glob_fn(pattern))
            if may_glob and privsep.is_glob(pattern)
            else [pattern]
        )
        for match in matches:
            try:
                st = stat_fn(match)
            except OSError:
                continue  # absent → not configured, not the bug
            checked += 1
            exposed = _file_over_exposed_to(st, non_members)
            if exposed:
                fails.append(
                    f"{privsep.describe(match, st)} grants read to {', '.join(exposed)} "
                    f"beyond `{comp.group}` — expected 0640 group `{comp.group}` "
                    "(no o+r, not the shared `jasper` group); re-deploy to re-tighten"
                )
                continue
            unreadable = _file_unreadable_by(st, members)
            if unreadable:
                warns.append(
                    f"{privsep.describe(match, st)} not readable by {', '.join(unreadable)} "
                    f"— expected group `{comp.group}` 0640; re-deploy to heal"
                )

    if fails:
        shown = _truncate(fails)
        detail = "OVER-EXPOSED (Phase 4 isolation regressed): " + "; ".join(shown)
        if warns:
            detail += f" (+{len(warns)} availability warning(s))"
        return CheckResult(
            label, "fail", detail,
            reason=(REASON_COMPARTMENT_EXPOSED_AND_UNAVAILABLE if warns
                    else REASON_COMPARTMENT_OVER_EXPOSED),
        )
    if warns:
        return CheckResult(
            label, "warn", "; ".join(_truncate(warns)),
            reason=REASON_COMPARTMENT_UNDER_AVAILABLE,
        )
    member_names = ", ".join(_unique_names([m.user for m in members]))
    member_names = member_names or "no members resolved"
    return CheckResult(
        label,
        "ok",
        f"dir 2770 group `{comp.group}`, {checked} secret(s) readable only by "
        f"{member_names}",
    )


def _dir_traversable_by(st: os.stat_result, uid: int, gids: frozenset[int]) -> bool:
    """Could a process with ``uid`` + ``gids`` execute (enter) this directory? Traverse
    plus a readable file inside is what a non-member needs to reach a secret."""
    if st.st_uid == uid:
        return bool(st.st_mode & _stat.S_IXUSR)
    if st.st_gid in gids:
        return bool(st.st_mode & _stat.S_IXGRP)
    return bool(st.st_mode & _stat.S_IXOTH)


def _truncate(items: list[str], limit: int = 6) -> list[str]:
    shown = items[:limit]
    overflow = len(items) - len(shown)
    if overflow:
        shown = [*shown, f"(+{overflow} more)"]
    return shown


def _systemctl_available() -> bool:
    """``unit_runtime_identity`` returns ``None`` only when the systemctl subprocess
    errors: even a not-found unit yields a ``LoadState`` field."""
    return privsep.unit_runtime_identity(_UNIVERSE_UNITS[0]) is not None


def _resolve_unit(unit: str) -> _Identity | None:
    """``None`` to skip ``unit``: not installed, user unresolvable, or a transient
    systemctl miss."""
    info = privsep.unit_runtime_identity(unit)
    if info is None:
        return None
    if info.get("LoadState", "") in ("not-found", "masked"):
        return None
    user = info.get("User", "").strip()
    resolved = privsep.resolve_identity(
        user,
        info.get("Group", "").strip() or "jasper",
        tuple(info.get("SupplementaryGroups", "").split()),
    )
    if resolved is None:
        return None
    uid, gids = resolved
    return _Identity(uid=uid, gids=frozenset(gids), user=user)


def _check_compartment(group: str) -> CheckResult:
    comp = _COMPARTMENT_BY_GROUP[group]
    label = f"secret compartment: {group}"
    if not _systemctl_available():
        return systemctl_unavailable_result(label)
    member_units = set(comp.member_units)
    members: list[_Identity] = []
    non_members: list[_Identity] = []
    for unit in _UNIVERSE_UNITS:
        ident = _resolve_unit(unit)
        if ident is None:
            continue  # not installed / root / unresolvable → not a leak target
        (members if unit in member_units else non_members).append(ident)
    return _classify_compartment(label, comp, members, non_members)


@doctor_check()
def check_jasper_secrets_compartment() -> CheckResult:
    """The ``jasper-secrets`` compartment (LLM keys + Google) must be readable by its
    member daemons, voice and the web wizards, ONLY."""
    return _check_compartment("jasper-secrets")


@doctor_check()
def check_jasper_intsecrets_compartment() -> CheckResult:
    """The ``jasper-intsecrets`` compartment (Home Assistant + Spotify) must be readable by
    its member daemons, voice/control/mux and the web wizards, ONLY."""
    return _check_compartment("jasper-intsecrets")
