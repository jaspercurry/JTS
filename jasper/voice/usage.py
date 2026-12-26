# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Voice usage estimates and the household spend cap.

Pricing is model-specific. Rich token details use modality rates; aggregate
counts use an all-audio estimate. Time billing covers active voice turns,
excluding warm idle connections. Rates are snapshotted at receipt; SpendCap
alone applies the configured headroom multiplier.

Status processes must open the ledger read-only: creating a voice ledger or
journal as root can prevent the daemon's writes. ``usage_writer.VoiceUsageStore``
reads from memory and saves through one thread; ordinary stores serve disk
readers.
"""
from __future__ import annotations

import json
import logging
import os
import sqlite3
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

from jasper.platform.log_event import log_event

logger = logging.getLogger("jasper.usage")

DEFAULT_DAILY_SPEND_CAP_USD = 1.0
DEFAULT_DAILY_SPEND_CAP_SAFETY_MULTIPLIER = 1.25
DEFAULT_USAGE_DB = "/var/lib/jasper/usage.db"

# Sessions older than this are pruned on each writable store open. Units: days.
USAGE_RETENTION_DAYS = 365


# Reserved outside both disk AUTOINCREMENT IDs and buffered session IDs.
UNRECORDED_SESSION = -1


@dataclass(frozen=True)
class Pricing:
    """USD per million tokens, plus an optional flat hourly activity rate."""
    audio_input_per_million_usd: float
    audio_output_per_million_usd: float
    text_input_per_million_usd: float = 0.0
    text_output_per_million_usd: float = 0.0
    cached_input_per_million_usd: float = 0.0
    # Grok bills per hour of activity, so its token rows price to $0.
    flat_per_hour_usd: float = 0.0
    label: str = ""

    def estimate_cost(self, usage: dict | None) -> float:
        if not usage:
            return 0.0
        input_details = usage.get("input_token_details") or {}
        output_details = usage.get("output_token_details") or {}
        if input_details or output_details:
            return self._cost_with_breakdown(usage)
        return self.estimate_token_cost(
            int(usage.get("input_tokens") or 0),
            int(usage.get("output_tokens") or 0),
        )

    def estimate_token_cost(
        self, input_tokens: int, output_tokens: int,
    ) -> float:
        return (
            input_tokens * self.audio_input_per_million_usd / 1_000_000
            + output_tokens * self.audio_output_per_million_usd / 1_000_000
        )

    def _cost_with_breakdown(self, usage: dict) -> float:
        input_details = usage.get("input_token_details") or {}
        output_details = usage.get("output_token_details") or {}

        audio_in = int(input_details.get("audio_tokens") or 0)
        text_in = int(input_details.get("text_tokens") or 0)
        cached = int(input_details.get("cached_tokens") or 0)

        # Cached tokens are a SUBSET of input_tokens, so they are charged at
        # the cached rate and only the remainder at the full rates. Without
        # the per-modality ``cached_tokens_details``, assume they come from
        # text first (the typical case for system-prompt caching).
        cached_details = input_details.get("cached_tokens_details") or {}
        cached_audio = int(cached_details.get("audio_tokens") or 0)
        cached_text = int(cached_details.get("text_tokens") or 0)
        if cached_audio == 0 and cached_text == 0 and cached > 0:
            cached_text = min(cached, text_in)
            cached_audio = max(0, cached - cached_text)

        uncached_audio_in = max(0, audio_in - cached_audio)
        uncached_text_in = max(0, text_in - cached_text)

        audio_out = int(output_details.get("audio_tokens") or 0)
        text_out = int(output_details.get("text_tokens") or 0)

        return (
            uncached_audio_in * self.audio_input_per_million_usd
            + uncached_text_in * self.text_input_per_million_usd
            + cached * self.cached_input_per_million_usd
            + audio_out * self.audio_output_per_million_usd
            + text_out * self.text_output_per_million_usd
        ) / 1_000_000


# Version-controlled data with an ``as_of`` date, keyed by exact model ID.
# User overrides in /var/lib/jasper/pricing.json overlay these per model.
BUNDLED_PRICING_FILE = str(
    Path(__file__).resolve().parents[1] / "data" / "model_pricing.json"
)

_OVERRIDABLE_FIELDS = (
    "audio_input_per_million_usd",
    "audio_output_per_million_usd",
    "text_input_per_million_usd",
    "text_output_per_million_usd",
    "cached_input_per_million_usd",
    "flat_per_hour_usd",
)


def _clean_pricing_fields(fields: object) -> dict[str, float]:
    """Unknown keys and non-numeric values are dropped."""
    if not isinstance(fields, dict):
        return {}
    return {
        k: float(v)
        for k, v in fields.items()
        if k in _OVERRIDABLE_FIELDS
        and isinstance(v, (int, float))
        and not isinstance(v, bool)
    }


def _pricing_from_fields(label: str, fields: dict[str, float]) -> Pricing:
    return Pricing(
        audio_input_per_million_usd=fields.get("audio_input_per_million_usd", 0.0),
        audio_output_per_million_usd=fields.get("audio_output_per_million_usd", 0.0),
        text_input_per_million_usd=fields.get("text_input_per_million_usd", 0.0),
        text_output_per_million_usd=fields.get("text_output_per_million_usd", 0.0),
        cached_input_per_million_usd=fields.get("cached_input_per_million_usd", 0.0),
        flat_per_hour_usd=fields.get("flat_per_hour_usd", 0.0),
        label=label,
    )


def load_default_pricing(
    path: str | None = None,
) -> tuple[dict[str, Pricing], str]:
    """``({model_id: Pricing}, as_of)``.

    An unreadable file is a logged ERROR and an empty map (every model then
    resolves "unpriced") rather than a daemon crash."""
    path = path or BUNDLED_PRICING_FILE
    try:
        with open(path) as f:
            raw = json.load(f)
        models = raw["models"]
        if not isinstance(models, dict):
            raise ValueError("'models' must be an object")
        as_of = str(raw.get("as_of", ""))
    except Exception as e:  # noqa: BLE001
        logger.error(
            "default pricing %s unreadable (%s: %s); all models will be "
            "unpriced until a rate is provided",
            path, type(e).__name__, e,
        )
        return {}, ""
    out = {
        str(mid): _pricing_from_fields(str(mid), _clean_pricing_fields(fields))
        for mid, fields in models.items()
    }
    return out, as_of


# Loaded once at import, so refreshing the file needs a process restart.
_DEFAULT_MODEL_PRICING, _DEFAULT_PRICING_AS_OF = load_default_pricing()


def default_pricing_as_of() -> str:
    return _DEFAULT_PRICING_AS_OF


# For a UsageStore built without pricing: the dashboard's read path, which
# never computes cost.
_DEFAULT_DISPLAY_MODEL = "gemini-3.1-flash-live-preview"


# Same shape as the bundled file, but sparse: only the rates the user changed.
# Example:
#
#   {"as_of": "2026-08-01",
#    "models": {"gpt-realtime-2": {"text_output_per_million_usd": 28.0}}}
DEFAULT_PRICING_FILE = "/var/lib/jasper/pricing.json"


def sanitize_pricing_models(raw_models: object) -> dict[str, dict]:
    """Drops models with no recognised numeric rate. Shared with the /assistant/voice/
    paste-import, so both apply identical rules."""
    if not isinstance(raw_models, dict):
        return {}
    out: dict[str, dict] = {}
    for model_id, fields in raw_models.items():
        clean = _clean_pricing_fields(fields)
        if clean:
            out[str(model_id)] = clean
    return out


def load_pricing_overrides(path: str | None = None) -> dict[str, dict]:
    """The optional override file as ``{model_id: {field: float}}``. A malformed
    file logs a WARNING and returns ``{}``: a bad hand-edit must never stop the
    daemon."""
    path = path or os.environ.get("JASPER_PRICING_FILE", DEFAULT_PRICING_FILE)
    if not path or not os.path.exists(path):
        return {}
    try:
        with open(path) as f:
            raw = json.load(f)
        if not isinstance(raw, dict):
            raise ValueError("top-level JSON must be an object")
    except Exception as e:  # noqa: BLE001
        logger.warning(
            "pricing override %s ignored (%s: %s); using bundled rates",
            path, type(e).__name__, e,
        )
        return {}
    out = sanitize_pricing_models(raw.get("models"))
    if out:
        logger.info(
            "pricing override loaded from %s: %d model(s)", path, len(out),
        )
    return out


def pricing_for_model(
    model_id: str,
    *,
    overrides: dict | None = None,
    defaults: dict[str, Pricing] | None = None,
) -> Pricing:
    """The bundled rates for the model, with ``overrides[model_id]`` overlaid.

    An unknown model gets an all-zero ``Pricing`` labelled ``unpriced:<id>``;
    callers must surface that loudly rather than treat $0 as "free". There is
    deliberately no provider-level fallback."""
    table = _DEFAULT_MODEL_PRICING if defaults is None else defaults
    base = table.get(model_id)
    if base is None:
        base = Pricing(
            audio_input_per_million_usd=0.0,
            audio_output_per_million_usd=0.0,
            label=f"unpriced:{model_id}",
        )
    fields = (overrides or {}).get(model_id)
    if fields:
        base = replace(base, **fields)
    return base


_SESSIONS_TABLE_DDL = """
    CREATE TABLE IF NOT EXISTS sessions (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        started_at TEXT NOT NULL,
        ended_at TEXT,
        input_tokens INTEGER NOT NULL DEFAULT 0,
        output_tokens INTEGER NOT NULL DEFAULT 0,
        cost_usd REAL NOT NULL DEFAULT 0,
        provider TEXT
    )
