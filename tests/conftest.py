# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Shared pytest fixtures and shims. See ADR-0347."""
import contextlib
import functools
import io
import itertools
import logging
import os
import socketserver
import sys
from pathlib import Path

import pytest

if sys.version_info < (3, 13):
    have = ".".join(str(n) for n in sys.version_info[:3])
    raise RuntimeError(
        f"JTS requires Python >=3.13; you're on {have}. "
        f"`requires-python` in pyproject.toml only enforces at "
        f"`pip install` time, not at venv creation, so a wrong-version "
        f"venv silently happens (most often on macOS where the default "
        f"`python3` is Apple's 3.9).\n\n"
        f"Rebuild (the extra carries the runtime packages the suite imports;\n"
        f"a bare `uv sync` installs only the dev tools):\n"
        f"  rm -rf .venv && uv sync --python 3.13 --extra full   # recommended\n"
        f"  # or:\n"
        f"  rm -rf .venv && python3.13 -m venv --upgrade-deps .venv && \\\n"
        f"    .venv/bin/pip install -e '.[full]' --group dev\n"
    )


# Tests spawn subprocesses that import `jasper`. Without this, a git worktree
# resolves `jasper` through the venv's EDITABLE install, which points at the main
# checkout, so a test can pass against code that is not under test. Set here, not
# in the lane scripts, to cover every entry point; prepended, to keep an
# operator's own PYTHONPATH.
_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.environ["PYTHONPATH"] = os.pathsep.join(
    [_REPO_ROOT, *(p for p in [os.environ.get("PYTHONPATH", "")] if p)]
)


# socketserver's `shutdown()` blocks until `serve_forever()` checks its flag, once
# per `poll_interval` (0.5 s by default), and many tests start one server each.
# This rebinds only the DEFAULT: an explicit `poll_interval=` still wins
# (tests/test_server_shutdown_latency.py). Production keeps 0.5 s, because idle
# wakeups cost more on a 1 GB Pi.
SERVER_POLL_INTERVAL_SEC = 0.01
_stdlib_serve_forever = socketserver.BaseServer.serve_forever


def _serve_forever_with_fast_shutdown(
    self: socketserver.BaseServer,
    poll_interval: float = SERVER_POLL_INTERVAL_SEC,
) -> None:
    return _stdlib_serve_forever(self, poll_interval)


socketserver.BaseServer.serve_forever = _serve_forever_with_fast_shutdown


# pytest lists the whole tests/ folder again for each file on its command line, and a CI
# shard names hundreds. One listing per run is enough.
_collect_package = pytest.Package.collect
pytest.Package.collect = functools.cache(lambda self: list(_collect_package(self)))


def pytest_addoption(parser: pytest.Parser) -> None:
    parser.addoption(
        "--regenerate-goldens",
        action="store_true",
        default=False,
        help=(
            "rewrite golden fixtures from the code under test, then fail the "
            "golden tests so the run is visibly a regeneration; review with "
            "`git diff` and re-run without the flag"
        ),
    )


@pytest.fixture
def regenerate_goldens(request: pytest.FixtureRequest) -> bool:
    """Write fixtures instead of comparing."""
    return bool(request.config.getoption("--regenerate-goldens"))


@pytest.fixture(autouse=True)
def _reset_doctor_evidence():
    """The doctor's per-run evidence memo must not leak between tests. Only a
    test that already imported the doctor pays for the reset."""
    import sys

    module = sys.modules.get("jasper.cli.doctor._evidence")
    if module is not None:
        module.evidence.reset()
    yield
    module = sys.modules.get("jasper.cli.doctor._evidence")
    if module is not None:
        module.evidence.reset()


@pytest.fixture
def real_savefig():
    """The test that asks for this keeps matplotlib's own picture writer."""


@pytest.fixture(autouse=True)
def _stub_savefig(request, monkeypatch):
    """The layout and the raster are nearly all the cost of a graph, and most tests that
    bank a round draw one or more. matplotlib loads lazily, so the first test of a
    process that draws one stays real. pytest sets autouse fixtures up in name order: a name
    before `_isolate_*` would undo monkeypatch after those fixtures restore their state."""
    figure = sys.modules.get("matplotlib.figure")
    if figure is not None and "real_savefig" not in request.fixturenames:
        monkeypatch.setattr(
            figure.Figure, "savefig", lambda _, path, **kw: Path(path).write_bytes(b"\x89PNG")
        )


@pytest.fixture(autouse=True)
def _isolate_environ():
    saved = os.environ.copy()
    try:
        yield
    finally:
        for k in set(os.environ.keys()) - set(saved.keys()):
            del os.environ[k]
        for k, v in saved.items():
            if os.environ.get(k) != v:
                os.environ[k] = v


_host_state_dirs = itertools.count()

