# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""``jts-tune setup profile``: review, through the wizard API, what the /sound/ page's Save to speaker applies.

The composer retains the banked tune or starts from the declared crossover.
See ADR-0312.
"""

from __future__ import annotations

import argparse
from collections.abc import Mapping
from typing import Any

from jasper.active_speaker.answer_schemas import ANSWER_SCHEMAS
from jasper.active_speaker.tuning_calls import tune_call
from jasper.active_speaker.wizard_client import WizardClient
from jasper.platform.json_fields import as_float

from ._refusal import EXIT_UNREADABLE, answer, failed
from .round import connection_args

#: The basic-profile door at its EXTERNAL path. nginx's ``location
#: /sound/speaker/`` proxies to jasper-web on ``127.0.0.1:8784/`` with the
#: prefix stripped (deploy/nginx-jasper.conf), which is why the backend's own
#: ``/active-speaker/...`` routes are reached with this prefix and not without
#: it. The ``/sound/speaker/crossover/`` pages next door are a LONGER nginx
#: prefix and a DIFFERENT daemon (jasper-correction-web, :8770).
REVIEW_PATH = "/sound/speaker/active-speaker/baseline-profile"

#: No answer to read. The same slug ``jasper-round`` publishes for the same
#: condition, so one round trip lost is one word whichever tool made it.
ANSWER_LOST = "answer_lost"


def _trims(corrections: Any) -> dict[str, dict[str, Any]]:
    if not isinstance(corrections, Mapping):
        return {}
    out = {
        str(role): {
            "gain_db": as_float(entry.get("gain_db")),
            "delay_ms": as_float(entry.get("delay_ms")),
            "inverted": bool(entry.get("inverted")),
        }
        for role, entry in corrections.items()
        if isinstance(entry, Mapping)
    }
    return dict(sorted(out.items()))


def _summary(profile: Mapping[str, Any]) -> dict[str, Any]:
    """The three facts that make a profile basic, plus the trims it carries.

    Read off the payload rather than asserted: a door that ever started
    emitting linearization here should print that, not the word this tool
    expected.
    """
    linearization = profile.get("linearization")
    blend = profile.get("blend_correction")
    roles = sorted(linearization) if isinstance(linearization, Mapping) else []
    blend_count = len(blend) if isinstance(blend, list) else 0
    owner = str(profile.get("tuning_owner") or "")
    return {
        "candidate_fingerprint": str(profile.get("candidate_fingerprint") or ""),
        # Not ``status``: on a tuning answer that key marks a refusal.
        "profile_status": str(profile.get("status") or ""),
        "tuning_owner": owner,
        "linearization_roles": roles,
        "blend_correction_count": blend_count,
        "structure_and_trim_only": not roles and not blend_count and owner == "manual",
        "trims": _trims(profile.get("corrections")),
    }


def _issues(profile: Mapping[str, Any]) -> list[dict[str, str]]:
    raw = profile.get("issues")
    return [
        {
            "severity": str(issue.get("severity") or ""),
            "code": str(issue.get("code") or ""),
            "message": str(issue.get("message") or ""),
            # Absent unless the door sent one: this record is also the CLI's
            # machine-readable answer, and an empty key would be noise in it.
            **({"detail": str(issue["detail"])} if issue.get("detail") else {}),
        }
        for issue in (raw if isinstance(raw, list) else [])
        if isinstance(issue, Mapping)
    ]


def _cmd_review(args: argparse.Namespace) -> int:
    wizard = WizardClient(host_header=args.hostname, base_url=args.base_url)
    status, profile = wizard.get_json(REVIEW_PATH)
    if status != 200 or not isinstance(profile, dict):
        lost = f"{f'HTTP {status}' if status else 'no response'}: {str(profile).strip()[:200]}"
        return failed(EXIT_UNREADABLE, ANSWER_LOST, {"path": REVIEW_PATH, "detail": lost})
    return answer("setup profile", schema=ANSWER_SCHEMAS["setup profile"], subject={}, parameters={}, line="",
                  **_summary(profile), issues=_issues(profile),
                  next=[{"call": tune_call("status", installed=True),
                         "why": "nothing was applied; Save to speaker on the speaker page applies this"}])


def add_parser(sub: argparse._SubParsersAction) -> None:
    review = sub.add_parser(
        "profile",
        help="what Save to speaker applies: the current candidate with its tuning layers, or without an applied "
             "candidate the saved profile or the declared crossover. Nothing is applied.",
    )
    connection_args(review)
    review.set_defaults(func=_cmd_review, command="profile")
