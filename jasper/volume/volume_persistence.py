# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Persist + restore the speaker's volume setting across daemon restarts.

- `listening_level` (0-100): the canonical user-facing volume that "volume up",
  "set volume to 50%" and remote-knob ticks drive.
- `main_volume_db`: the CamillaDSP setting captured for boot restore. The
  coordinator (`jasper/volume/volume_coordinator.py`) pins it at 0 dB during
  Spotify's push-mode playback (no double attenuation) and tracks
  `listening_level` otherwise.
- `pre_mute_level` + `mute_token`: the temporary-mute latch and its transition
  identity. The token lets a different process tell a stale pre-mute renderer
  observation from a later user change after that exact mute has reached the
  renderer. A record with one and not the other loads unmuted.

Soft regression at boot: a saved `listening_level` older than 30 min is clamped
into [20%, 70%], so last night's 90% is not a blast in the morning.

JSON, atomic tmp+rename, `"version": 2`. A record without a valid
`listening_level` loads it as None, and boot applies the first-boot default.

While the SD card refuses the record (full or read-only), a spare copy in RAM
carries it, so that the level survives the next read. The first write that the
card takes removes the spare, and a reboot does too. `revision` says which of the
two is newer; the clock cannot, because the Pi has no RTC and can start behind the
record after a power cut.
"""
from __future__ import annotations

import json
import logging
import os
from contextlib import asynccontextmanager, contextmanager, suppress
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from jasper.platform.atomic_io import (
    advisory_file_lock,
    advisory_file_lock_async,
    atomic_write_text,
)
from jasper.volume.volume_curve import db_to_percent, percent_to_db
from jasper.camilla.volume_floor import VOLUME_CEILING_DB, VOLUME_FLOOR_MIN_DB

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class VolumeRecord:
    main_volume_db: float
    updated_at: datetime
    # main_volume is derived from this, or pinned at 0 dB while a push-mode
    # source is active.
    listening_level: int | None = None
    # When a user or an observed source slider last touched the volume; the
    # boot regression measures staleness from it.
    last_used_at: datetime | None = None
    # The level to restore while muted; None = not muted. Persisted because
    # jasper-control builds a coordinator per HTTP call. initialize() clears
    # it: mute state is per session.
    pre_mute_level: int | None = None
    # Identity of one temporary mute: the observer confirms renderer zero
    # against it before a later nonzero observation counts as user intent.
    mute_token: str | None = None
    # One more than the record that this one replaced.
    revision: int = 0


class VolumePersistence:
    """Atomic on-disk persistence of speaker volume."""

    DEFAULT_PATH = "/var/lib/jasper/speaker_volume.json"
    # tmpfs; deploy/tmpfiles/jts-volume.conf owns its mode and group. Not /run:
    # ProtectSystem=strict makes that read-only for the daemons.
    SPARE_DIR = Path("/dev/shm/jts-volume")

    def __init__(self, path: str | None = None) -> None:
        self._path = Path(path or self.DEFAULT_PATH)
        self._spare_path = self.SPARE_DIR / self._path.name
        self._state_lock_path = self._path.with_name(f".{self._path.name}.lock")
        self._operation_lock_path = self._path.with_name(
            f".{self._path.name}.operation.lock",
        )
        # All persisted fields, so a write of one field does not lose another.
        self._current_main_volume_db: float | None = None
        self._current_listening_level: int | None = None
        self._current_last_used_at: datetime | None = None
        self._current_pre_mute_level: int | None = None
        self._current_mute_token: str | None = None
        self._current_revision = 0
        self._state_transaction_depth = 0

    @property
    def path(self) -> Path:
        return self._path

    @contextmanager
    def _state_update(self):
        """Serialize one fresh read-modify-write across daemon processes."""
        if self._state_transaction_depth > 0:
            yield
            return
        with advisory_file_lock(
            self._state_lock_path,
        ):
            self._state_transaction_depth += 1
            try:
                self.load()
                yield
            finally:
                self._state_transaction_depth -= 1

    @asynccontextmanager
    async def operation_lock(self):
        """Serialize source-changing volume intents across all daemons.

        This lease may span a slow Spotify actuator, so it is separate from the
        tiny state-file lock and blocks no reader. Acquisition runs off the
        event loop so jasper-voice stays responsive while another process owns
        it; a cancelled waiter propagates at once, and a lease its worker wins
        afterwards is released.
        """
        async with advisory_file_lock_async(
            self._operation_lock_path,
            timeout_sec=10.0,
        ):
            yield

    def load(self) -> VolumeRecord | None:
        """Read the persisted record. None when it is missing, corrupt or has
        an out-of-range main_volume; the caller decides the default.

        When the card and the spare both hold one, the higher revision wins. At
        equal revisions the quieter one wins.
        """
        # The spare first: a writer removes it only after the card has the newer
        # record, so this order cannot miss both and answer with an old one.
        spare = self._read(self._spare_path)
        records = [r for r in (spare, self._read(self._path)) if r is not None]
        if not records:
            return None
        record = max(records, key=lambda r: (
            r.revision,
            r.pre_mute_level is not None,
            -(FIRST_BOOT_DEFAULT_PCT if r.listening_level is None else r.listening_level),
        ))
        self._current_main_volume_db = record.main_volume_db
        self._current_listening_level = record.listening_level
        self._current_last_used_at = record.last_used_at
        self._current_pre_mute_level = record.pre_mute_level
        self._current_mute_token = record.mute_token
        self._current_revision = record.revision
        return record

    @staticmethod
    def _read(path: Path) -> VolumeRecord | None:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            db = float(data["main_volume_db"])
            ts = data.get("updated_at")
            updated_at = (
                datetime.fromisoformat(ts.replace("Z", "+00:00"))
                if ts else datetime.now(timezone.utc)
            )
        except FileNotFoundError:
            return None
        except (OSError, KeyError, TypeError, ValueError) as e:
            logger.warning("volume persistence: load of %s failed (%s)", path, e)
            return None
        if not (VOLUME_FLOOR_MIN_DB - 1.0 <= db <= VOLUME_CEILING_DB + 1.0):
            # Refuse rather than restore a loud or silent surprise.
            logger.warning(
                "volume persistence: stored main_volume_db=%.1f out of range; ignoring",
                db,
            )
            return None
        listening_level: int | None = None
        try:
            raw_level = data.get("listening_level")
            if raw_level is not None:
                lvl = int(raw_level)
                if 0 <= lvl <= 100:
                    listening_level = lvl
                else:
                    logger.warning(
                        "volume persistence: stored listening_level=%d out of "
                        "[0,100]; ignoring",
                        lvl,
                    )
        except (TypeError, ValueError):
            listening_level = None
        last_used_at: datetime | None = None
        try:
            raw_last_used = data.get("last_used_at")
            if raw_last_used is not None:
                last_used_at = datetime.fromisoformat(
                    raw_last_used.replace("Z", "+00:00")
                )
        except (TypeError, ValueError, AttributeError):
            last_used_at = None
        pre_mute_level: int | None = None
        try:
            raw_pre_mute = data.get("pre_mute_level")
            if raw_pre_mute is not None:
                pml = int(raw_pre_mute)
                if 0 <= pml <= 100:
                    pre_mute_level = pml
                else:
                    logger.warning(
                        "volume persistence: stored pre_mute_level=%d out of "
                        "[0,100]; ignoring",
                        pml,
                    )
        except (TypeError, ValueError):
            pre_mute_level = None
        raw_mute_token = data.get("mute_token")
        mute_token = (
            raw_mute_token
            if isinstance(raw_mute_token, str) and 0 < len(raw_mute_token) <= 128
            else None
        )
        if (pre_mute_level is None) != (mute_token is None):
            logger.warning(
                "volume persistence: incomplete mute latch; loading unmuted",
            )
            pre_mute_level = mute_token = None
        revision = data.get("revision")
        return VolumeRecord(
            main_volume_db=db,
            updated_at=updated_at,
            listening_level=listening_level,
            last_used_at=last_used_at,
            pre_mute_level=pre_mute_level,
            mute_token=mute_token,
            revision=revision if isinstance(revision, int) else 0,
        )

    def save_now(self, main_volume_db: float) -> None:
        """Write main_volume to disk, so the level survives a restart."""
        with self._state_update():
            self._current_main_volume_db = float(main_volume_db)
            self._write_full()

    def save_mute_state(
        self,
        level: int | None,
        mute_token: str | None,
    ) -> None:
        """Atomically persist or clear one temporary-mute transition.

        ``level`` is the restore target. ``mute_token`` identifies this exact
        mute across processes, so jasper-mux's observer cannot mistake the
        renderer's stale pre-push value for a post-mute user edit.
        """
        with self._state_update():
            if level is not None:
                level = max(0, min(100, int(level)))
                if mute_token is not None:
                    mute_token = str(mute_token)
                    if not mute_token or len(mute_token) > 128:
                        raise ValueError("mute_token must contain 1..128 characters")
            else:
                mute_token = None
            self._current_pre_mute_level = level
            self._current_mute_token = mute_token
            if self._current_main_volume_db is None:
                # A mute latch by itself is not enough to invent a listening
                # level.
                logger.debug(
                    "volume persistence: skipping pre_mute write "
                    "(no main_volume context yet)",
                )
                return
            self._write_full()

    def save_listening_level(
        self, percent: int, *, mark_user_change: bool = True,
    ) -> None:
        """Write the canonical listening_level (0-100) to disk.

        ``mark_user_change=False`` (boot restore) leaves ``last_used_at``
        alone: otherwise every restart would mask a truly stale level. With no
        `main_volume_db` on disk yet, it is derived from the level so the file
        always has a coherent one.
        """
        clamped = max(0, min(100, int(percent)))
        with self._state_update():
            self._current_listening_level = clamped
            if mark_user_change:
                self._current_last_used_at = datetime.now(timezone.utc)
            if self._current_main_volume_db is None:
                self._current_main_volume_db = percent_to_db(clamped)
            self._write_full()

    def _write_full(self) -> None:
        """Write every known field atomically: to the card, or to the spare when
        the card refuses it."""
        if self._current_main_volume_db is None:
            logger.debug(
                "volume persistence: skipping write (no main_volume in memory)",
            )
            return
        now_iso = datetime.now(timezone.utc).isoformat(
            timespec="seconds",
        ).replace("+00:00", "Z")
        self._current_revision += 1
        payload: dict[str, Any] = {
            "version": 2,
            "revision": self._current_revision,
            "main_volume_db": round(self._current_main_volume_db, 2),
            "updated_at": now_iso,
        }
        if self._current_listening_level is not None:
            payload["listening_level"] = int(self._current_listening_level)
        if self._current_last_used_at is not None:
            payload["last_used_at"] = self._current_last_used_at.isoformat(
                timespec="seconds",
            ).replace("+00:00", "Z")
        if self._current_pre_mute_level is not None:
            payload["pre_mute_level"] = int(self._current_pre_mute_level)
            if self._current_mute_token is not None:
                payload["mute_token"] = self._current_mute_token
        body = json.dumps(payload, indent=2)
        if self._write(self._path, body):
            # A spare that stays loses to the card's higher revision.
            with suppress(OSError):
                self._spare_path.unlink(missing_ok=True)
        elif not self._write(self._spare_path, body):
            return
        parts = [
            f"main_volume={self._current_main_volume_db:.1f} dB "
            f"({db_to_percent(self._current_main_volume_db)}%)",
        ]
        if self._current_listening_level is not None:
            parts.append(f"listening_level={self._current_listening_level}%")
        logger.info("volume persistence: saved %s", ", ".join(parts))

    @staticmethod
    def _write(path: Path, body: str) -> bool:
        try:
            # mode 0660: jasper-voice and jasper-mux run as non-root users in
            # the shared `jasper` group, and voice, mux and control all read and
            # write this file. It carries no secret.
            atomic_write_text(path, body, mode=0o660)
        except OSError as e:
            logger.warning("volume persistence: write to %s failed (%s)", path, e)
            return False
        return True


def configured_path() -> str:
    """JASPER_VOLUME_STATE_PATH or the default."""
    return os.environ.get("JASPER_VOLUME_STATE_PATH") or VolumePersistence.DEFAULT_PATH


FIRST_BOOT_DEFAULT_PCT = 50
REGRESS_AFTER_SEC = 1800.0
REGRESS_SAFE_LOW_PCT = 20
REGRESS_SAFE_HIGH_PCT = 70


def _regress_percent(
    pct: int | None,
    age_sec: float | None,
    *,
    stale_after_sec: float,
    safe_low_pct: int,
    safe_high_pct: int,
    first_boot_default_pct: int,
) -> tuple[int, str]:
    """Returns (target_percent, reason): fresh is used as-is, stale is clamped
    into [safe_low, safe_high]."""
    if pct is None or age_sec is None:
        return first_boot_default_pct, f"first-boot default ({first_boot_default_pct}%)"
    if age_sec < stale_after_sec:
        return pct, f"restored from disk ({pct}%, age={int(age_sec)}s)"
    if pct < safe_low_pct:
        return (
            safe_low_pct,
            f"regressed up: stale ({int(age_sec)}s) and was {pct}% "
            f"(< {safe_low_pct}%), clamped to {safe_low_pct}%",
        )
    if pct > safe_high_pct:
        return (
            safe_high_pct,
            f"regressed down: stale ({int(age_sec)}s) and was {pct}% "
            f"(> {safe_high_pct}%), clamped to {safe_high_pct}%",
        )
    return (
        pct,
        f"restored from disk ({pct}%, stale {int(age_sec)}s but within "
        f"safe band [{safe_low_pct}, {safe_high_pct}])",
    )


def regress_listening_level_if_stale(
    record: VolumeRecord | None,
    *,
    now: datetime | None = None,
    stale_after_sec: float = REGRESS_AFTER_SEC,
    safe_low_pct: int = REGRESS_SAFE_LOW_PCT,
    safe_high_pct: int = REGRESS_SAFE_HIGH_PCT,
    first_boot_default_pct: int = FIRST_BOOT_DEFAULT_PCT,
) -> tuple[int, str]:
    """The listening_level (0-100) to restore at boot, as
    (target_percent, reason). Staleness counts from `last_used_at`, else
    `updated_at`."""
    now = now or datetime.now(timezone.utc)
    age_sec = (
        None
        if record is None
        else (now - (record.last_used_at or record.updated_at)).total_seconds()
    )
    return _regress_percent(
        None if record is None else record.listening_level,
        age_sec,
        stale_after_sec=stale_after_sec,
        safe_low_pct=safe_low_pct,
        safe_high_pct=safe_high_pct,
        first_boot_default_pct=first_boot_default_pct,
    )
