# SPDX-FileCopyrightText: 2026 Jasper Curry
# SPDX-License-Identifier: Apache-2.0

"""The answer version of each tuning answer that no artifact row names (ADR-0387).

It imports nothing: ``jasper-round list|show`` read their rows, and must list a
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
    "plan": "jts_plan/1",
    "plan --program": "jts_round_preflight/7",
    "measure": "jts_round_run/7",
    "wait": "jts_round_wait/2",
    "jasper-round apply": "jts_round_apply/1",
    "jasper-round reset": "jts_round_reset/1",
    "jasper-round list": "jts_round_list/2",
    "jasper-round show": "jts_round_show/3",
}
