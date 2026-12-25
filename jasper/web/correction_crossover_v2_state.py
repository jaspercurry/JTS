# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Crossover session durable state and persistence."""

from __future__ import annotations

import json
import logging
import threading
import time
from contextlib import ExitStack, contextmanager
from pathlib import Path
from typing import Any, Iterator, Mapping, Sequence

from jasper.platform.atomic_io import advisory_file_lock, atomic_write_text
from jasper.platform.log_event import log_event

logger = logging.getLogger(__name__)

DEFAULT_V2_STATE_PATH = Path("/var/lib/jasper/active_speaker_crossover_v2_state.json")
STATE_SCHEMA_VERSION = 1
STATE_KIND = "jts_crossover_v2_flow_state"

_state_lock = threading.RLock()
# ``depth``: how many v2_state_locked() holds this thread is inside.
_door = threading.local()
_state_path_override: Path | None = None

#: How long a request waits for the other web process to release the state.
#: Sized like the DSP writer lock (``jasper.camilla.apply``).
STATE_LOCK_TIMEOUT_S = 10.0
#: The wait for a write past a commit point (a session already over), which a
#: live holder makes in milliseconds.
POST_COMMIT_STATE_LOCK_TIMEOUT_S = 20.0


class V2StateLockTimeout(TimeoutError):
    """Another process held the durable v2 state past :data:`STATE_LOCK_TIMEOUT_S`."""

    code = "crossover_v2_state_busy"


# --------------------------------------------------------------------------- #
# durable state
# --------------------------------------------------------------------------- #


def _state_path() -> Path:
    return _state_path_override or DEFAULT_V2_STATE_PATH


def set_state_path_for_tests(path: str | Path | None) -> None:
    """Test seam: point the durable v2 state at a temp file (None resets)."""
    global _state_path_override
    with _state_lock:
        _state_path_override = Path(path) if path is not None else None


def load_v2_state() -> dict[str, Any] | None:
    """Read the durable v2 flow state; malformed/missing reads as ``None``."""
    with _state_lock:
        try:
            raw = json.loads(_state_path().read_text(encoding="utf-8"))
        except FileNotFoundError:
            return None
        except (OSError, json.JSONDecodeError):
            log_event(
                logger,
                "correction.crossover_v2_state_unreadable",
                level=logging.WARNING,
            )
            return None
    if (
        not isinstance(raw, Mapping)
        or raw.get("kind") != STATE_KIND
        or raw.get("schema_version") != STATE_SCHEMA_VERSION
    ):
        return None
    return dict(raw)


def save_v2_state(state: Mapping[str, Any], *, durable: bool = False) -> None:
    """Write the durable v2 state. ``durable`` decides whether it is fsync'd.

    Atomic is not durable. :func:`~jasper.platform.atomic_io.atomic_write_text` writes a
    tempfile and renames, so a concurrent reader never sees a partial file —
    but without ``durable=True`` nothing has told the kernel to put those bytes
    on the platter, and a power cut can lose the whole write.
    """
    payload = {
        "schema_version": STATE_SCHEMA_VERSION,
        "kind": STATE_KIND,
        **{k: v for k, v in state.items() if k not in {"schema_version", "kind", "updated_at"}},
    }
    with _state_lock:
        payload["updated_at"] = time.time()
        atomic_write_text(
            _state_path(),
            # allow_nan=False: fail at the writer that produced the non-finite
            # value, not at the evidence packet hours later (#2839).
            json.dumps(payload, allow_nan=False, indent=2, sort_keys=True) + "\n",
            mode=0o640,
            durable=durable,
        )


@contextmanager
def v2_state_locked(*, timeout_s: float | None = None) -> Iterator[None]:
    """Hold the durable v2 state across a read-modify-write.

    Both web processes write the state, so a thread's outermost hold takes
    the sidecar flock first, waiting ``timeout_s`` (default
    :data:`STATE_LOCK_TIMEOUT_S`) before raising :class:`V2StateLockTimeout`,
    and only then the in-process lock, which it never holds while waiting.
    A nested hold re-enters without taking the flock again.
    """
    depth = getattr(_door, "depth", 0)
    timeout = STATE_LOCK_TIMEOUT_S if timeout_s is None else timeout_s
    with ExitStack() as held:
        if not depth:
            path = _state_path()
            started = time.monotonic()
            try:
                held.enter_context(advisory_file_lock(
                    path.with_name(f".{path.name}.lock"), timeout_sec=timeout,
                ))
            except TimeoutError:
                log_event(
                    logger, "correction.crossover_v2_state_lock", level=logging.WARNING,
                    result="timeout", wait_ms=round((time.monotonic() - started) * 1000),
                    timeout_ms=round(timeout * 1000),
                )
                raise V2StateLockTimeout("another process holds the crossover state") from None
        held.enter_context(_state_lock)
        _door.depth = depth + 1
        try:
            yield
        finally:
            _door.depth = depth


def persist_execution_result(session_id: str, **result: Any) -> None:
    with v2_state_locked(timeout_s=POST_COMMIT_STATE_LOCK_TIMEOUT_S):
        state = load_v2_state()
        if not state or state.get("session_id") != session_id:
            return
        state["execution"] = {**(state.get("execution") or {}), **result}
        save_v2_state(state, durable=True)


def reset_v2_journey_state() -> None:
    """Start Over forgets the run. The applied tune is the applied profile's, not this file's."""
    # Held, so a run's read-modify-write cannot write the old run back after the unlink.
    with v2_state_locked():
        try:
            _state_path().unlink()
        except FileNotFoundError:
            pass
        except OSError:
            log_event(
                logger,
                "correction.crossover_v2_state_clear_failed",
                level=logging.WARNING,
            )


def baseline_apply_seams(camilla: Any) -> tuple[Any, Any]:
    return (lambda path: camilla.set_config_file_path(path, best_effort=False),
            lambda: camilla.get_config_file_path(best_effort=False))


def persist_conductor_state(
    conductor: Any,
    *,
    failure_code: str | None,
    failure_detail: str = "",
    failure_roles: Sequence[str] = (),
) -> None:
    """Write the conductor's session and its failure; the same session keeps its ``execution``."""
    # One hold from reading the state being replaced to writing its successor:
    # a write between them (a run's restore result) would otherwise be lost.
    with v2_state_locked():
        prior = load_v2_state() or {}
        state: dict[str, Any] = {
            "session_id": conductor.session_id,
            "failure": {
                "code": failure_code,
                **({"detail": failure_detail} if failure_detail else {}),
                "at": time.time(),
                **({"failed_roles": [str(role) for role in failure_roles]} if failure_roles else {}),
            } if failure_code else None,
        }
        if prior.get("session_id") == conductor.session_id and prior.get("execution"):
            state["execution"] = prior["execution"]
        save_v2_state(state)


def persist_terminal_failure(
    conductor: Any, code: str, *, detail: str = "", failed_roles: Sequence[str] = (),
) -> None:
    """Write a session's terminal failure; a write past a commit point waits longer."""
    with v2_state_locked(timeout_s=POST_COMMIT_STATE_LOCK_TIMEOUT_S):
        persist_conductor_state(conductor, failure_code=code, failure_detail=detail, failure_roles=failed_roles)
