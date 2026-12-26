# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

import pytest

from jasper.active_speaker.run import retakes as admission


@pytest.mark.parametrize("charges", [["speaker"] * 2, ["operator", "speaker"], ["operator"] * 2])
def test_one_ledger_bounds_charges_and_reports_the_same_remaining_work(charges):
    """A placement's takes after its first stop at two, of any charge (ADR-0422)."""
    ledger = admission.SlotAttempts(admitted=100)
    assert ledger.left() == 2
    for charge in charges:
        assert ledger.can_retry(charge)
        ledger.spend(charge)
    spent = (ledger.left(), ledger.by_household, ledger.by_speaker)
    assert spent == (0, charges.count("operator"), charges.count("speaker"))
    for charge in ("operator", "speaker"):
        assert not ledger.can_retry(charge)
        with pytest.raises(admission.AttemptOverspendError):
            ledger.spend(charge)
    assert (ledger.left(), ledger.by_household, ledger.by_speaker) == spent


def test_a_zero_attempt_ledger_gets_a_free_first_attempt():
    """A pose's first take is admitted even with no retries left."""
    ledger = admission.SlotAttempts(by_household=admission.MAX_EXTRA_ATTEMPTS_PER_POSITION)
    assert ledger.can_admit("operator")
    ledger.admit()
    assert (ledger.admitted, ledger.by_household) == (1, admission.MAX_EXTRA_ATTEMPTS_PER_POSITION)
    assert not ledger.can_admit("operator")
