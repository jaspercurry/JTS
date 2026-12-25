# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Bank one live commissioning session into the on-box campaign home, and
catalog the rounds banked there.

Built on the box itself so a round outlives session retention (#3498, #2882).
It is the tree
:func:`~jasper.active_speaker.crossover_v2.round_views.load_banked_round`
reads, plus the bookkeeping views the round-view table declares::

    <campaign-root>/<round-id>/
      bundle/<session-id>/...    the live session bundle, hard-linked
      design-draft.json          active-speaker design draft (optional)
      applied-profile.json       applied baseline profile SSOT (optional)
      repeat-floor.json          measured repeat floor SSOT (optional)
      declared-geometry.json     declared rig geometry SSOT (optional)
      provenance.json            when it was banked, its session, its views

``provenance.json``'s key set is owned here. Nothing here evicts — the
campaign store is operator-pruned.

A banked round's id is its directory name in the campaign store, the name
:func:`bank_round` gave it. The catalog (:func:`list_rounds`,
:func:`resolve_round`) reads only what each round stored,
through the reader's own walk
(:func:`~jasper.active_speaker.crossover_v2.round_inputs.banked_rounds`).

The banked names and their SSOT paths belong to the reader
(:mod:`~jasper.active_speaker.crossover_v2.round_inputs`); the campaign home
is :func:`~jasper.active_speaker.candidate_bank.campaign_root`.
"""

from __future__ import annotations

import errno
import json
import logging
import os
import re
import shutil
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping, NamedTuple

from jasper.audio_measurement.evidence_reasons import EvidenceUnavailable, unavailable
from jasper.platform.atomic_io import advisory_file_lock, atomic_write_json
from jasper.platform.id_prefix import ID_AMBIGUOUS, ambiguity, ids_named
from jasper.platform.log_event import log_event

from .bundles import _UNFINISHED_STATES, list_bundles, sessions_dir
from .candidate_bank import _directories, campaign_root as candidate_campaign_root

# The first-char class excludes ".", so it rejects ".", ".." and any
# "/"-carrying token.
_ROUND_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,159}")

__all__ = [
    "REASON_ALREADY_BANKED",
    "REASON_NOT_A_BUNDLE",
    "REASON_ROUND_AMBIGUOUS",
    "REASON_ROUND_NOT_FOUND",
    "REASON_SESSION_UNFINISHED",
    "BankedRound",
    "RoundBankError",
    "bank_round",
    "cut_bundle",
    "list_rounds",
    "resolve_round",
]

REASON_NOT_A_BUNDLE = "not_a_bundle"
REASON_ALREADY_BANKED = "already_banked"
REASON_SESSION_UNFINISHED = "session_unfinished"
REASON_ROUND_NOT_FOUND = "round_not_found"
REASON_ROUND_AMBIGUOUS = "round_ambiguous"


class BankedRound(NamedTuple):
    """What :func:`bank_round` assembled: the round directory and the exact
    ``provenance.json`` payload written into it (so a caller never re-reads a
    file it just wrote)."""

    path: Path
    provenance: dict[str, Any]


class RoundBankError(Exception):
    """A session could not be banked, or a round could not be named;
    ``reason`` is the machine-readable slug, ``evidence`` its structured fields."""

    def __init__(self, reason: str, detail: str, *, evidence: Mapping[str, Any] | None = None) -> None:
        super().__init__(detail)
        self.reason = reason
        self.evidence = dict(evidence or {})


def _ssot_documents(
    design_draft_path: Path | None,
    applied_profile_path: Path | None,
    repeat_floor_path: Path | None,
    declared_geometry_path: Path | None,
) -> tuple[tuple[str, Path | None], ...]:
    """``(banked filename, source path)`` for the four documents beside the
    bundle, defaulting to each document's own on-box SSOT path.

    Both halves are the ones ``round_inputs``, the reader that opens them,
    uses, so writer and reader cannot drift apart silently.
    """
    from .crossover_v2 import round_inputs as reader  # lazy: reader imports this module

    return (
        (
            reader.DESIGN_DRAFT_FILENAME,
            design_draft_path or reader.DRIVERS_DEFAULT_PATH,
        ),
        (
            reader.APPLIED_PROFILE_FILENAME,
            applied_profile_path or reader.APPLIED_PROFILE_DEFAULT_PATH,
        ),
        (
            reader.REPEAT_FLOOR_FILENAME,
            repeat_floor_path or reader.REPEAT_FLOOR_DEFAULT_PATH,
        ),
        (
            reader.DECLARED_GEOMETRY_FILENAME,
            declared_geometry_path or reader.DECLARED_GEOMETRY_DEFAULT_PATH,
        ),
    )


#: A campaign root on another filesystem (EXDEV), or a non-root operator
#: hitting Raspberry Pi OS's fs.protected_hardlinks=1 (EPERM/EACCES: linking
#: requires being root, the file's owner, or write access to it) — both fall
#: back to a real copy rather than failing the bank.
_LINK_FALLBACK_ERRNOS = (errno.EXDEV, errno.EPERM, errno.EACCES)


def _link_or_copy(source: str, destination: str) -> None:
    """Hard-link the banked bundle instead of copying its bytes.

    The source session bundle is immutable once banked, so a hard link is
    safe and shares bytes with the (later-unlinked) sessions-ring copy; see
    :data:`_LINK_FALLBACK_ERRNOS` for when a real copy is used instead.
    """
    try:
        os.link(source, destination)
    except OSError as exc:
        if exc.errno not in _LINK_FALLBACK_ERRNOS:
            raise
        shutil.copy2(source, destination)


def _bookkeeping(
    target: Path, bundle: Path, view_runner: Callable[..., dict[str, Any]] | None,
) -> tuple[str | None, list[dict[str, Any]]]:
    from .measurement_programs import run_purposes  # lazy: bank-only program registry
    from .round_view_artifacts import bookkeeping_views  # lazy: the view table imports NumPy
    from .run_manifest import RUN_MANIFEST_FILENAME, pointer_rows, view_sets  # lazy: measurement types
    from .crossover_v2.round_inputs import files_by_set, round_artifact_dir  # lazy: reader imports this banker

    artifacts, _ = round_artifact_dir(bundle)
    manifest = artifacts / RUN_MANIFEST_FILENAME if artifacts else None
    if manifest is None or not manifest.is_file():
        return None, []
    document = pointer_rows(json.loads(manifest.read_text()))
    views = bookkeeping_views(run_purposes(document["preset"]))
    sets = view_sets(document)
    multiple_bases = sum(bool(row.get("base")) for row in sets) > 1

    results = []
    for view, per_set, grades_against_base in views:
        targets = sets if per_set and files_by_set(sets) else [None]
        for row in targets:
            set_id = row["set_id"] if row else None
            incumbent_id = None
            if row and grades_against_base:
                if row.get("base"):
                    continue
                from .crossover_v2.room_views import incumbent_room  # lazy: room analysis import cost

                incumbent, reason = incumbent_room(None, document, set_id=set_id)
                if incumbent is None:
                    results.append({"view": view, **unavailable(reason), "set_id": set_id})
                    continue
                incumbent_id = incumbent["set_id"]
            result = view_runner(
                view, target, set_id=set_id, incumbent=incumbent_id if multiple_bases else None,
            ) if view_runner else {"view": view, **unavailable("view_runner_unavailable")}
            if per_set and len(sets) == 1:
                set_id = sets[0]["set_id"]
            if set_id is not None:
                result = {**result, "set_id": set_id}
            if incumbent_id is not None:
                result = {**result, "incumbent_set_id": incumbent_id}
            results.append(result)
    return str(manifest), results


def _banked_json(path: Path) -> dict[str, Any] | None:
    """The JSON object a bank wrote at ``path``, or ``None`` when a cut lost or truncated it. A round
    without its ``provenance.json`` was cut: that is a bank's last write."""
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError):
        return None
    return document if isinstance(document, dict) else None