"""

_BILLABLE_ACTIVITY_KIND = "billable_activity"
_LEGACY_CONNECTION_UPTIME_KIND = "legacy_connection_uptime"

_CONNECTION_INTERVALS_TABLE_DDL = f"""
    CREATE TABLE IF NOT EXISTS connection_intervals (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        provider TEXT NOT NULL,
        opened_at TEXT NOT NULL,
        closed_at TEXT,
        rate_per_hour_usd REAL NOT NULL DEFAULT 0,
        kind TEXT NOT NULL DEFAULT '{_BILLABLE_ACTIVITY_KIND}'
    )
"""

_SESSIONS_STARTED_AT_INDEX_DDL = (
    "CREATE INDEX IF NOT EXISTS idx_sessions_started_at ON sessions(started_at)"
)
_CONNECTION_INTERVALS_OPENED_AT_INDEX_DDL = (
    "CREATE INDEX IF NOT EXISTS idx_connection_intervals_opened_at "
    "ON connection_intervals(opened_at)"
)


_USAGE_COLUMNS = {
    "sessions": "id, started_at, ended_at, input_tokens, output_tokens, cost_usd, provider",
    "connection_intervals": "id, provider, opened_at, closed_at, rate_per_hour_usd, kind",
}


def _days_ago(days: int) -> str:
    return (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()


@dataclass
class WriteHealth:
    """Only the voice daemon's writable store accumulates failures; read-only
    stores stay not degraded."""
    consecutive_failures: int = 0
    last_error: str | None = None


class UsageStore:
    def __init__(
        self, db_path: str, pricing: Pricing | None = None,
        *, read_only: bool = False, pricing_overrides: dict | None = None,
        timeout: float = 5.0,
    ) -> None:
        # A reader must not create root-owned files or journals in the
        # voice user's ledger. mode=ro also prevents accidental DDL writes.
        if read_only:
            self._conn = sqlite3.connect(
                f"file:{db_path}?mode=ro", uri=True, isolation_level=None, timeout=timeout,
            )
        else:
            if db_path != ":memory:":
                Path(db_path).parent.mkdir(parents=True, exist_ok=True)
            self._conn = sqlite3.connect(db_path, isolation_level=None, timeout=timeout)
        # Corrupt files fail on the first statement, after connect succeeds.
        # Close explicitly so exception tracebacks cannot retain their FDs.
        try:
            if not read_only:
                self._conn.execute(_SESSIONS_TABLE_DDL)
                self._conn.execute(_CONNECTION_INTERVALS_TABLE_DDL)
                self._conn.execute(_SESSIONS_STARTED_AT_INDEX_DDL)
                self._conn.execute(_CONNECTION_INTERVALS_OPENED_AT_INDEX_DDL)
                self._ensure_connection_interval_kind_column()
                self._prune_rows(USAGE_RETENTION_DAYS)
            self._connection_intervals_have_kind = (
                self._connection_interval_kind_column_exists()
            )
        except sqlite3.Error:
            self.close()
            raise
        self._pricing: Pricing = pricing or pricing_for_model(
            _DEFAULT_DISPLAY_MODEL
        )
        self._pricing_overrides = pricing_overrides or {}
        self._write_health = WriteHealth()

    def close(self) -> None:
        try:
            self._conn.close()
        except sqlite3.Error:
            pass

    def open_session(self, provider: str | None = None) -> int:
        """Return a session ID, or the unrecorded sentinel on write failure."""
        try:
            cur = self._conn.execute(
                "INSERT INTO sessions (id, started_at, provider) VALUES (?, ?, ?)",
                (self._new_row_id(), datetime.now(timezone.utc).isoformat(), provider),
            )
        except sqlite3.Error as e:
            logger.warning(
                "usage: open_session write failed (%s: %s); serving turn "
                "unrecorded", type(e).__name__, e,
            )
            self._note_write_failed(e)
            return UNRECORDED_SESSION
        self._note_write_ok()
        if cur.lastrowid is None:
            return UNRECORDED_SESSION
        return cur.lastrowid

    def _new_row_id(self) -> int | None:
        return None

    def close_session(
        self,
        session_id: int,
        input_tokens: int,
        output_tokens: int,
        usage: dict | None = None,
    ) -> float:
        """Returns the estimated cost. ``usage`` may carry
        ``input_token_details`` / ``output_token_details`` for modality-aware
        billing (OpenAI Realtime); None falls back to the all-audio estimate.
        """
        return self._close_session_with_pricing(
            session_id,
            input_tokens,
            output_tokens,
            usage,
            pricing=self._pricing,
        )

    def record_background_usage(
        self,
        *,
        provider: str,
        model: str,
        input_tokens: int = 0,
        output_tokens: int = 0,
        usage: dict | None = None,
    ) -> float:
        """Record one short-lived non-voice job, such as a backend's own
        server-side lookup, that has no live voice session id to close."""
        session_id = self.open_session(provider)
        pricing = (
            pricing_for_model(model, overrides=self._pricing_overrides)
            if model
            else self._pricing
        )
        return self._close_session_with_pricing(
            session_id,
            input_tokens,
            output_tokens,
            usage,
            pricing=pricing,
        )

    def _close_session_with_pricing(
        self,
        session_id: int,
        input_tokens: int,
        output_tokens: int,
        usage: dict | None,
        *,
        pricing: Pricing,
    ) -> float:
        if usage is None:
            usage = {
                "input_tokens": input_tokens,
                "output_tokens": output_tokens,
            }
        cost = pricing.estimate_cost(usage)
        # open_session's write failed, so there is no row to update.
        if session_id == UNRECORDED_SESSION:
            return cost
        # Fail-soft: a telemetry write must never break the voice turn.
        try:
            self._conn.execute(
                """
                UPDATE sessions
                SET ended_at = ?, input_tokens = ?, output_tokens = ?, cost_usd = ?
                WHERE id = ?
                """,
                (
                    datetime.now(timezone.utc).isoformat(),
                    input_tokens,
                    output_tokens,
                    cost,
                    session_id,
                ),
            )
        except sqlite3.Error as e:
            logger.warning(
                "usage: close_session write failed (%s: %s); cost unrecorded",
                type(e).__name__, e,
            )
            self._note_write_failed(e)
            return cost
        self._note_write_ok()
        return cost

    def _note_write_ok(self) -> None:
        """ONE recovery event on the failure->ok transition."""
        if self._write_health.consecutive_failures:
            log_event(
                logger,
                "usage.write_recovered",
                after_failures=self._write_health.consecutive_failures,
                note="usage.db writable again; spend recording resumed",
            )
            self._write_health = WriteHealth()

    def _note_write_failed(self, exc: Exception) -> None:
        """ONE structured event on the ok->degraded transition, so a persistent
        failure does not spam the journal. While degraded the daily spend cap
        cannot enforce: the rolling 24 h total stops growing."""
        first = self._write_health.consecutive_failures == 0
        self._write_health = WriteHealth(
            consecutive_failures=self._write_health.consecutive_failures + 1,
            last_error=f"{type(exc).__name__}: {exc}",
        )
        if first:
            log_event(
                logger,
                "usage.write_degraded",
                error_type=type(exc).__name__,
                note=(
                    "usage.db writes failing; turns still served but their cost "
                    "is unrecorded, so the daily spend cap cannot enforce until "
                    "writes recover"
                ),
                level=logging.WARNING,
            )

    @property
    def write_degraded(self) -> bool:
        """Surfaced as /state.voice.usage_tracking_degraded."""
        return self._write_health.consecutive_failures > 0

    def _connection_interval_columns(self) -> set[str]:
        return {
            row[1]
            for row in self._conn.execute("PRAGMA table_info(connection_intervals)")
        }

    def _connection_interval_kind_column_exists(self) -> bool:
        return "kind" in self._connection_interval_columns()

    def _ensure_connection_interval_kind_column(self) -> None:
        """Exclude legacy warm-connection uptime from active-turn billing."""
        if self._connection_interval_kind_column_exists():
            return
        self._conn.execute(
            "ALTER TABLE connection_intervals "
            f"ADD COLUMN kind TEXT NOT NULL DEFAULT '{_LEGACY_CONNECTION_UPTIME_KIND}'"
        )

    def _prune_rows(self, days: int) -> None:
        cutoff = _days_ago(days)
        self._conn.execute("DELETE FROM sessions WHERE started_at < ?", (cutoff,))
        self._conn.execute(
            "DELETE FROM connection_intervals WHERE opened_at < ?", (cutoff,),
        )

    def record_billable_activity_open(
        self, provider: str, rate_per_hour_usd: float,
    ) -> None:
        """The rate is snapshotted so a later rate change doesn't retroactively
        re-price past activity time."""
        self._conn.execute(
            "INSERT INTO connection_intervals "
            "(id, provider, opened_at, rate_per_hour_usd, kind) VALUES (?, ?, ?, ?, ?)",
            (
                self._new_row_id(),
                provider,
                datetime.now(timezone.utc).isoformat(),
                float(rate_per_hour_usd),
                _BILLABLE_ACTIVITY_KIND,
            ),
        )

    def record_billable_activity_close(self, *, seconds: float | None = None) -> None:
        row = self._conn.execute(
            "SELECT id, opened_at FROM connection_intervals "
            "WHERE closed_at IS NULL AND kind = ? LIMIT 1",
            (_BILLABLE_ACTIVITY_KIND,),
        ).fetchone()
        if row is None:
            return
        row_id, opened_at = row
        closed_at = (
            datetime.now(timezone.utc) if seconds is None
            else datetime.fromisoformat(opened_at) + timedelta(seconds=max(0.0, seconds))
        )
        self._conn.execute(
            "UPDATE connection_intervals SET closed_at = ? WHERE id = ?",
            (closed_at.isoformat(), row_id),
        )

    def close_dangling_intervals(self) -> None:
        """Close intervals a crash left open, at zero duration, so a stale open
        row can't bill phantom activity up to 'now'. Never from a read-only
        store."""
        self._conn.execute(
            "UPDATE connection_intervals SET closed_at = opened_at "
            "WHERE closed_at IS NULL AND kind = ?",
            (_BILLABLE_ACTIVITY_KIND,),
        )

    def _time_billed_spend(self, since: datetime, until: datetime) -> float:
        """Open intervals (closed_at IS NULL) are billed up to ``until``."""
        if not self._connection_intervals_have_kind:
            return 0.0
        cur = self._conn.execute(
            "SELECT opened_at, closed_at, rate_per_hour_usd "
            "FROM connection_intervals "
            "WHERE kind = ? "
            "AND opened_at <= ? AND (closed_at IS NULL OR closed_at >= ?)",
            (_BILLABLE_ACTIVITY_KIND, until.isoformat(), since.isoformat()),
        )
        total = 0.0
        for opened_at, closed_at, rate in cur.fetchall():
            if not rate:
                continue
            try:
                start = max(datetime.fromisoformat(opened_at), since)
                end = min(
                    datetime.fromisoformat(closed_at) if closed_at else until,
                    until,
                )
            except (ValueError, TypeError):
                continue
            secs = (end - start).total_seconds()
            if secs > 0:
                total += secs / 3600.0 * float(rate)
        return total

    def spend_last_24h_usd(self) -> float:
        now = datetime.now(timezone.utc)
        cutoff = now - timedelta(hours=24)
        cur = self._conn.execute(
            "SELECT COALESCE(SUM(cost_usd), 0) FROM sessions WHERE started_at >= ?",
            (cutoff.replace(microsecond=0).isoformat(),),
        )
        row = cur.fetchone()
        token_cost = float(row[0] if row else 0.0)
        return token_cost + self._time_billed_spend(cutoff, now)

    def spend_month_to_date_usd(self) -> float:
        """Since the start of the current calendar month (UTC)."""
        now = datetime.now(timezone.utc)
        month_start = now.replace(
            day=1, hour=0, minute=0, second=0, microsecond=0,
        )
        cur = self._conn.execute(
            "SELECT COALESCE(SUM(cost_usd), 0) FROM sessions "
            "WHERE started_at >= ?",
            (month_start.isoformat(),),
        )
        row = cur.fetchone()
        token_cost = float(row[0] if row else 0.0)
        return token_cost + self._time_billed_spend(month_start, now)

    def session_count_today_utc(self) -> int:
        today = datetime.now(timezone.utc).replace(
            hour=0, minute=0, second=0, microsecond=0,
        ).isoformat()
        cur = self._conn.execute(
            "SELECT COUNT(*) FROM sessions WHERE started_at >= ?",
            (today,),
        )
        row = cur.fetchone()
        return int(row[0]) if row else 0

    def _row(self, table: str, row_id: int) -> tuple | None:
        return self._conn.execute(
            f"SELECT {_USAGE_COLUMNS[table]} FROM {table} WHERE id = ?", (row_id,),
        ).fetchone()

    def _save_rows(self, table: str, rows: list[tuple]) -> None:
        columns = _USAGE_COLUMNS[table].split(", ")
        self._conn.executemany(
            f"INSERT INTO {table} ({','.join(columns)}) "
            f"VALUES ({','.join('?' for _ in columns)}) "
            "ON CONFLICT(id) DO UPDATE SET "
            + ",".join(f"{c}=excluded.{c}" for c in columns[1:]), rows,
        )

    def _rows_of_last(self, days: int) -> dict[str, list[tuple]]:
        cutoff = _days_ago(days)
        return {
            "sessions": self._conn.execute(
                f"SELECT {_USAGE_COLUMNS['sessions']} FROM sessions "
                "WHERE started_at >= ?", (cutoff,),
            ).fetchall(),
            "connection_intervals": self._conn.execute(
                f"SELECT {_USAGE_COLUMNS['connection_intervals']} "
                "FROM connection_intervals WHERE opened_at >= ? AND kind = ?",
                (cutoff, _BILLABLE_ACTIVITY_KIND),
            ).fetchall(),
        }

    def _open_activity_ids(self) -> list[int]:
        return [row[0] for row in self._conn.execute(
            "SELECT id FROM connection_intervals WHERE closed_at IS NULL",
        )]


class SpendCap:
    """Daily spend circuit breaker.

    The stored ``cost_usd`` is a best-effort TRUE estimate; the headroom for
    estimation error lives in ``safety_multiplier``, so the dashboard's cost is
    not inflated. Values below 1.0 are floored to 1.0: a multiplier must not
    weaken the cap. Only ``cap_usd <= 0`` disables it, and then ``allowed()``
    is always True."""

    def __init__(
        self,
        store: UsageStore,
        cap_usd: float,
        safety_multiplier: float = 1.0,
    ) -> None:
        self._store = store
        self._cap_usd = cap_usd
        self._safety_multiplier = max(1.0, float(safety_multiplier))
        if self.disabled:
            # Once per construction, never per wake.
            log_event(
                logger,
                "spend_cap.disabled",
                cap_usd=self._cap_usd,
                note=(
                    "daily spend cap is OFF "
                    "(JASPER_DAILY_SPEND_CAP_USD<=0); sessions are "
                    "not spend-limited"
                ),
                level=logging.WARNING,
            )

    @property
    def disabled(self) -> bool:
        """Check this before rendering ``remaining_usd()``: "remaining" is
        meaningless without a cap."""
        return self._cap_usd <= 0

    def _padded_spend(self) -> float:
        return self._store.spend_last_24h_usd() * self._safety_multiplier

    def allowed(self) -> bool:
        if self.disabled:
            return True
        return self._padded_spend() < self._cap_usd

    def remaining_usd(self) -> float:
        """0.0 when ``disabled`` (check that first)."""
        if self.disabled:
            return 0.0
        return max(0.0, self._cap_usd - self._padded_spend())


class BillableActivityMeter:
    """Meters realtime activity for a provider that bills $/hour (Grok).

    The provider's dashboard shows idle warm WebSocket time is not billed like
    active conversation time, so the adapter marks this meter only around voice
    turns. All methods are fail-soft: a usage write must never break the voice
    path."""

    def __init__(
        self, store: UsageStore, provider: str, rate_per_hour_usd: float,
    ) -> None:
        self._store = store
        self._provider = provider
        self._rate = float(rate_per_hour_usd)

    def mark_started(self) -> None:
        try:
            self._store.record_billable_activity_open(self._provider, self._rate)
        except Exception as e:  # noqa: BLE001
            logger.warning("activity meter: open failed: %s", e)

    def mark_ended(self, *, seconds: float | None = None) -> None:
        try:
            self._store.record_billable_activity_close(seconds=seconds)
        except Exception as e:  # noqa: BLE001
            logger.warning("activity meter: close failed: %s", e)
