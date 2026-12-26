# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Bank one live commissioning session into the on-box campaign home, and catalog the rounds banked there. Banked on
the box so a round outlives session retention (#3498, #2882); nothing here evicts, the operator prunes the store::

    <campaign-root>/<round-id>/
      bundle/<session-id>/...    the live session bundle, hard-linked
      design-draft.json          active-speaker design draft (optional)
      applied-profile.json       applied baseline profile SSOT (optional)
      repeat-floor.json          measured repeat floor SSOT (optional)
      declared-geometry.json     declared rig geometry SSOT (optional)
      provenance.json            when it was banked, its session, its views

``provenance.json``'s key set is owned here; the banked names and their SSOT paths belong to the reader
(:mod:`~jasper.active_speaker.takes.round_inputs`).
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

from jasper.active_speaker.state_paths import sessions_dir
from jasper.active_speaker.takes.bundle import _UNFINISHED_STATES, list_bundles
from jasper.active_speaker.tune.bank import _directories, campaign_root as candidate_campaign_root
from jasper.audio_measurement.evidence_reasons import EvidenceUnavailable, unavailable
from jasper.platform.atomic_io import advisory_file_lock, atomic_write_json
from jasper.platform.id_prefix import ID_AMBIGUOUS, ambiguity, ids_named
from jasper.platform.log_event import log_event

# The first-char class excludes ".", so it rejects ".", ".." and any
# "/"-carrying token.
_ROUND_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,159}")


REASON_NOT_A_BUNDLE = "not_a_bundle"
REASON_ALREADY_BANKED = "already_banked"
REASON_SESSION_UNFINISHED = "session_unfinished"
REASON_ROUND_NOT_FOUND = "round_not_found"
REASON_ROUND_AMBIGUOUS = "round_ambiguous"


class BankedRound(NamedTuple):
    """The round directory and the exact ``provenance.json`` payload written into it."""

    path: Path
    provenance: dict[str, Any]


class RoundBankError(Exception):
    """``reason`` is the machine-readable slug, ``evidence`` its structured fields."""

    def __init__(self, reason: str, detail: str, *, evidence: Mapping[str, Any] | None = None) -> None:
        super().__init__(detail)
        self.reason = reason
        self.evidence = dict(evidence or {})


def _ssot_documents() -> tuple[tuple[str, Path], ...]:
    """``(banked filename, on-box path)`` for the four documents beside the bundle, both the reader's own."""
    from jasper.active_speaker.takes import round_inputs as reader  # lazy: reader imports this module

    return (
        (reader.DESIGN_DRAFT_FILENAME, reader.DRIVERS_DEFAULT_PATH),
        (reader.APPLIED_PROFILE_FILENAME, reader.APPLIED_PROFILE_DEFAULT_PATH),
        (reader.REPEAT_FLOOR_FILENAME, reader.REPEAT_FLOOR_DEFAULT_PATH),
        (reader.DECLARED_GEOMETRY_FILENAME, reader.DECLARED_GEOMETRY_DEFAULT_PATH),
    )


#: Another filesystem (EXDEV), or a non-root operator under Raspberry Pi OS's fs.protected_hardlinks=1 (EPERM/EACCES:
#: a link needs root, the file's owner, or write access to it).
_LINK_FALLBACK_ERRNOS = (errno.EXDEV, errno.EPERM, errno.EACCES)


def _link_or_copy(source: str, destination: str) -> None:
    """Hard-link the banked bundle: it is immutable once banked, so the link safely shares bytes with the
    (later-unlinked) sessions copy.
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
    from jasper.active_speaker.diagnosis.view_catalog import bookkeeping_views  # lazy: the view table imports NumPy
    from jasper.active_speaker.plan.programs import run_purposes  # lazy: bank-only program registry
    from jasper.active_speaker.takes.manifest import (  # lazy: measurement types
        RUN_MANIFEST_FILENAME, pointer_rows, view_sets,
    )
    from jasper.active_speaker.takes.round_inputs import (  # lazy: reader imports this banker
        files_by_set, round_artifact_dir,
    )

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
                from jasper.active_speaker.room.views import incumbent_room  # lazy: room analysis import cost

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
    """The JSON object a bank wrote at ``path``, or ``None`` when a cut lost or truncated it. ``provenance.json`` is a
    bank's last write, so a round without it was cut.
    """
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError):
        return None
    return document if isinstance(document, dict) else None


def cut_bundle() -> Path | None:
    """This box's newest session, for :func:`finish_round`, when its bank was cut. An older cut round stays as it is:
    banked now, it would rank as newer than the rounds measured after it.
    """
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
) -> BankedRound:
    """Bank one live session bundle and its SSOT documents into the campaign home.

    A banked round is never overwritten, and an ``open``/``proposal_ready`` session is refused: banking it would claim
    its round id mid-flight. An absent SSOT document is not banked: a partially banked round is a normal thing to
    read. A filesystem failure is not a refusal: the :class:`OSError` propagates.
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
    documents = _ssot_documents()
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
            if name not in kept and source.is_file():
                shutil.copy2(source, target / name)
        manifest, views = _bookkeeping(
            target, target / "bundle" / session_dir.name, view_runner,
        )
        from jasper.active_speaker.rounds.packet import write_round_packet  # lazy: packet imports this banker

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
    from jasper.active_speaker.refusals import exception_detail  # lazy: banking-only measurement imports
    from jasper.active_speaker.rounds.bookkeeping import run_bookkeeping  # lazy: banking-only view analysis

    try:
        # Browser completion and a concurrent CLI wait must serialize the whole packet write.
        with advisory_file_lock(bundle / ".round-packet.lock"):
            return bank_round(bundle, view_runner=run_bookkeeping), None
    except (OSError, ValueError, RoundBankError, EvidenceUnavailable) as exc:
        detail = exception_detail(exc)
        log_event(logging.getLogger(__name__), "active_speaker.round_packet_save_failed", level=logging.ERROR, detail=detail)
        return None, exc


def _catalog_row(round_dir: Path, packet: Mapping[str, Any], banked_at: float | None) -> dict[str, Any]:
    from jasper.active_speaker.takes.round_inputs import packet_purposes  # lazy: the reader's import cost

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
    from jasper.active_speaker.takes.manifest import view_sets  # lazy: measurement types
    from jasper.active_speaker.takes.round_inputs import (  # lazy: the reader's import cost
        SetTakes, read_run_manifest, round_inputs,
    )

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

    ``program`` keeps the rounds whose ``purposes`` hold it. ``sets`` maps each set id a view accepts to its selected
    take count; ``None`` when the run manifest cannot be read.
    """
    from jasper.active_speaker.takes.round_inputs import (  # lazy: the reader's import cost
        ROUND_INPUT_ERRORS, banked_rounds,
    )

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
    """The round ``ref`` names: a banked round id, a path, or else a unique start of a banked round id.

    :data:`REASON_ROUND_AMBIGUOUS` when the id is also another path here: ``./<id>`` names the path, the round's full
    path names the round.
    """
    from jasper.active_speaker.takes.round_inputs import round_stores  # lazy: the reader's import cost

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

