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

STATE_PATH = Path("/var/lib/jasper/active_speaker_crossover_v2_state.json")
STATE_SCHEMA_VERSION = 1
STATE_KIND = "jts_crossover_v2_flow_state"

_state_lock = threading.RLock()
# ``depth``: how many locked() holds this thread is inside.
_door = threading.local()

#: How long a request waits for the other web process to release the state.
#: Sized like the DSP writer lock (``jasper.camilla.apply``).
STATE_LOCK_TIMEOUT_S = 10.0
#: The wait for a write past a commit point (a session already over), which a
#: live holder makes in milliseconds.
POST_COMMIT_STATE_LOCK_TIMEOUT_S = 20.0


class V2StateLockTimeout(TimeoutError):
    """Another process held the durable v2 state past :data:`STATE_LOCK_TIMEOUT_S`."""

    code = "crossover_v2_state_busy"


def load() -> dict[str, Any] | None:
    """Read the durable v2 flow state; malformed/missing reads as ``None``."""
    with _state_lock:
        try:
            raw = json.loads(STATE_PATH.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return None
        except (OSError, ValueError):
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


def save(state: Mapping[str, Any], *, durable: bool = False) -> None:
    """Write the durable v2 state. The rename is atomic for a concurrent reader either
    way; without ``durable=True`` (fsync) a power cut can lose the whole write."""
    payload = {
        "schema_version": STATE_SCHEMA_VERSION,
        "kind": STATE_KIND,
        **{k: v for k, v in state.items() if k not in {"schema_version", "kind", "updated_at"}},
    }
    with _state_lock:
        payload["updated_at"] = time.time()
        atomic_write_text(
            STATE_PATH,
            # allow_nan=False: fail at the writer that produced the non-finite value,
            # not at a reader hours later.
            json.dumps(payload, allow_nan=False, indent=2, sort_keys=True) + "\n",
            mode=0o640,
            durable=durable,
        )


@contextmanager
def locked(*, timeout_s: float | None = None) -> Iterator[None]:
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
            path = STATE_PATH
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
    with locked(timeout_s=POST_COMMIT_STATE_LOCK_TIMEOUT_S):
        state = load()
        if not state or state.get("session_id") != session_id:
            return
        state["execution"] = {**(state.get("execution") or {}), **result}
        save(state, durable=True)


def reset() -> None:
    """Start Over forgets the run. The applied tune is the applied profile's, not this file's."""
    # Held, so a run's read-modify-write cannot write the old run back after the unlink.
    with locked():
        try:
            STATE_PATH.unlink()
        except FileNotFoundError:
            pass
        except OSError:
            log_event(
                logger,
                "correction.crossover_v2_state_clear_failed",
                level=logging.WARNING,
            )


def persist_failure(
    session_id: str, code: str | None, *, detail: str = "", failed_roles: Sequence[str] = (),
) -> None:
    """Write the session and its failure, if any; the same session keeps its ``execution``."""
    # One hold from reading the state being replaced to writing its successor:
    # a write between them (a run's restore result) would otherwise be lost.
    with locked():
        prior = load() or {}
        state: dict[str, Any] = {
            "session_id": session_id,
            "failure": {
                "code": code,
                **({"detail": detail} if detail else {}),
                "at": time.time(),
                **({"failed_roles": [str(role) for role in failed_roles]} if failed_roles else {}),
            } if code else None,
        }
        if prior.get("session_id") == session_id and prior.get("execution"):
            state["execution"] = prior["execution"]
        save(state)


def persist_terminal_failure(
    session_id: str, code: str, *, detail: str = "", failed_roles: Sequence[str] = (),
) -> None:
    """Write a session's terminal failure; a write past a commit point waits longer."""
    with locked(timeout_s=POST_COMMIT_STATE_LOCK_TIMEOUT_S):
        persist_failure(session_id, code, detail=detail, failed_roles=failed_roles)