def cut_bundle() -> Path | None:
    """This box's newest session, for :func:`finish_round`, when its bank was cut; else ``None``. An older
    cut round stays as it is: banked now, it would rank as newer than the rounds measured after it."""
    root = candidate_campaign_root()
    try:
        for info in list_bundles(sessions_dir(), limit=1):
            target = root / str(info.get("session_id"))
            if target.exists() and _banked_json(target / "provenance.json") is None:
                return Path(info["bundle_dir"])
    except OSError:
        pass
    return None


def bank_round(
    session_dir: Path,
    *,
    campaign_root: Path | None = None,
    view_runner: Callable[..., dict[str, Any]] | None = None,
    design_draft_path: Path | None = None,
    applied_profile_path: Path | None = None,
    repeat_floor_path: Path | None = None,
    declared_geometry_path: Path | None = None,
) -> BankedRound:
    """Bank one live session bundle and its SSOT documents into the campaign home.

    The bundle is hard-linked in, not copied byte-for-byte (falling back to a
    copy across a filesystem boundary or when hard-link permissions deny it)
    — see :func:`_link_or_copy`.

    Returns the banked round directory and the ``provenance.json`` payload
    written beside the bundle: when it was banked, which session it came from,
    and the views its bookkeeping ran.

    Raises :class:`RoundBankError` with ``reason`` :data:`REASON_NOT_A_BUNDLE`,
    :data:`REASON_SESSION_UNFINISHED` (banking an ``open``/``proposal_ready``
    session would claim its round id mid-flight, and an id is never re-banked)
    or :data:`REASON_ALREADY_BANKED` — a banked round is never overwritten. An
    absent SSOT document is not banked: a partially banked round is a normal
    thing to read.

    A filesystem failure is not a refusal: the :class:`OSError` propagates, so
    the CLI exits on its filesystem-failure code rather than telling the
    operator this was not a bundle.
    """
    session_dir = Path(session_dir)
    try:
        info: Any = json.loads(
            (session_dir / "info.json").read_text(encoding="utf-8")
        )
    except (FileNotFoundError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise RoundBankError(
            REASON_NOT_A_BUNDLE, f"{session_dir}: no readable info.json ({exc})"
        ) from exc
    if not isinstance(info, Mapping):
        raise RoundBankError(
            REASON_NOT_A_BUNDLE, f"{session_dir}: info.json is not a JSON object"
        )
    if info.get("state") in _UNFINISHED_STATES:
        raise RoundBankError(
            REASON_SESSION_UNFINISHED,
            f"{session_dir}: session state is {info.get('state')!r}; "
            "bank it once the session has finished",
        )
    session_id = str(info.get("session_id") or session_dir.name)
    target = Path(campaign_root or candidate_campaign_root()) / session_id
    documents = _ssot_documents(
        design_draft_path,
        applied_profile_path,
        repeat_floor_path,
        declared_geometry_path,
    )
    kept: set[str] = set()
    again = target.exists()
    if again:
        existing = _banked_json(target / "provenance.json")
        if existing is None:
            # What lies beside the cut bundle is the run's own: the speaker may play another tune by now. A document
            # missing there was absent at the run, unless the bundle lies alone: then none was copied yet.
            # The run's documents stay on the disk throughout: a second bank can fail, or be cut, too.
            held = {entry.name for entry in target.iterdir()}
            if held - {"bundle"}:
                documents = tuple(row for row in documents if row[0] in held)
            kept = {name for name, _ in documents if _banked_json(target / name) is not None}
            for entry in (target / name for name in held - kept):
                if entry.is_dir():
                    shutil.rmtree(entry)
                else:
                    entry.unlink()
        elif existing.get("session_id") == session_id:
            return BankedRound(target, existing)
        else:
            raise RoundBankError(REASON_ALREADY_BANKED, f"{target} is already banked")

    target.mkdir(parents=True, exist_ok=again)
    banked = False
    try:
        shutil.copytree(
            session_dir,
            target / "bundle" / session_dir.name,
            copy_function=_link_or_copy,
        )
        for name, source in documents:
            if name not in kept and source is not None and source.is_file():
                shutil.copy2(source, target / name)
        manifest, views = _bookkeeping(
            target, target / "bundle" / session_dir.name, view_runner,
        )
        from .round_packet import write_round_packet  # lazy: packet imports this banker

        write_round_packet(target, manifest, views)
        provenance: dict[str, Any] = {
            "banked_at_utc": datetime.now(timezone.utc).strftime(
                "%Y-%m-%dT%H:%M:%SZ"
            ),
            "session_id": session_id,
            "views": views,
        }
        atomic_write_json(target / "provenance.json", provenance)
        banked = True
    finally:
        if not banked and not again:
            # Never leave a half-assembled round where a reader would find one. One that a cut left stays: the next
            # wait finds it.
            shutil.rmtree(target, ignore_errors=True)
    return BankedRound(target, provenance)


def finish_round(bundle: Path) -> tuple[BankedRound | None, Exception | None]:
    from .crossover_v2.refusal_copy import exception_detail  # lazy: banking-only measurement imports
    from .round_bookkeeping import run_bookkeeping  # lazy: banking-only view analysis

    try:
        # Browser completion and a concurrent CLI wait must serialize the whole packet write.
        with advisory_file_lock(bundle / ".round-packet.lock"):
            return bank_round(bundle, view_runner=run_bookkeeping), None
    except (OSError, ValueError, RoundBankError, EvidenceUnavailable) as exc:
        detail = exception_detail(exc)
        log_event(logging.getLogger(__name__), "active_speaker.round_packet_save_failed", level=logging.ERROR, detail=detail)
        return None, exc


def _catalog_row(round_dir: Path, packet: Mapping[str, Any], banked_at: float | None) -> dict[str, Any]:
    from .crossover_v2.round_inputs import packet_purposes  # lazy: the reader's import cost

    identity = {key: value for key, value in (packet.get("applied") or {}).items() if key != "layers"}
    return {
        "round_id": round_dir.name, "round_dir": str(round_dir),
        "preset": packet.get("preset"), "layout": packet.get("layout"),
        "purposes": list(packet_purposes(packet)),
        "banked_at": banked_at, "result": packet.get("result"),
        "applied_identity": identity if any(identity.values()) else None,
    }


def _round_sets(round_dir: Path) -> list[dict[str, Any]]:
    """Each set a view accepts, with the selected takes it accepts by ``--set``/``--take``."""
    from .crossover_v2.round_inputs import SetTakes, read_run_manifest, round_inputs  # lazy: the reader's import cost
    from .run_manifest import view_sets  # lazy: measurement types

    inputs = round_inputs(round_dir)
    sets = []
    for group in view_sets(read_run_manifest(inputs)):
        takes = SetTakes.from_row(group)
        sets.append({
            "set_id": takes.set_id, "candidate_id": takes.capture_basis.get("candidate_id"),
            "base": bool(group.get("base")),
            "takes": [{"take_id": take["take_id"], "pose": take.get("pose"), "role": takes.role}
                      for take in takes.takes if take["selected"]],
        })
    return sets


def list_rounds(*, program: str | None = None, limit: int | None = None) -> list[dict[str, Any]]:
    """This box's banked rounds, newest first, as each one's packet and provenance recorded it.

    ``program`` keeps the rounds that count for it (``purposes``), as the
    prescriber's ``last_banked`` credits them. ``sets`` maps each set id a view
    accepts to its selected take count; ``None`` when the run manifest cannot
    be read.
    """
    from .crossover_v2.round_inputs import ROUND_INPUT_ERRORS, banked_rounds  # lazy: the reader's import cost

    rows = [_catalog_row(*read) for read in banked_rounds()]
    rows.sort(key=lambda row: (row["banked_at"], row["round_dir"]), reverse=True)
    rows = [row for row in rows if program is None or program in row["purposes"]][:limit]
    for row in rows:
        try:
            row["sets"] = {group["set_id"]: len(group["takes"]) for group in _round_sets(Path(row["round_dir"]))}
        except ROUND_INPUT_ERRORS:
            row["sets"] = None
    return rows


def resolve_round(ref: str) -> Path:
    """The round ``ref`` names: a banked round id, a path, or else a unique
    start of a banked round id (:func:`~jasper.platform.id_prefix.ids_named`).

    Raises :class:`RoundBankError`: :data:`REASON_ROUND_NOT_FOUND` when none
    exists, :data:`~jasper.platform.id_prefix.ID_AMBIGUOUS` when the start names
    more than one round, :data:`REASON_ROUND_AMBIGUOUS` when the id is also
    another path here (``./<id>`` names the path; the round's full path names
    the round).
    """
    from .crossover_v2.round_inputs import round_stores  # lazy: the reader's import cost

    path = Path(ref)
    found = [path] if path.exists() else []
    if _ROUND_ID_RE.fullmatch(ref):
        stores = round_stores()
        found += [store / ref for store in stores if (store / ref / "bundle").is_dir()]
        if not found:
            started = ids_named(ref, {entry.name for store in stores for entry in _directories(store)
                                      if (entry / "bundle").is_dir()})
            if len(started) > 1:
                shown = ambiguity(started)
                raise RoundBankError(ID_AMBIGUOUS, f"{ref} starts {len(started)} banked round ids: "
                                     f"{', '.join(shown['matches'])}", evidence=shown)
            found = [store / name for name in started for store in stores if (store / name / "bundle").is_dir()]
    named = {candidate.resolve(): candidate for candidate in found}
    if len(named) == 1:
        return found[0]
    if not named:
        raise RoundBankError(REASON_ROUND_NOT_FOUND, f"{ref}: no banked round has this id and no path has this name")
    raise RoundBankError(
        REASON_ROUND_AMBIGUOUS,
        f"{ref} names both {' and '.join(map(str, named.values()))}; pass ./{ref} for the path or the round's full path",
    )

