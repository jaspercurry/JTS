# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""One vocabulary per question, and no second declaration of one."""
from __future__ import annotations

import ast
from pathlib import Path
from typing import get_args

from jasper.active_speaker.diagnosis import feature_verdicts as feature_classification
from jasper.audio_measurement.response import snr_policy
from jasper.audio_measurement.response.quality_model import TRUST_UNAVAILABLE, TrustLevel
_REPO = Path(__file__).resolve().parent.parent
_JASPER = _REPO / "jasper"

_TRUST_WORDS = frozenset(get_args(TrustLevel))

#: The canonical sets, by the name a redeclaration would be re-declaring.
_CANONICAL_SETS = {
    "TrustLevel": _TRUST_WORDS,
}


def test_the_no_evidence_slot_is_not_a_trust_level() -> None:
    """"We did not measure this" is not a low reading."""
    assert TRUST_UNAVAILABLE not in _TRUST_WORDS


def test_the_no_evidence_slot_keeps_its_published_spelling() -> None:
    """``TRUST_UNAVAILABLE``'s VALUE is a wire contract, not an internal name."""
    assert TRUST_UNAVAILABLE == "unavailable"


def _literal_word_sets(tree: ast.AST) -> list[frozenset[str]]:
    """Every ``Literal["a", "b", ...]`` in one module, as its member set."""
    out: list[frozenset[str]] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Subscript):
            continue
        target = node.value
        name = (
            target.attr if isinstance(target, ast.Attribute)
            else target.id if isinstance(target, ast.Name)
            else None
        )
        if name != "Literal":
            continue
        index = node.slice
        elements = index.elts if isinstance(index, ast.Tuple) else [index]
        words = {
            element.value for element in elements
            if isinstance(element, ast.Constant) and isinstance(element.value, str)
        }
        if words:
            out.append(frozenset(words))
    return out


def test_no_module_redeclares_a_canonical_word_set() -> None:
    """Only quality_model may DECLARE these words; everyone else imports them."""
    owner = "jasper/audio_measurement/response/quality_model.py"
    offenders: dict[str, list[str]] = {}
    for path in sorted(_JASPER.rglob("*.py")):
        rel = path.relative_to(_REPO).as_posix()
        if rel == owner:
            continue
        try:
            tree = ast.parse(path.read_text())
        except (SyntaxError, UnicodeDecodeError):  # pragma: no cover
            continue
        for words in _literal_word_sets(tree):
            for canonical_name, canonical in _CANONICAL_SETS.items():
                if words == canonical:
                    offenders.setdefault(rel, []).append(canonical_name)
    assert offenders == {}, (
        "these modules re-declare a vocabulary quality_model already owns; "
        f"import the alias instead: {offenders}"
    )


def test_an_unknown_confidence_is_kept_verbatim() -> None:
    """An unrecognised string is kept verbatim: it is evidence about who
    wrote the artifact, and repairing it would erase that."""
    banked = {
        "hz": 1037.0,
        "classification": feature_classification.DEFECT_BOOSTABLE,
        "confidence": "extremely-confident",
    }
    verdict = feature_classification.read_feature_verdicts([banked])[0]
    assert verdict.confidence == "extremely-confident"


def test_the_snr_refusal_rank_is_deliberately_a_different_vocabulary() -> None:
    """``snr_policy``'s rank must NOT be folded into :data:`TrustLevel`."""
    rank_words = set(snr_policy._VERDICT_RANK)
    assert rank_words.isdisjoint(_TRUST_WORDS), (
        "the SNR refusal rank started sharing words with the trust vocabulary "
        f"— overlap: {sorted(rank_words & _TRUST_WORDS)}"
    )
    assert "reduced" in rank_words and "insufficient" in rank_words


