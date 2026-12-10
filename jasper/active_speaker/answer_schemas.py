# SPDX-FileCopyrightText: 2026 Jasper Curry
# SPDX-License-Identifier: Apache-2.0

"""The answer version of each tuning answer that no artifact row names (ADR-0387).

It imports nothing: ``jasper-round list`` reads its row, and must list a
Pi Zero's rounds without loading the view stack (ADR-0226).
"""

#: Keyed by command; a ``jts-tune`` verb's omits ``jts-tune``, and a view's ``jts-tune view``. A view that writes
#: an artifact answers under that artifact's row instead (ADR-0344 §4).
#: ``measure --mover arm`` answers under ``wait``'s row (ADR-0389).
ANSWER_SCHEMAS = {
    "view": "jts_view_list/1",
    "speaker-fit": "jts_speaker_fit/1",
    "repeat --set": "jts_repeat/1",
    "schema": "jts_prescription_contract/5",
    "check": "jts_prescription_judgement/5",
    "check --preview": "jts_prescription_preview/4",
    "check --preview --vary": "jts_prescription_preview_grid/6",
    "save": "jts_prescription_candidate/3",
    "status": "jts_tune_status/1",
    "status --round": "jts_tune_round_status/1",
    "status --rounds": "jts_tune_rounds/1",
    "fit": "jts_fit/1",
    "docs": "jts_tune_docs/1",
    "plan": "jts_plan/1",
    "plan --program": "jts_round_preflight/7",
    "measure": "jts_round_run/7",
    "wait": "jts_round_wait/2",
    "facts": "jts_round_facts/1",
    "apply": "jts_apply/1",
    "setup geometry": "jts_setup_geometry/1",
    "setup mic models": "jts_setup_mic_models/1",
    "setup mic": "jts_setup_mic/1",
    "setup profile": "jts_setup_profile/1",
    "note": "jts_note/1",
    "jasper-round list": "jts_round_list/2",
}
