# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""The jasper-doctor output contract (ADR-0233 rule 3).

The row shape, the status vocabulary, and the harness-generated reason codes
— everything a *consumer* of a doctor report needs. Free of any
`jasper.cli.doctor` import, and of any non-stdlib dependency, so
jasper-control can build and count contract rows without dragging in the
check package, whose ``__init__`` imports every domain module.
"""
from __future__ import annotations

from dataclasses import dataclass, field

from jasper.platform.secret_redaction import redact_secrets

CHECK_STATUSES = frozenset({"ok", "warn", "fail", "skipped"})

# Reason codes for rows NO check produced — synthesized by the doctor
# harness or by jasper-control around a report it did not run itself.
REASON_CHECK_CRASHED = "check_crashed"

REASON_CHECK_TIMED_OUT = "check_timed_out"

REASON_MODULE_IMPORT_FAILED = "module_import_failed"

REASON_NOT_INSTALLED = "not_installed_for_profile"

REASON_CONFIG_ERROR = "config_error"

REASON_DOCTOR_CRASHED = "doctor_crashed"

REASON_SNAPSHOT_PENDING = "snapshot_pending"

REASON_SNAPSHOT_UNAVAILABLE = "snapshot_unavailable"

REASON_REFRESH_FAILED = "refresh_failed"

# A row the harness did not run because a row it `needs=` failed; its
# evidence carries `blocked_by` = that row's id. See ADR-0488.
REASON_BLOCKED = "blocked_by_failed_check"

# A row's `detail` is one line; the harness truncates past this. See ADR-0488.
DETAIL_MAX_CHARS = 200

# Must match the `--out` literal in deploy/systemd/jasper-doctor-json.service.
DOCTOR_RESULT_PATH = "/run/jasper-control/doctor-result.json"


@dataclass
class CheckResult:
    name: str
    # One of CHECK_STATUSES. Choosing between `ok` and `skipped` for a check
    # that did no work is a decision procedure over what was OBSERVED:
    #   - intentionally off by operator intent (a disabled provider, grouping
    #     off): `ok` with a reason — the off state WAS observed and is the
    #     correct state;
    #   - the role or hardware makes the check inapplicable on this box (a
    #     streambox with no mic, no USB gadget): `skipped`;
    #   - the evidence source is unreachable — a probe that could not run,
    #     an absent source, a timeout with no partial reading (no systemd, an
    #     unreadable statefile): nothing was observed, so it's `skipped`
    #     even for what would otherwise be a `warn` or `fail`.
    # `skipped` counts toward neither fails nor warns and renders dim.
    status: str
    detail: str = ""
    # True when THIS result's meaning is "the speaker emits nothing right
    # now". Only a check that can prove that sets it. Legal on a `warn` or a
    # `fail` only (a result claiming silence while reporting `ok`
    # contradicts itself); it makes the summary LEAD with the silence and
    # changes neither severity nor exit code.
    speaker_silent: bool = False
    # Machine-stable snake_case code naming WHICH branch produced this
    # result — required on every warn/fail, optional on ok/skipped. `detail`
    # is the human sentence and its wording may change freely; `reason` is
    # what tests and other automation pin. Each domain module declares its
    # own closed vocabulary as module-level REASON_* constants.
    reason: str = ""
    applied_identity: dict[str, str | None] | None = None
    # Filled by the doctor harness from the registered check; a check leaves
    # them empty. See ADR-0488.
    id: str = ""
    module: str = ""
    # Flat measured values; units ride in the key names (`age_ms`).
    evidence: dict[str, str | int | float | bool | None] = field(
        default_factory=dict,
    )
    # The next command or action; empty on an ok row.
    remedy: str = ""
    # The systemd unit this row is about.
    unit: str | None = None

    def __post_init__(self) -> None:
        if self.status not in CHECK_STATUSES:
            raise ValueError(f"invalid check status: {self.status!r}")
        if self.status in ("warn", "fail") and not self.reason:
            raise ValueError(f"{self.status} result needs a reason: {self.name!r}")
        if self.speaker_silent and self.status not in ("warn", "fail"):
            raise ValueError(
                f"speaker_silent needs a warn/fail status: {self.name!r}"
            )
        if self.detail:
            self.detail = redact_secrets(self.detail)
        if self.remedy:
            self.remedy = redact_secrets(self.remedy)
        self.evidence = {
            k: redact_secrets(v) if isinstance(v, str) else v
            for k, v in self.evidence.items()
        }


def check_row(result: CheckResult) -> dict:
    """One row of the flat /system-diagnostics schema.

    ``detail`` is already redacted by ``CheckResult.__post_init__`` — the
    one point every row (including a crash row) passes through on its way
    to ``jasper-doctor --json`` and jasper-control's
    ``/system/diagnostics``.
    """
    return {
        "id": result.id,
        "module": result.module,
        "name": result.name,
        "status": result.status,
        "detail": result.detail,
        "reason": result.reason,
        "speaker_silent": result.speaker_silent,
        "evidence": dict(result.evidence),
        "remedy": result.remedy,
        "unit": result.unit,
        **({"applied_identity": result.applied_identity} if result.applied_identity is not None else {}),
    }


def summarize(results: list[CheckResult]) -> dict:
    """The report-level counts: `fails`, `warns`, `speaker_silent`.

    `speaker_silent` has the same warn/fail-only scope the field itself
    does, which `CheckResult.__post_init__` already enforces."""
    return {
        "fails": sum(1 for r in results if r.status == "fail"),
        "warns": sum(1 for r in results if r.status == "warn"),
        "speaker_silent": any(r.speaker_silent for r in results),
    }
