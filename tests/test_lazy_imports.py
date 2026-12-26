# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import importlib.util
import os
import subprocess
import sys
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[1]


def _run_probe(probe: str) -> dict[str, bool]:
    out = subprocess.check_output(
        [sys.executable, "-c", probe],
        stderr=subprocess.STDOUT,
        text=True,
        cwd=ROOT,
        env={**os.environ, "PYTHONPATH": str(ROOT)},
    )
    result: dict[str, bool] = {}
    for line in out.splitlines():
        if "=" in line and line.split("=", 1)[1].strip() in {"true", "false"}:
            k, v = line.split("=", 1)
            result[k.strip()] = v.strip() == "true"
    return result


def _module_installed(name: str) -> bool:
    try:
        return importlib.util.find_spec(name) is not None
    except (ImportError, ValueError):
        return False


def test_run_probe_runs_against_the_checkout_under_test(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Every probe below must import THIS tree, whatever pytest's cwd is."""
    decoy = tmp_path / "jasper"
    decoy.mkdir()
    (decoy / "__init__.py").write_text("DECOY = True\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path)

    result = _run_probe(
        "import jasper\n"
        'print(f\'decoy_imported={str(hasattr(jasper, "DECOY")).lower()}\')\n'
    )
    assert result.get("decoy_imported") is False, (
        "_run_probe imported a `jasper` from the caller's cwd instead of the "
        "tree under test, so every probe in this file would report on the "
        "wrong checkout. Pin cwd and PYTHONPATH to ROOT."
    )


def test_importing_wake_has_no_openwakeword_side_effect() -> None:
    """jasper.voice.wake must not touch sys.modules just by being imported."""
    probe = (
        "import sys\n"
        "import jasper.voice.wake  # noqa: F401\n"
        "touched = any(m.split('.')[0] == 'openwakeword' for m in sys.modules)\n"
        "print(f'openwakeword_touched={str(touched).lower()}')\n"
    )
    result = _run_probe(probe)
    assert result.get("openwakeword_touched") is False, (
        "importing jasper.voice.wake wrote an openwakeword entry into sys.modules. "
        "The guard belongs at each import site, not at a module top — a "
        "module-top side effect reads as dead code and silently protects "
        "unrelated modules by import order."
    )


@pytest.mark.skipif(
    not _module_installed("openwakeword"),
    reason="openwakeword is not installed here; CI installs it",
)
@pytest.mark.parametrize("use", [
    pytest.param(
        "from jasper.voice.wake import WakeWordDetector as use; use('hey_jarvis')",
        id="wake",
    ),
    pytest.param("from jasper.voice.vad import SpeechVAD as use; use()", id="vad"),
    pytest.param(
        "from types import SimpleNamespace as config; "
        "from jasper.cli.doctor.wake import check_openwakeword_model as use; "
        "use(config(wake_model='hey_jarvis'))",
        id="doctor",
    ),
])
def test_an_openwakeword_import_site_works_without_sklearn(use: str) -> None:
    """One process per product import site, so no site rides on another's
    guard. See jasper/voice/openwakeword_guard.py."""
    probe = (
        "import sys\n"
        "sys.modules['sklearn'] = None  # not installed on a speaker\n"
        "try:\n"
        f"    {use}\n"
        "except BaseException:\n"
        "    pass  # missing model files are fine; the import already ran\n"
        "print('imported=' + str('openwakeword' in sys.modules).lower())\n"
    )
    assert _run_probe(probe).get("imported") is True


@pytest.mark.parametrize("module", ["sounddevice", "numpy"])
def test_doctor_import_does_not_load_portaudio(module: str) -> None:
    """jasper-doctor runs on every install and opens no audio device.
    See ADR-0233.
    """
    probe = (
        "import sys\n"
        "from jasper.cli.doctor import registered_checks\n"
        "registered_checks()\n"
        "assert 'jasper.aec.bridge_config' in sys.modules, (\n"
        "    'probe never reached bridge_config, the module whose "
        "lazy import this pins')\n"
        f"print('loaded=' + str({module!r} in sys.modules).lower())\n"
    )
    result = _run_probe(probe)
    assert result.get("loaded") is False, (
        f"importing jasper.cli.doctor pulled {module} into sys.modules. "
        "Keep the import inside the function that opens or queries a device."
    )


def test_doctor_core_scope_imports_only_its_own_modules() -> None:
    """A `--core` run must not import a check module outside CORE_MODULES —
    the modules it gets no row from are what the subset exists to skip. A
    fresh interpreter, because this one has already imported them."""
    probe = (
        "import sys\n"
        "from jasper.cli.doctor._registry import (\n"
        "    CORE_MODULES, MODULE_ROSTER, registered_checks)\n"
        "registered_checks(core_only=True)\n"
        "extra = {m for m in MODULE_ROSTER\n"
        "         if f'jasper.cli.doctor.{m}' in sys.modules} - set(CORE_MODULES)\n"
        "for name in sorted(extra):\n"
        "    print(f'leaked_{name}=true')\n"
        "print('core_scope_leaked=' + str(bool(extra)).lower())\n"
    )
    result = _run_probe(probe)
    leaked = sorted(k[len("leaked_"):] for k in result if k.startswith("leaked_"))
    assert result.get("core_scope_leaked") is False, (
        f"a --core run imported check modules outside CORE_MODULES: {leaked}. "
        "Something in a core module's import graph reaches them, so the "
        "subset pays for the modules it skips."
    )


@pytest.mark.parametrize(
    ("sys_modules_name", "result_key"),
    [
        pytest.param(
            "google.genai", "genai_loaded",
            id="voice_daemon_import_does_not_load_genai",
        ),
        pytest.param(
            "openai", "openai_loaded",
            id="voice_daemon_import_does_not_load_openai",
        ),
        pytest.param(
            "scipy", "scipy_loaded",
            id="voice_daemon_import_does_not_load_scipy",
        ),
    ],
)
def test_voice_daemon_import_does_not_load_heavy_optional_dependency(
    sys_modules_name: str, result_key: str,
) -> None:
    """Importing jasper.voice.wake_loop must not eagerly load a heavy
    optional dependency."""
    probe = (
        "import sys\n"
        "import jasper.voice.wake_loop  # noqa: F401\n"
        f"loaded = {sys_modules_name!r} in sys.modules\n"
        f"print('{result_key}=' + str(loaded).lower())\n"
    )
    result = _run_probe(probe)
    assert result.get(result_key) is False, (
        f"{sys_modules_name} was loaded into sys.modules just by importing "
        "jasper.voice.wake_loop. Heavy optional dependencies must stay lazy, "
        "inside the path that actually needs them."
    )


def test_voice_daemon_import_does_not_require_declared_leaf_dependencies() -> None:
    """Pure daemon helpers stay importable without touching leaf packages."""
    probe = (
        "import sys\n"
        "for name in ('httpx', 'rapidfuzz', 'sounddevice'):\n"
        "    sys.modules[name] = None\n"
        "import jasper.voice.wake_loop  # noqa: F401\n"
        "print('voice_daemon_imported=true')\n"
    )
    result = _run_probe(probe)
    assert result.get("voice_daemon_imported") is True


@pytest.mark.parametrize(
    ("module_to_import", "modules_that_must_stay_out"),
    [
        pytest.param(
            "jasper.control.server",
            (
                "dbus_next",
                "jasper.active_speaker.tune.applied",
                "jasper.active_speaker.declaration.draft",
                "jasper.multiroom.reconcile",
                "numpy",
                "scipy",
                "sounddevice",
            ),
            id="jasper-control",
        ),
        pytest.param(
            "jasper.control.grouping_supervisor",
            ("dbus_next", "jasper.multiroom.reconcile"),
            id="grouping-supervisor",
        ),
        pytest.param("jasper.usbsink.mic_relay", ("dbus_next",), id="jasper-usbmic"),
        pytest.param("jasper.mux", ("dbus_next",), id="jasper-mux"),
        pytest.param(
            "jasper.cli.aec_bridge", ("dbus_next", "scipy", "sounddevice"),
            id="jasper-aec-bridge",
        ),
        pytest.param(
            "jasper.voice.wake_loop",
            (
                "dbus_next",
                "yaml",
                "jasper.audio_measurement",
                "jasper.active_speaker",
            ),
            id="jasper-voice",
        ),
        # The Sound page's /state and the correction wizard's measurements page
        # read stored tuning records; the program analysis is scipy.
        pytest.param(
            "jasper.active_speaker.tune.review",
            ("scipy", "jasper.audio_measurement.program_analysis"), id="sound-state",
        ),
        pytest.param(
            "jasper.active_speaker.rounds.measurement_document",
            ("scipy", "jasper.audio_measurement.program_analysis"), id="measurements-page",
        ),
        *(pytest.param(module, ("scipy.fft", "scipy.optimize", "scipy.signal"), id=module.rpartition(".")[2])
          for module in ("jasper.web.correction_run_host", "jasper.cli.round_views.main")),
        # crossover_v2's package init re-exports only this module, and
        # measure_spec copies its vocabulary, because it is the light one.
        pytest.param(
            "jasper.active_speaker.plan.vocabulary", ("numpy",),
            id="crossover-v2-contracts",
        ),
    ],
)
def test_resident_daemon_import_leaves_oneshot_subsystems_out(
    module_to_import: str, modules_that_must_stay_out: tuple[str, ...],
) -> None:
    """A resident daemon must not pay import cost for a oneshot subsystem."""
    probe = (
        "import sys\n"
        f"import {module_to_import}  # noqa: F401\n"
        f"for name in {tuple(modules_that_must_stay_out)!r}:\n"
        "    hit = any(m == name or m.startswith(name + '.')"
        " for m in sys.modules)\n"
        "    print(name + '=' + str(hit).lower())\n"
    )
    result = _run_probe(probe)
    leaked = [n for n in modules_that_must_stay_out if result.get(n) is not False]
    assert not leaked, (
        f"importing {module_to_import} pulled {', '.join(leaked)} into "
        "sys.modules; a resident daemon pays that RSS for the life of the "
        "process. Keep the import inside the function that needs it."
    )
