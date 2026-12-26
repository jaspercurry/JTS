# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""The household's remembered measurement microphone.

One durable JSON record, ``/var/lib/jasper/correction/household_mic.json``, holds the mic and
calibration that most recently succeeded. :func:`save_household_mic` is its only writer.

No secrets land in the record: ``serial_hash`` is the same one-way hash the calibration record
carries, and ``serial_display`` is at most the raw serial's last 4 characters. The full serial
is never persisted here or in the calibration registry.

A capture carries the record as a ``setup.calibration`` reference, which
:func:`stored_setup_reference` mints and :func:`resolve_setup_calibration` turns back into a
``CalibrationRecord`` for the analysis.
"""
from __future__ import annotations

import json
import logging
import os
import re
import time
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from jasper.audio_measurement.calibration import (
    DEFAULT_CALIBRATION_DIR, SUPPORTED_MODELS, configured_calibration_root, find_stored_calibration_by_content_hash,
    load_calibration_record, model_label_aliases, parse_calibration_sensitivity,
)
from jasper.platform.atomic_io import atomic_write_text
from jasper.platform.log_event import log_event

if TYPE_CHECKING:
    from jasper.audio_measurement.calibration import MicSensitivity
    from jasper.audio_measurement.wired_capture import WiredMicDevice

logger = logging.getLogger(__name__)

DEFAULT_HOUSEHOLD_MIC_PATH = Path("/var/lib/jasper/correction/household_mic.json")
SCHEMA_VERSION = 1

_REQUIRED_STRING_FIELDS = (
    "model_key",
    "label",
    "calibration_id",
    "file_sha256",
    "orientation",
    "provider",
)


@dataclass(frozen=True)
class HouseholdMicRecord:
    """``calibration_id``/``file_sha256`` point back at the calibration persisted in
    ``jasper/audio_measurement/calibration.py``'s registry."""

    model_key: str
    label: str
    calibration_id: str
    file_sha256: str
    orientation: str
    provider: str
    serial_hash: str | None = None
    serial_display: str | None = None
    updated_at: float = 0.0
    schema: int = SCHEMA_VERSION

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": self.schema,
            "model_key": self.model_key,
            "label": self.label,
            "serial_hash": self.serial_hash,
            "serial_display": self.serial_display,
            "calibration_id": self.calibration_id,
            "file_sha256": self.file_sha256,
            "orientation": self.orientation,
            "provider": self.provider,
            "updated_at": self.updated_at,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> HouseholdMicRecord:
        """Raises ``ValueError`` on any drift."""
        if not isinstance(data, Mapping):
            raise ValueError("household mic record must be an object")
        if data.get("schema") != SCHEMA_VERSION:
            raise ValueError(
                f"unsupported household mic schema: {data.get('schema')!r}"
            )
        for key in _REQUIRED_STRING_FIELDS:
            value = data.get(key)
            if not isinstance(value, str) or not value:
                raise ValueError(f"household mic record missing/invalid {key!r}")
        serial_hash = data.get("serial_hash")
        serial_display = data.get("serial_display")
        updated_at = data.get("updated_at")
        return cls(
            model_key=str(data["model_key"]),
            label=str(data["label"]),
            calibration_id=str(data["calibration_id"]),
            file_sha256=str(data["file_sha256"]),
            orientation=str(data["orientation"]),
            provider=str(data["provider"]),
            serial_hash=str(serial_hash) if serial_hash else None,
            serial_display=str(serial_display) if serial_display else None,
            updated_at=(
                float(updated_at)
                if isinstance(updated_at, (int, float))
                and not isinstance(updated_at, bool)
                else 0.0
            ),
        )


def serial_display_from_raw(serial: str | None) -> str | None:
    """A last-4-characters display form; the raw serial is never persisted."""
    if not serial:
        return None
    stripped = re.sub(r"\s+", "", serial.strip())
    if not stripped:
        return None
    return stripped[-4:] if len(stripped) > 4 else stripped


def household_mic_from_calibration(
    record: Any,
    *,
    serial: str | None = None,
) -> HouseholdMicRecord:
    """``serial`` is the RAW serial of a vendor lookup, or ``None`` for an upload; it is not
    itself stored."""
    return HouseholdMicRecord(
        model_key=str(record.model),
        label=str(record.label),
        calibration_id=str(record.calibration_id),
        file_sha256=str(record.file_sha256),
        orientation=str(record.orientation),
        provider=str(record.provider),
        serial_hash=record.serial_hash,
        serial_display=serial_display_from_raw(serial),
        updated_at=time.time(),
    )


