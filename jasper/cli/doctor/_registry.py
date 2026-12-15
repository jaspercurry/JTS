# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Ordered registry for jasper-doctor checks.

A check is registered by the module of the subsystem it observes, and
``MODULE_ROSTER`` below is the display order (ADR-0233 rule 4): checks
appear module by module in roster order, and within a module in source
order. Registering from a module the roster does not name is an
import-time error, so a new module has to be given a position before it
can run.

- **The bare-vs-tuple distinction.** A check with ``needs_cfg=False`` is
  emitted as a bare function, so the harness derives its displayed/crash
  label from ``fn.__name__`` (``check_env_file`` → ``"env file"``). A
  check with ``needs_cfg=True`` is emitted as ``(label, fn bound to cfg)``
  — the explicit label plus the ``cfg`` binding.

- **Async and hardware-sensitive checks carry explicit metadata.** A
  check flagged ``is_async=True`` is awaited directly by the harness.
  A check with ``exclusive_group=`` may still run while unrelated checks
  are in flight, but only one check in that group runs at a time. This
  keeps ALSA/proc evidence probes from observing one another's temporary
  opens while still allowing the rest of the subprocess-heavy doctor to
  run concurrently.

- **``core=True`` puts a check in ``--core``** (ADR-0233 rule 5); a
  ``--core`` run imports only ``CORE_MODULES``.

