# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Per-run evidence cache for jasper-doctor (ADR-0233 rule 4).

Each evidence source is read once per run; checks are functions over the cache. A reader
here owns only the read and its fail-soft shape; the verdict stays in the check.

Test seams: patch this module's reader functions (``read_status_socket``,
``read_unit_states``, ``read_unit_property``) or ``evidence.seed(key, value)`` a memo entry
directly; the keys are the ones the public methods build.
"""
from __future__ import annotations

import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Generic, TypeVar, cast

from ...control.system_metrics import VCGENCMD_INTERVAL_SEC
from jasper.platform.env_load import parse_env_mapping
from ...platform.status_socket import FANIN_STATUS_SOCKET, OUTPUTD_STATUS_SOCKET, read_status_socket
from jasper.platform.service_units import (
    DOCTOR_UNIT_ROSTER,
    read_unit_property,
    read_unit_states,
)
from ._shared import nested_dict
from ._shared import install_profile_is_streambox as _install_profile_is_streambox

if TYPE_CHECKING:
    from jasper.platform.status_types import FaninStatus, OutputdStatus

T = TypeVar("T")
P = TypeVar("P", default=dict[str, Any])

STATUS_TIMEOUT_SECONDS = 2.0
STATUS_RETRY_DELAY_SECONDS = 0.1
UNIT_SHOW_TIMEOUT_SECONDS = 10.0

DOCTOR_MAX_CONCURRENCY = 8
DOCTOR_CHECK_TIMEOUT_SECONDS = 15.0
# Memo key: how many probe checks the run left out, for the report header.
PROBES_NOT_RUN = "probes_not_run"

_LOOPBACK_STATUS_GLOB = "/proc/asound/Loopback/pcm0p/sub*/status"


@dataclass(frozen=True)
class StatusRead(Generic[P]):
    """One daemon's STATUS reply, or why it could not be read."""

    payload: P | None
    error: BaseException | None = None
    # Wall-clock time of the read, for a caller (system_metrics_current) that must compare
    # it against a sample timestamp in the payload. None for every other read.
    fetched_at: float | None = None

    @property
    def unreachable(self) -> bool:
        return isinstance(self.error, (OSError, TimeoutError))


def _read_status(path: str, timeout: float) -> StatusRead:
    """One STATUS read, retried once after ``STATUS_RETRY_DELAY_SECONDS`` when the socket
    is absent or refusing: a daemon restarting mid-run answers on the second attempt."""
    try:
        return StatusRead(read_status_socket(path, timeout=timeout))
    except (ConnectionRefusedError, FileNotFoundError):
        time.sleep(STATUS_RETRY_DELAY_SECONDS)
    except Exception as exc:  # noqa: BLE001 — classified by the caller
        return StatusRead(None, exc)
    try:
        return StatusRead(read_status_socket(path, timeout=timeout))
    except Exception as exc:  # noqa: BLE001 — classified by the caller
        return StatusRead(None, exc)


def _loopback_substreams() -> dict[int, str]:
    """Full status text per snd-aloop playback substream index; a closed substream reads
    ``closed``. Full text because ``renderers._fanin_lane_busy_owner_matches`` needs the
    ``owner_pid`` line after ``state:``."""
    import glob
    import re

    out: dict[int, str] = {}
    for status_path in glob.glob(_LOOPBACK_STATUS_GLOB):
        m = re.search(r"/sub(\d+)/status$", status_path)
        if not m:
            continue
        try:
            with open(status_path, encoding="utf-8") as f:
                out[int(m.group(1))] = f.read()
        except OSError:
            continue
    return out


def _read_asound_conf_text(path: Path) -> str | None:
    """One ALSA config's text with its comment lines dropped, or None when it could not be
    read. A commented-out block is not one the box resolves."""
    try:
        text = path.read_text()
    except OSError:
        return None
    return "\n".join(
        line for line in text.splitlines() if not line.lstrip().startswith("#")
    )


def _read_env_mapping(path: str) -> dict[str, str] | None:
    """One env file's parsed mapping, or None when it is missing or unreadable."""
    try:
        text = Path(path).read_text(encoding="utf-8")
    except OSError:
        return None
    return parse_env_mapping(text)


def _parked_as_bonded_follower() -> bool:
    """True when this speaker is an ACTIVE bonded multiroom FOLLOWER, whose
    renderer/source stack is parked on purpose. Fail-open to NOT-parked: a broken read
    must never mask a real failure on a solo speaker."""
    try:
        from ...grouping.effective_role import (
            effective_local_sources_park_reason,
        )

        cfg = evidence.grouping_config()
        return effective_local_sources_park_reason(cfg) is not None
    except Exception:  # noqa: BLE001 — fail-open
        return False