def read_household_mic(
    *, path: Path = DEFAULT_HOUSEHOLD_MIC_PATH,
) -> HouseholdMicRecord | None:
    """Fail-soft: a missing file is ``None``, silently (the normal state before a first
    measurement); a malformed or unreadable one is ``None`` with one WARN event."""
    try:
        raw = path.read_text()
    except FileNotFoundError:
        return None
    except OSError as exc:
        log_event(
            logger,
            "correction.household_mic_invalid",
            level=logging.WARNING,
            path=str(path),
            reason=type(exc).__name__,
        )
        return None
    try:
        data = json.loads(raw)
        return HouseholdMicRecord.from_dict(data)
    except (ValueError, TypeError, json.JSONDecodeError) as exc:
        log_event(
            logger,
            "correction.household_mic_invalid",
            level=logging.WARNING,
            path=str(path),
            reason=type(exc).__name__,
        )
        return None


def write_household_mic(
    record: HouseholdMicRecord, *, path: Path = DEFAULT_HOUSEHOLD_MIC_PATH,
) -> None:
    """World-readable: the record carries no secrets. Raises ``OSError`` on failure."""
    atomic_write_text(
        path,
        json.dumps(record.to_dict(), indent=2, sort_keys=True) + "\n",
        mode=0o644,
    )


def household_mic_path() -> Path:
    return Path(
        os.environ.get(
            "JASPER_CORRECTION_HOUSEHOLD_MIC_PATH", str(DEFAULT_HOUSEHOLD_MIC_PATH),
        )
    )


def save_household_mic(record: Any, *, serial: str | None = None) -> None:
    """Persist a just-established calibration as the household's default measurement mic.

    Called only where a calibration is NEWLY established (``jts-tune setup mic fetch`` and
    ``upload``), never by a caller that merely loads one. A different mic than the remembered
    one replaces the record.

    Fail-soft: a write failure must never block the calibration that triggered it.
    """
    path = household_mic_path()
    try:
        new_record = household_mic_from_calibration(record, serial=serial)
        previous = read_household_mic(path=path)
        write_household_mic(new_record, path=path)
    except (OSError, ValueError, TypeError) as exc:
        log_event(
            logger,
            "correction.household_mic_write_failed",
            level=logging.WARNING,
            exc_info=True,
            path=str(path),
            reason=type(exc).__name__,
        )
        return
    # A replace is any change of mic IDENTITY: the model, or a different physical unit
    # (serial_hash) of the same model. The hashes stay out of the log line: they are stable
    # per-unit identifiers.
    changed: list[str] = []
    if previous is not None:
        if previous.model_key != new_record.model_key:
            changed.append("model")
        if previous.serial_hash != new_record.serial_hash:
            changed.append("serial")
    if previous is not None and changed:
        log_event(
            logger,
            "correction.household_mic_replaced",
            old_model=previous.model_key,
            new_model=new_record.model_key,
            changed="+".join(changed),
        )
    else:
        log_event(
            logger,
            "correction.household_mic_saved",
            model=new_record.model_key,
        )


def resolve_household_mic_calibration(
    record: HouseholdMicRecord,
    *,
    root: Path | None = None,
) -> Any | None:
    """Resolve the household record's ``calibration_id`` back to the stored
    ``CalibrationRecord``: by ID, then by content hash. ``None`` when neither resolves, so a
    stale calibration leaves a take uncalibrated instead of stopping it.
    """
    calibration_root = root if root is not None else DEFAULT_CALIBRATION_DIR
    try:
        return load_calibration_record(record.calibration_id, root=calibration_root)
    except FileNotFoundError:
        pass
    except (OSError, ValueError, KeyError, TypeError) as exc:
        # A metadata file that EXISTS and cannot be used: unreadable (a root-written 0600 file
        # under a group-readable root), malformed, or missing/mistyping a required field. Fall
        # through to the content-hash lookup, and journal one line: the alternative is
        # measuring uncalibrated with no trace.
        log_event(
            logger,
            "correction.calibration_unresolvable",
            level=logging.WARNING,
            path=str(getattr(exc, "filename", None) or calibration_root),
            reason=type(exc).__name__,
        )
    return find_stored_calibration_by_content_hash(
        file_sha256=record.file_sha256, root=calibration_root,
    )


def resolved_household_mic() -> tuple[HouseholdMicRecord, Any] | None:
    """The household default and its calibration, or ``None`` unless both resolve."""
    household = read_household_mic(path=household_mic_path())
    if household is None:
        return None
    resolved = resolve_household_mic_calibration(
        household, root=configured_calibration_root()
    )
    if resolved is None:
        return None
    return household, resolved


