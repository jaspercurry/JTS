# SPDX-FileCopyrightText: 2026 Jasper Curry
# SPDX-License-Identifier: Apache-2.0

"""Banked candidate identity and retention."""
import json
import logging
from pathlib import Path

import pytest

from jasper.active_speaker.tune.bank import (
    CandidateBankRefusal, banked_candidates, find_banked_candidate, named_candidate_fingerprint,
)
from jasper.platform.id_prefix import ID_AMBIGUOUS
from tests._log_events import event_fields
from tests.active_speaker.tune.test_active_speaker_measured_crossover_candidate import _candidate

BUNDLE = "bundle0000aa"
CAPTURE = "capture-session-1"


@pytest.fixture
def bank(tmp_path, monkeypatch):
    root = tmp_path / "sessions"
    monkeypatch.setattr("jasper.active_speaker.state_paths.sessions_dir", lambda: root)
    return root


def _publish(root: Path, candidate, *, bundle=BUNDLE, capture=CAPTURE) -> Path:
    path = (
        root / bundle / "evidence" / "v1" / "artifacts"
        / "crossover_v2" / capture / "candidate.json"
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(candidate.to_dict()), encoding="utf-8")
    return path


def test_default_candidate_lookup_survives_live_session_retention(bank):
    candidate = _candidate()
    live = _publish(bank, candidate)
    saved = _publish(bank.parent / "campaigns" / "round-1" / "bundle", candidate)
    assert [row.fingerprint for row in banked_candidates()] == [candidate.fingerprint]
    assert find_banked_candidate(candidate.fingerprint).path == saved
    live.unlink()
    for index in range(65):
        _publish(bank, _candidate(program_id=f"new-{index}"), bundle=f"new-{index:03}")
    assert len(banked_candidates()) == 66
    assert saved.is_file()
    assert find_banked_candidate(candidate.fingerprint).path == saved



@pytest.mark.parametrize("fault,code", [("missing", "not_found"), ("tampered", "not_found"),
                                        ("empty", "fingerprint_required")])
def test_bank_refuses_an_unresolved_identity(bank, fault, code):
    candidate = _candidate()
    if fault != "missing":
        path = _publish(bank, candidate)
        if fault == "tampered":
            raw = json.loads(path.read_text())
            raw["role_attenuations_db"]["tweeter"] -= 1.
            path.write_text(json.dumps(raw))
    with pytest.raises(CandidateBankRefusal) as refusal:
        find_banked_candidate("" if fault == "empty" else candidate.fingerprint)
    assert refusal.value.code == code


def _two_sharing_a_start() -> tuple:
    """Two candidates whose fingerprints share their first four characters."""
    seen = {}
    for index in range(4096):
        candidate = _candidate(program_id=f"p{index}")
        if (other := seen.setdefault(candidate.fingerprint[:4], candidate)) is not candidate:
            return other, candidate
    raise AssertionError("no two fingerprints share a start")


@pytest.mark.parametrize("typed", ["unique", "full", "ambiguous", "short"])
def test_a_fingerprint_resolves_by_a_unique_start(bank, typed):
    one, two = _two_sharing_a_start()
    for index, candidate in enumerate((one, two)):
        _publish(bank, candidate, bundle=f"bundle{index}")
    shared = next(n for n in range(64) if one.fingerprint[n] != two.fingerprint[n])
    text = {"unique": one.fingerprint[:shared + 1], "full": one.fingerprint,
            "ambiguous": one.fingerprint[:4], "short": one.fingerprint[:3]}[typed]
    if typed in ("unique", "full"):
        assert named_candidate_fingerprint(text) == one.fingerprint
        return
    with pytest.raises(CandidateBankRefusal) as refusal:
        named_candidate_fingerprint(text)
    assert (refusal.value.code, refusal.value.evidence) == (
        (ID_AMBIGUOUS, {"matches": sorted([one.fingerprint, two.fingerprint]), "match_count": 2})
        if typed == "ambiguous" else ("not_found", {}))


def test_a_library_lookup_stays_exact(bank):
    """Only a typed edge expands a start; a lookup by a start is not found."""
    candidate = _candidate()
    _publish(bank, candidate)
    with pytest.raises(CandidateBankRefusal) as refusal:
        find_banked_candidate(candidate.fingerprint[:12])
    assert refusal.value.code == "not_found"


@pytest.mark.parametrize("live_bundle", [
    pytest.param("live-only", id="two-lineages"),
    pytest.param("banked-round", id="bank-round-copy"),
])
def test_copies_sharing_a_fingerprint_resolve_to_the_campaign_store(bank, caplog, live_bundle):
    """R2-F15: the fingerprint hashes the whole candidate, so every copy that
    carries it is one candidate, not an ambiguity.
    """
    caplog.set_level(logging.INFO, logger="jasper.active_speaker.tune.bank")
    candidate = _candidate()
    _publish(bank, candidate, bundle=live_bundle)
    campaign = _publish(
        bank.parent / "campaigns" / "round-1" / "bundle", candidate, bundle="banked-round",
    )
    assert find_banked_candidate(candidate.fingerprint).path == campaign
    fields = event_fields(caplog, "correction.crossover_v2_banked_candidate_found")
    lineages = {f"{live_bundle}/{CAPTURE}", f"banked-round/{CAPTURE}"}
    assert sorted(fields["lineages"].split(",")) == sorted(lineages)