class Evidence:
    def __init__(self) -> None:
        self._memo: dict[str, Any] = {}
        self._locks: dict[str, threading.Lock] = {}
        self._guard = threading.Lock()

    def reset(self) -> None:
        with self._guard:
            self._memo.clear()
            self._locks.clear()

    def seed(self, key: str, value: Any) -> None:
        with self._guard:
            self._memo[key] = value

    def get(self, key: str, read: Callable[[], T]) -> T:
        """The memoized value for ``key``. Checks that run concurrently on one key wait
        for the single read."""
        with self._guard:
            if key in self._memo:
                return self._memo[key]
            lock = self._locks.setdefault(key, threading.Lock())
        with lock:
            with self._guard:
                if key in self._memo:
                    return self._memo[key]
            value = read()
            with self._guard:
                self._memo[key] = value
            return value


    def daemon_status(
        self, path: str, *, timeout: float = STATUS_TIMEOUT_SECONDS,
    ) -> StatusRead:
        return self.get(f"status:{path}", lambda: _read_status(path, timeout))

    def fanin_status(self) -> StatusRead[FaninStatus]:
        return cast("StatusRead[FaninStatus]", self.daemon_status(FANIN_STATUS_SOCKET))

    def outputd_status(self) -> StatusRead[OutputdStatus]:
        return cast("StatusRead[OutputdStatus]", self.daemon_status(OUTPUTD_STATUS_SOCKET))


    def unit_states(self) -> dict[str, dict[str, Any]] | None:
        """Every rostered unit's state from one ``systemctl show``; None when
        systemctl is unavailable on this host."""
        return self.get(
            "units",
            lambda: read_unit_states(
                DOCTOR_UNIT_ROSTER, timeout=UNIT_SHOW_TIMEOUT_SECONDS,
            ),
        )

    def unit_state(self, unit: str) -> dict[str, Any] | None:
        """One unit's state (see ``service_units.parse_systemctl_show_units`` for the
        keys); a unit off the roster costs one extra read.

        None means UNKNOWN, never "not installed": systemctl unavailable, or a reply that
        carries no record under this name (an alias whose canonical ``Id`` differs). A
        unit systemd does not know answers with ``load_state == "not-found"``."""
        states = self.unit_states()
        if states is None:
            return None
        if unit in states:
            return states[unit]
        extra = self.get(
            f"unit:{unit}",
            lambda: read_unit_states((unit,), timeout=UNIT_SHOW_TIMEOUT_SECONDS),
        )
        if extra is None:
            return None
        return extra.get(unit)

    def unit_active(self, unit: str) -> bool | None:
        """True/False from ActiveState; None when systemctl is unavailable."""
        state = self.unit_state(unit)
        if state is None:
            return None
        return state.get("active_state") == "active"

    def unit_property(self, prop: str, units: tuple[str, ...]) -> list[str] | None:
        """A property outside SHOW_PROPERTIES for several full unit names in one call, in
        input order; None when systemctl is unavailable or the reply shape is not one
        value per unit."""
        return self.get(
            f"prop:{prop}:{','.join(units)}",
            lambda: read_unit_property(
                prop, units, timeout=UNIT_SHOW_TIMEOUT_SECONDS,
            ),
        )


    def mem_total_kb(self) -> int | None:
        """``MemTotal``, in KiB, a boot-time constant. ``None`` when ``/proc/meminfo`` is
        unreadable.

        ``MemAvailable`` must NOT be memoized here: ``check_memory_headroom`` samples it
        LIVE inside its ``memory-sample`` exclusive lane so it is never observed while
        ``voice.check_provider_importable`` (the same lane) is transiently depressing it.
        """
        from jasper.platform.memory_policy import meminfo_kb

        return self.get("mem_total_kb", lambda: meminfo_kb("MemTotal"))

    def system_metrics_current(self) -> dict[str, Any] | None:
        """The snapshot's ``metrics.current`` block when fresh within 2x
        ``VCGENCMD_INTERVAL_SEC``, else None. jasper-control is the only vcgencmd poller
        (ADR-0226)."""
        snapshot = self.control_system_snapshot()
        metrics = nested_dict(snapshot.payload, "metrics")
        if metrics is None:
            return None
        sampled_at = metrics.get("last_sample_at")
        if not isinstance(sampled_at, (int, float)):
            return None
        fetched_at = snapshot.fetched_at
        if fetched_at is None or fetched_at - sampled_at > 2 * VCGENCMD_INTERVAL_SEC:
            return None
        current = metrics.get("current")
        return current if isinstance(current, dict) else None

    def asound_conf_text(self, path: Path) -> str | None:
        """``path``'s non-comment text. None when the file is missing or unreadable; a
        caller that must tell those two apart tests ``path.exists()`` itself."""
        return self.get(f"asound_conf:{path}", lambda: _read_asound_conf_text(path))

    def loopback_substreams(self) -> dict[int, str]:
        return self.get("loopback_substreams", _loopback_substreams)

    def fanin_env(self) -> dict[str, str] | None:
        """``fanin.env``'s parsed mapping. None when it is missing or unreadable."""
        from jasper.platform.env_load import FANIN_ENV_PATH  # lazy: tests patch env_load.FANIN_ENV_PATH at call time

        return self.get("fanin_env", lambda: _read_env_mapping(FANIN_ENV_PATH))

    def outputd_env(self) -> dict[str, str] | None:
        """``outputd.env``'s own parsed mapping, NOT the layered
        ``audio_runtime_outputd.outputd_reconciled_env``. None when it could not be
        read."""
        from jasper.platform.env_load import OUTPUTD_ENV_PATH  # lazy: tests patch env_load.OUTPUTD_ENV_PATH at call time

        return self.get("outputd_env", lambda: _read_env_mapping(OUTPUTD_ENV_PATH))

    def parked_bonded_follower(self) -> bool:
        return self.get("parked_bonded_follower", _parked_as_bonded_follower)

    def grouping_config(self) -> Any:
        from ...grouping.config import load_config

        return self.get("grouping_config", load_config)

    def saved_topology_for_wire(self) -> Any:
        """Fail-soft to None; see ``route.ring_readiness.load_topology_for_wire``."""
        from ...route.ring_readiness import load_topology_for_wire

        return self.get("saved_topology_for_wire", load_topology_for_wire)

    def camilla_config_path(self) -> str | None:
        """The config path CamillaDSP's statefile names; None when the statefile is
        unreadable or names nothing."""
        from .correction import active_camilla_config_path

        _statefile, path = self.get("camilla_config", active_camilla_config_path)
        return path

    def camilla_config_text(self) -> str | None:
        """The loaded CamillaDSP config's text; None when there is no config path or it
        cannot be read."""

        def read() -> str | None:
            path = self.camilla_config_path()
            if not path:
                return None
            try:
                with open(path, encoding="utf-8") as f:
                    return f.read()
            except OSError:
                return None

        return self.get("camilla_config_text", read)

    def boot_config_text(self) -> str | None:
        """``config.txt``'s content; None when it could not be read."""
        from ...output.config_txt import read_boot_config_or_none

        return self.get("boot_config_text", read_boot_config_or_none)

    def output_hardware_state(self) -> Any:
        from jasper.output.classify import load_state

        return self.get("output_hardware_state", load_state)

    def output_hardware_degraded(self) -> bool:
        """The reconciler's last pass found a probe it depends on unavailable (see
        ``output_hardware.degraded_marker_path``)."""
        from jasper.output.classify import degraded_marker_path

        return self.get(
            "output_hardware_degraded", lambda: degraded_marker_path().is_file(),
        )

    def output_topology(self) -> Any:
        from jasper.output.topology_store import load_output_topology

        return self.get("output_topology", load_output_topology)

    def output_topology_strict(self) -> Any:
        """The fail-closed topology load (ADR-0233 rule 4). :meth:`output_topology` fails
        soft to an empty draft; a safety-authorizing caller needs to see a corrupt or
        unreadable saved topology, so ``OutputTopologyError`` propagates here uncaught."""
        from jasper.output.topology_store import load_output_topology_strict

        return self.get("output_topology_strict", load_output_topology_strict)

    def mic_presence(self) -> Any:
        from jasper.voice.mic_presence import read_mic_presence

        return self.get("mic_presence", read_mic_presence)

    def install_profile_is_streambox(self) -> bool:
        return self.get("install_profile_is_streambox", _install_profile_is_streambox)

    def streambox_awaiting_accessory(self) -> bool:
        """ADR-0217: streambox tier, no mic-bearing accessory armed yet."""
        return (
            self.install_profile_is_streambox()
            and not self.mic_presence().accessory_present
        )

    def active_speaker_setup_status(self) -> Any:
        from jasper.active_speaker.tune.apply.status import read_active_speaker_setup_status

        return self.get(
            "active_speaker_setup_status", read_active_speaker_setup_status,
        )

    def control_state(self) -> StatusRead:

        def read() -> StatusRead:
            from ...platform.control_client import get_state

            try:
                return StatusRead(get_state())
            except Exception as exc:  # noqa: BLE001
                return StatusRead(None, exc)

        return self.get("control_state", read)

    def voice_state(self) -> dict[str, Any] | None:
        """jasper-voice's block in jasper-control's /state."""
        payload = self.control_state().payload
        voice = payload.get("voice") if isinstance(payload, dict) else None
        return voice if isinstance(voice, dict) else None

    def control_system_snapshot(self) -> StatusRead:
        """jasper-control's /system/snapshot, fetched once per run; the read
        carries its own fetch time for ``system_metrics_current``'s
        freshness check, so the timestamp is tied to this exact snapshot
        regardless of how much later it is consumed."""

        def read() -> StatusRead:
            from ...platform.control_client import get_system_snapshot

            fetched_at = time.time()
            try:
                return StatusRead(get_system_snapshot(), fetched_at=fetched_at)
            except Exception as exc:  # noqa: BLE001
                return StatusRead(None, exc, fetched_at=fetched_at)

        return self.get("control_system_snapshot", read)


evidence = Evidence()

__all__ = [
    "DOCTOR_CHECK_TIMEOUT_SECONDS",
    "DOCTOR_MAX_CONCURRENCY",
    "Evidence",
    "StatusRead",
    "evidence",
]