def _record_sensitivity(calibration: Any) -> MicSensitivity | None:
    """``None`` when no calibration can be read, and the caller refuses: a guessed sensitivity would silently mis-scale
    every SPL decision."""
    try:
        text = Path(calibration.raw_path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    return parse_calibration_sensitivity(text)


def household_sensitivity() -> MicSensitivity | None:
    """The household record's own sensitivity, not checked against a plugged-in microphone (for display)."""
    found = resolved_household_mic()
    return None if found is None else _record_sensitivity(found[1])


def resolved_household_sensitivity(device: WiredMicDevice) -> MicSensitivity | None:
    """``None`` when the household calibration is known to be for a different mic model."""
    found = resolved_household_mic()
    if found is None or _wrong_mic(found[1], {"label": device.model_label}) is not None:
        return None
    return _record_sensitivity(found[1])


def _label_token(value: str) -> str:
    """Comparison key: ``"UMIK-2 (2752:002b)"`` and an alias ``"umik-2"`` match regardless of
    casing, hyphenation, or the USB descriptor suffix the OS appends."""
    return re.sub(r"[^a-z0-9]", "", value.lower())


def _wrong_mic(record: Any, device: Mapping[str, Any] | None) -> str | None:
    """Why ``record``'s calibration is for a DIFFERENT mic than ``device``, or ``None``.

    A wrong mic's curve corrupts the measurement (a Dayton iMM-6C capture once silently
    carried a remembered UMIK-2 calibration).

    Conservative, never a fuzzy guess: it trips only when the device's label matches a
    DIFFERENT registered model's aliases than the record's own. An unrecognized model on
    either side, or a label that matches nothing, is not a mismatch.
    """
    model_key = str(getattr(record, "model", "") or "")
    if model_key not in SUPPORTED_MODELS:
        return None
    label = ""
    if isinstance(device, Mapping):
        label = str(device.get("label") or "")
    if not label:
        return None
    token = _label_token(label)
    if any(_label_token(alias) in token for alias in model_label_aliases(model_key)):
        return None
    for other_key, spec in SUPPORTED_MODELS.items():
        if other_key == model_key:
            continue
        if any(
            _label_token(alias) in token
            for alias in model_label_aliases(other_key)
        ):
            mismatch = (
                f'stored calibration is for "{SUPPORTED_MODELS[model_key]["label"]}" '
                f'but the captured device "{label}" looks like a '
                f'"{spec["label"]}"'
            )
            log_event(
                logger,
                "correction.calibration_device_identity_mismatch",
                level=logging.WARNING,
                stored_model=model_key,
                device_label=label[:160],
                reason=mismatch,
            )
            return mismatch
    return None


def stored_setup_reference() -> Mapping[str, Any] | None:
    """The calibration reference a capture carries in its ``setup``, or ``None`` when no
    household calibration resolves. The identity comes from the household record, never from
    the USB serial: a real UMIK-2 reports the generic "00000".
    """
    found = resolved_household_mic()
    if found is None:
        return None
    household, calibration = found
    return {
        "calibration": {
            "mode": "stored", "calibration_id": calibration.calibration_id, "model": household.model_key,
        }
    }


def resolve_setup_calibration(
    setup: Mapping[str, Any] | None,
    *,
    device: Mapping[str, Any] | None = None,
    root: Path | None = None,
    path: Path = DEFAULT_HOUSEHOLD_MIC_PATH,
) -> Any | None:
    """Materialize a capture's ``setup.calibration`` reference as a record.

    ``None`` when there is no reference, or one declaring no calibration.

    ``device`` is the capture's REALIZED input device. The household never re-selects a mic
    for a reference, so a different physical mic can ride a stale pairing: a detected mismatch
    is journalled and answered ``None``.

    A reference naming a calibration that is no longer on disk raises ``ValueError``: a stale
    claim, not a household that chose nothing.
    """
    calibration = setup.get("calibration") if isinstance(setup, Mapping) else None
    if not isinstance(calibration, Mapping):
        return None
    mode = str(calibration.get("mode") or "none").strip()
    if mode in ("", "none"):
        return None
    if mode != "stored":
        raise ValueError(f"unknown calibration mode: {mode}")
    calibration_id = str(calibration.get("calibration_id") or "").strip()
    if not calibration_id:
        raise ValueError("calibration_id is required for a stored calibration")
    # The household's own file_sha256, when the id still matches the current record, gives
    # resolution its content-hash fallback.
    previous = read_household_mic(path=path)
    if previous is not None and previous.calibration_id != calibration_id:
        previous = None
    candidate = HouseholdMicRecord(
        model_key=str(calibration.get("model") or "").strip(),
        label=str(calibration.get("model") or "").strip() or "Stored microphone",
        calibration_id=calibration_id,
        file_sha256=previous.file_sha256 if previous is not None else "",
        orientation="unknown",
        provider="stored",
    )
    resolved = resolve_household_mic_calibration(candidate, root=root)
    if resolved is None:
        raise ValueError(
            "the remembered microphone calibration is no longer available; "
            "set it up again"
        )
    return resolved if _wrong_mic(resolved, device) is None else None
