# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""The jasper-doctor output contract (ADR-0233 rule 3).

The row shape, the status vocabulary, and the harness-generated reason codes.
Imports nothing from `jasper.cli.doctor`, whose ``__init__`` pulls in every domain
module, so jasper-control can build and count rows cheaply.
"""
from __future__ import annotations

from dataclasses import dataclass, field

from jasper.platform.secret_redaction import redact_secrets

CHECK_STATUSES = frozenset({"ok", "warn", "fail", "skipped"})

# Reason codes for rows NO check produced.
REASON_CHECK_CRASHED = "check_crashed"

REASON_CHECK_TIMED_OUT = "check_timed_out"

REASON_MODULE_IMPORT_FAILED = "module_import_failed"

REASON_NOT_INSTALLED = "not_installed_for_profile"

REASON_CONFIG_ERROR = "config_error"

REASON_DOCTOR_CRASHED = "doctor_crashed"

REASON_SNAPSHOT_PENDING = "snapshot_pending"

REASON_SNAPSHOT_UNAVAILABLE = "snapshot_unavailable"

REASON_REFRESH_FAILED = "refresh_failed"

# A row a failed `needs=` row kept from running; its evidence carries
# `blocked_by` = that row's id. See ADR-0488.
REASON_BLOCKED = "blocked_by_failed_check"

# Must match the `--out` literal in deploy/systemd/jasper-doctor-json.service.
DOCTOR_RESULT_PATH = "/run/jasper-control/doctor-result.json"


@dataclass
class CheckResult:
    name: str
    # One of CHECK_STATUSES. For a check that did no work, `ok` or `skipped`
    # depends on what was OBSERVED:
    #   - off by operator intent (a disabled provider, grouping off): `ok` with a
    #     reason, because the off state WAS observed and is the correct state;
    #   - the role, the hardware or the setup makes the check inapplicable on this
    #     box (a streambox with no mic, no USB gadget): `skipped`;
    #   - the evidence source is unreachable (no systemd, an unreadable statefile,
    #     a timeout with no partial reading): `skipped`, even for what would
    #     otherwise be a `warn` or `fail`.
    # `skipped` counts toward neither fails nor warns and renders dim.
    status: str
    detail: str = ""
    # True when THIS result means "the speaker emits nothing right now"; only a
    # check that can prove that sets it, on a `warn` or a `fail`. It makes the
    # summary LEAD with the silence and changes neither severity nor exit code.
    speaker_silent: bool = False
    # Machine-stable snake_case code naming WHICH branch produced this result,
    # required on every warn/fail. Tests and automation pin this, never `detail`.
    # Each domain module declares its own REASON_* constants.
    reason: str = ""
    applied_identity: dict[str, str | None] | None = None
    # Filled by the doctor harness; a check leaves them empty. See ADR-0488.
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
    """One row of the flat /system/diagnostics schema. ``CheckResult`` has already
    redacted ``detail``."""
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
    """The report-level counts."""
    return {
        "fails": sum(1 for r in results if r.status == "fail"),
        "warns": sum(1 for r in results if r.status == "warn"),
        "speaker_silent": any(r.speaker_silent for r in results),
    }