# (env var, file name). An absent file is the hermetic baseline.
_HOST_STATE_FILES = (
    # identity.reader.resolve_hostname falls back to the env or DEFAULT_HOSTNAME.
    ("JASPER_IDENTITY_FILE", "identity.env"),
    ("JASPER_IDENTITY_CHECKED_FILE", "jasper-identity.checked"),
    # output_hardware.load_state() returns None when absent.
    ("JASPER_OUTPUT_HARDWARE_STATE_PATH", "output_hardware.json"),
    # A host's real tripped boot-loop guard must not leak into drift tests.
    ("JASPER_BOOTLOOP_MARKER_FILE", "state.json"),
    # A test must not write the host's reboot record, and /state must not read the
    # host's parks or firmware.
    ("JASPER_REBOOT_RECORD_DIR", "reboot"),
    ("JASPER_FIRMWARE_RSTS", "rsts"),
    ("JASPER_PARK_DIR", "jasper-park"),
)


@pytest.fixture(autouse=True)
def _isolate_host_state_paths(tmp_path_factory, monkeypatch):
    root = tmp_path_factory.getbasetemp() / "host-state"
    root.mkdir(exist_ok=True)
    scratch = root / str(next(_host_state_dirs))
    scratch.mkdir()
    for env_var, name in _HOST_STATE_FILES:
        monkeypatch.setenv(env_var, str(scratch / name))
    (scratch / "reboot").mkdir()
    monkeypatch.setattr(
        "jasper.camilla.apply.CANONICAL_DSP_WRITER_LOCK_PATH", scratch / ".dsp_apply.lock"
    )


@pytest.fixture(autouse=True)
def _isolate_canonical_target_provider():
    """Reset the process-global canonical main_volume target around each test."""
    from jasper.camilla import client as camilla

    saved = camilla._canonical_target_db_provider
    camilla.set_canonical_target_db_provider(None)
    try:
        yield
    finally:
        camilla.set_canonical_target_db_provider(saved)


@pytest.fixture(autouse=True)
def _isolate_process_volume_owner():
    """Reset the process-global fader owner around each test."""
    from jasper.camilla import volume_owner

    saved = volume_owner.volume_owner()
    volume_owner.install_volume_owner(None)
    try:
        yield
    finally:
        volume_owner.install_volume_owner(saved)


@pytest.fixture(autouse=True)
def _isolate_jasper_logger_level():
    """Restore the process-global Jasper logger level after each test."""
    logger = logging.getLogger("jasper")
    level = logger.level
    try:
        yield
    finally:
        logger.setLevel(level)


@pytest.fixture(autouse=True)
def _isolate_root_logger_filters():
    """Undo any filter a test's real ``main()`` left on a root handler."""
    snapshot = [(h, h.filters[:]) for h in logging.getLogger().handlers]
    try:
        yield
    finally:
        for handler, filters in snapshot:
            handler.filters[:] = filters


def seat_process_volume_owner(monkeypatch, set_fader_db, get_fader_db) -> None:
    """Seat a real ``VolumeOwner`` over one (set, get) fader pair."""
    import jasper.camilla.volume_owner as volume_owner_module

    monkeypatch.setattr(
        volume_owner_module,
        "_process_owner",
        volume_owner_module.VolumeOwner(
            set_fader_db=set_fader_db, get_fader_db=get_fader_db,
        ),
    )


def owner_door(set_fader_db, get_fader_db):
    """The session's ``VolumeDoor`` with its own owner, a real measurement claim
    and a PHYSICAL read, as production binds it."""
    from jasper.active_speaker.crossover_v2.volume_claim import MeasurementVolumeClaim, OwnerVolumeDoor  # lazy: conftest loads for every test
    from jasper.camilla.volume_owner import VolumeOwner  # lazy: conftest loads for every test

    owner = VolumeOwner(set_fader_db=set_fader_db, get_fader_db=get_fader_db)
    return OwnerVolumeDoor(owner, read_fader=get_fader_db, claim=MeasurementVolumeClaim(owner))


@pytest.fixture
def a_process_with_a_volume_owner(monkeypatch):
    """The precondition of every crossover-v2 session in production."""
    fader = {"db": -20.0}

    async def _set(db: float) -> bool:
        fader["db"] = float(db)
        return True

    async def _get() -> float:
        return fader["db"]

    seat_process_volume_owner(monkeypatch, _set, _get)


@pytest.fixture
def no_real_pi_paths(tmp_path, monkeypatch):
    """Point ``round_inputs``' two on-Pi defaults at absent temp files."""
    from jasper.active_speaker.crossover_v2 import round_inputs

    for name in (
        "DRIVERS_DEFAULT_PATH",
        "APPLIED_PROFILE_DEFAULT_PATH",
    ):
        monkeypatch.setattr(round_inputs, name, tmp_path / f"unset-{name}.json")


@contextlib.contextmanager
def bare_root_logger():
    """The root and ``jasper`` loggers as a fresh interpreter has them, restored on exit."""
    root, jasper = logging.getLogger(), logging.getLogger("jasper")
    saved = (root.handlers[:], root.level, jasper.handlers[:], jasper.level)
    root.handlers[:], jasper.handlers[:] = [], []
    jasper.setLevel(logging.NOTSET)
    try:
        yield root
    finally:
        root.handlers[:], root.level, jasper.handlers[:], jasper.level = saved


@pytest.fixture
def logging_sandbox(monkeypatch):
    from jasper.platform import flight_recorder as fr

    with bare_root_logger() as root:
        console = logging.StreamHandler(io.StringIO())
        root.addHandler(console)
        root.setLevel(logging.INFO)
        monkeypatch.setattr(fr, "_ring", None, raising=False)
        yield console