- **``needs=`` names the rows a check depends on** by id (the needed
  check's function name). When a needed row fails, the harness reports the
  dependent as ``skipped`` instead of running it (ADR-0488). A ``core``
  check takes no ``needs``, so ``--core`` runs every one of its checks.

- **``probe=True`` keeps a check out of the default run** (ADR-0488
  decision 6): it starts a process, opens an ALSA device, reads the
  journal, imports a heavy module or calls off the box. ``--probe`` runs
  it; ``--core`` runs its own probes whatever the flags say.
"""
from __future__ import annotations

import importlib
from dataclasses import dataclass, field
from typing import Awaitable, Callable, Literal, TypeVar

from ._shared import CheckResult, REASON_MODULE_IMPORT_FAILED, redacted_detail

F = TypeVar(
    "F", bound=Callable[..., CheckResult] | Callable[..., Awaitable[CheckResult]]
)

MODULE_ROSTER: tuple[str, ...] = (
    "env",
    "voice",
    "cues",
    "audio",
    "active_speaker",
    "boot_config",
    "wake",
    "renderers",
    "privsep",
    "secret_compartments",
    "web",
    "correction",
    "memory",
    "drift",
    "units",
    "resilience",
    "recovery",
    "aec",
    "audio_runtime_fanin",
    "audio_runtime_camilla",
    "audio_runtime_ring",
    "audio_runtime_outputd",
    "usbsink",
    "network",
    "peering",
    "grouping",
)

_ROSTER_POSITION: dict[str, int] = {
    module: position for position, module in enumerate(MODULE_ROSTER)
}

CORE_MODULES: frozenset[str] = frozenset({
    "renderers",
    "privsep",
    "web",
    "units",
    "resilience",
    "audio_runtime_fanin",
    "audio_runtime_camilla",
    "audio_runtime_ring",
    "audio_runtime_outputd",
})

STREAMBOX_OMITTED_DOCTOR_MODULES = frozenset({
    # "voice" is NOT here — 4 of its voice-provider checks self-gate on
    # ADR-0217 (streambox_awaiting_accessory); the other 2
    # (check_provider_key, check_spend_cap) plus its 4 cloud-integration
    # checks (Google, Home Assistant, Citi Bike) are named individually in
    # STREAMBOX_OMITTED_DOCTOR_CHECKS instead.
    "cues",
    "wake",
    "aec",
})

STREAMBOX_OMITTED_DOCTOR_CHECKS = frozenset({
    "check_mic_card_matches_config",
    "check_mic_capture",
    "check_tts_open",
    # Unlike their voice module neighbours, these need Config fields
    # (voice_provider, API keys, daily_spend_cap_*, integration settings) the
    # streambox doctor cfg (_cli._local_audio_config_from_env) does not
    # carry, so reading them would be a false verdict rather than a skip.
    # Remove once that cfg surface carries the voice Config fields, and gate
    # on live accessory presence like check_provider_importable instead.
    "check_provider_key",
    "check_spend_cap",
    "check_google_tokens",
    "check_google_routes",
    "check_home_assistant",
    "check_citibike",
    "check_subway",
    "check_bus",
})


@dataclass(frozen=True)
class RegisteredCheck:
    """One registry entry; ``module`` and ``label`` follow the roster and
    needs_cfg rules from the module docstring."""

    module: str
    func: Callable[..., CheckResult] | Callable[..., Awaitable[CheckResult]]
    needs_cfg: bool = False
    is_async: bool = False
    label: str = ""
    exclusive_group: str = ""
    timeout_s: float = 0.0
    core: bool = False
    needs: tuple[str, ...] = ()
    probe: bool = False

    @property
    def id(self) -> str:
        return self.func.__name__


_REGISTRY: list[RegisteredCheck] = []
@dataclass(frozen=True)
class GateVerdict:
    """What a module gate read (ADR-0488 decision 8). ``off`` needs positive
    evidence: the owner read the state cleanly and it says off. ``unknown``
    (the state could not be read) runs the module under one ``warn`` row."""

    state: Literal["on", "off", "unknown"]
    reason: str = ""
    evidence: dict[str, str | int | float | bool | None] = field(default_factory=dict)


@dataclass(frozen=True)
class ModuleGate:
    fn: Callable[[], GateVerdict]
    runs_when_off: frozenset[str]


_MODULE_GATES: dict[str, ModuleGate] = {}


def doctor_module_gate(
    *, runs_when_off: tuple[str, ...] = (),
) -> Callable[[Callable[[], GateVerdict]], Callable[[], GateVerdict]]:
    """Register the decorated function as its module's gate. When it says
    ``off``, one ``skipped`` row stands in for the module's checks, except
    the check ids in ``runs_when_off``: rows that can find a leftover of the
    on state on an off box."""

    def register(fn: Callable[[], GateVerdict]) -> Callable[[], GateVerdict]:
        module = fn.__module__.rsplit(".", 1)[-1]
        _MODULE_GATES[module] = ModuleGate(fn, frozenset(runs_when_off))
        return fn

    return register


def module_gate(module: str) -> ModuleGate | None:
    return _MODULE_GATES.get(module)


def doctor_check(
    *,
    label: str = "",
    needs_cfg: bool = False,
    is_async: bool = False,
    exclusive_group: str = "",
    timeout_s: float = 0.0,
    core: bool = False,
    needs: tuple[str, ...] = (),
    probe: bool = False,
) -> Callable[[F], F]:
    """Register a doctor check and return it unchanged.

    The decorator is additive — it registers metadata and returns ``fn``
    unchanged, so it stays directly importable and unit-testable.

    Display position comes from the defining module's entry in
    ``MODULE_ROSTER``; it is not a per-check argument.

    Args:
        label: explicit display/crash label. Required for ``needs_cfg``
            checks. Leave empty for bare checks so the label is derived
            from ``__name__``.
        needs_cfg: True iff the check takes the ``Config`` argument.
        is_async: True for checks implemented as async callables.
        exclusive_group: Optional serialization key for probes that are
            individually safe but can perturb one another when run at the
            same instant (for example, ALSA open probes and `/proc/asound`
            ownership reads). Empty string means no exclusive lane.
        timeout_s: hang guard in seconds for one row that legitimately
            outlasts the run's (``run_async(check_timeout=)``) on the smallest
            supported box. The row runs under the longer of the two. 0 means
            the run's guard.
        core: True iff ``--core`` runs this check. The defining module
            must be in ``CORE_MODULES``, or ``--core`` would never import
            it, and the check may not take ``needs_cfg``: a ``--core`` run
            builds no ``Config``.
        needs: ids of rows that must not have failed for this check to
            run. Each must precede this check in roster order; one that
            does not, or is absent from the run, is not waited on.
        probe: True iff only ``--probe`` (or ``--core``, for a core
            check) runs this check.
    """

    def _register(fn: F) -> F:
        if core and needs_cfg:
            raise ValueError(
                f"{fn.__name__} is core=True and needs_cfg=True; --core runs "
                "with no Config built (jasper/cli/doctor/_cli.py)."
            )
        module = fn.__module__.rsplit(".", 1)[-1]
        if module not in _ROSTER_POSITION:
            raise ValueError(
                f"{module}.{fn.__name__} registers a doctor check from a "
                "module MODULE_ROSTER does not name; add the module to the "
                "roster at the position its checks should display."
            )
        if core and needs:
            raise ValueError(
                f"{fn.__name__} is core=True with needs=; --core must run "
                "every one of its checks (ADR-0248)."
            )
        _REGISTRY.append(
            RegisteredCheck(
                module=module,
                func=fn,
                needs_cfg=needs_cfg,
                is_async=is_async,
                label=label,
                exclusive_group=exclusive_group,
                timeout_s=timeout_s,
                core=core,
                needs=needs,
                probe=probe,
            )
        )
        return fn

    return _register


def registered_checks(
    *,
    core_only: bool = False,
    only: str | None = None,
) -> list[RegisteredCheck]:
    """All registered checks in canonical order, importing what it needs.

    Modules follow ``MODULE_ROSTER``; within a module, source order. The
    sort is stable over the append-ordered registry, so the sequence is
    independent of the order in which the per-domain modules happened to
    be imported. ``only``, when given, restricts both the import and the
    result to that one module (composes with ``core_only``: both
    conditions apply) — the caller's ``--only`` skips the work, not just
    the display.
    """
    wanted = CORE_MODULES if core_only else frozenset(MODULE_ROSTER)
    if only is not None:
        wanted = wanted & {only}
    failed: dict[str, Exception] = {}
    for name in wanted:
        try:
            importlib.import_module(f".{name}", __package__)
        except Exception as e:  # noqa: BLE001
            failed[name] = e
    entries = [
        c for c in _REGISTRY
        if c.module in wanted and c.module not in failed
        and (not core_only or c.core)
    ]
    entries += [_import_failed_entry(m, e) for m, e in failed.items()]
    return sorted(entries, key=lambda c: _ROSTER_POSITION[c.module])


def _import_failed_entry(module: str, exc: Exception) -> RegisteredCheck:
    """One failing row in place of every row a module that cannot import
    would have registered, so the rest of the run still gives a verdict."""
    missing = exc.name if isinstance(exc, ImportError) and exc.name else ""
    detail = redacted_detail(
        f"module failed to import: {type(exc).__name__}"
        + (f" ({missing})" if missing else "")
    )
    label = f"{module} module"

    def check_module_import() -> CheckResult:
        return CheckResult(
            label, "fail", detail, reason=REASON_MODULE_IMPORT_FAILED,
        )

    check_module_import.__name__ = f"check_{module}_module_import"

    return RegisteredCheck(
        module=module, func=check_module_import, label=label, core=True,
    )
