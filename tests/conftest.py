# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Pytest configuration.
Holds a Python version guard, a socketserver shutdown shim and an autouse os.environ restore fixture.
See ADR-0347.
"""
import contextlib
import io
import itertools
import logging
import os
import socketserver
import sys

import pytest

if sys.version_info < (3, 13):
    have = ".".join(str(n) for n in sys.version_info[:3])
    raise RuntimeError(
        f"JTS requires Python >=3.13; you're on {have}. "
        f"`requires-python` in pyproject.toml only enforces at "
        f"`pip install` time, not at venv creation, so a wrong-version "
        f"venv silently happens (most often on macOS where the default "
        f"`python3` is Apple's 3.9).\n\n"
        f"Rebuild (the extras carry the runtime packages the suite imports;\n"
        f"a bare `uv sync` installs only the dev tools):\n"
        f"  rm -rf .venv && uv sync --extra full --extra streambox   # recommended\n"
        f"  # or:\n"
        f"  rm -rf .venv && python3.13 -m venv --upgrade-deps .venv && \\\n"
        f"    .venv/bin/pip install -e '.[full]' --group dev\n"
    )


# --- subprocesses must import the tree under test ----------------------
#
# 141 test files spawn a subprocess that imports `jasper` (a scripts/ entry
# point or a console script); 9 of them pass an explicit PYTHONPATH. The
# other ~132 inherit the parent env, and `jasper` then resolves through the
# venv's EDITABLE install — a .pth finder pinned to the checkout the venv was
# built in. That is the right tree in a plain clone and the WRONG one in a
# git worktree, where the venv belongs to the main checkout and the main
# checkout sits on whatever branch its own agent left it on.
#
# The failure mode that matters is not the loud one. On 2026-09-01 a worktree
# lane reported 5 failures in a script test because the main
# checkout was mid-refactor on another branch and had no `analytic_signal` —
# an ImportError, so it was noticed. Had that branch merely CHANGED the
# function's behavior instead of removing it, those tests would have PASSED
# while validating code that is not the code under test, in a lane whose
# whole job is to gate a merge.
#
# Setting it here rather than in the lane scripts covers every entry point
# (scripts/test-fast, scripts/test-merge, a bare pytest, an IDE runner) and
# every spawn shape, and prepending keeps an operator's own PYTHONPATH.
# No-op in CI and in a plain clone, where this path is already the one the
# editable install points at.
_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.environ["PYTHONPATH"] = os.pathsep.join(
    [_REPO_ROOT, *(p for p in [os.environ.get("PYTHONPATH", "")] if p)]
)


# --- socketserver shutdown latency -------------------------------------
#
# 23 test files spin a throwaway ThreadingHTTPServer per test (51 call
# sites) to exercise the wizard/control HTTP surfaces. socketserver's
# `shutdown()` blocks until the `serve_forever()` loop notices the
# shutdown flag, and that loop only checks it once per `poll_interval` —
# which defaults to 0.5 s. So every one of those tests paid up to half a
# second of pure teardown sleep.
#
# Measured on this machine, one start/request/shutdown cycle:
#   default (0.5 s poll) : ~500 ms median  (max 502 ms)
#   poll_interval=0.01   :   ~11 ms median (max  13 ms)
#
# Quote the MEDIAN, not the mean: the mean wanders between runs (418-500 ms
# observed) because a fraction of cycles hit a race where the accept loop
# notices the shutdown flag without ever consulting poll_interval. That race
# is real and is why tests/test_server_shutdown_latency.py asserts the
# explicit-override property by interception rather than by timing.
#
# tests/test_control_server.py alone has 233 tests and spent ~90 s almost
# entirely here (~9 s after); the 23 affected files (51 call sites, exactly
# one already passing poll_interval) were together ~23% of LOCAL suite
# runtime, and a local full-suite A/B moved 483 s -> 346 s at -n 4.
#
# The CI gain is smaller, and the reason matters. Measured on CI (py3.13):
# 358 s against a 428-431 s baseline, i.e. about -17%, not the -28% the
# local A/B suggests.
#
# Fewer cores recover LESS of this, not more. On a 10-core box with -n 4
# there are idle cores, so a worker parked in select() is pure added wall
# time and removing it returns ~1:1. On a 4-vCPU runner with -n 4 a parked
# worker yields its core to a sibling's CPU-bound work, so part of the sleep
# was already hidden behind useful work and cannot be recovered. Do not
# re-derive this as "the sleep is identical regardless of CPU count" — that
# reasoning is backwards and predicts the wrong direction.
#
# Lowering the default is still a pure latency win: poll_interval only
# controls how often the accept loop wakes to re-check the flag, so it
# changes no request handling, no ordering, and no isolation. Tests that
# want a different cadence still pass `poll_interval=` explicitly, which
# continues to win because this only rebinds the DEFAULT
# (tests/test_control_server.py's serve_forever heartbeat test is the live
# example, and tests/test_server_shutdown_latency.py pins the forwarding).
#
# Deliberately scoped to the test suite. Production keeps the lazy 0.5 s
# poll (jasper/web/*_setup.py, jasper/control/server.py): there the trade
# is idle wakeups on a 1 GB Pi against a shutdown latency nobody can
# observe, and the stdlib default is the right call. asyncio servers use a
# different `serve_forever()` with no poll_interval and are untouched.
SERVER_POLL_INTERVAL_SEC = 0.01
_stdlib_serve_forever = socketserver.BaseServer.serve_forever


def _serve_forever_with_fast_shutdown(
    self: socketserver.BaseServer,
    poll_interval: float = SERVER_POLL_INTERVAL_SEC,
) -> None:
    """socketserver.BaseServer.serve_forever with a test-suite default."""
    return _stdlib_serve_forever(self, poll_interval)


socketserver.BaseServer.serve_forever = _serve_forever_with_fast_shutdown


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
    """True under ``--regenerate-goldens``: write fixtures instead of comparing."""
    return bool(request.config.getoption("--regenerate-goldens"))


@pytest.fixture(autouse=True)
def _reset_doctor_evidence():
    """The doctor's per-run evidence memo must not leak between tests. Only
    touched when a test already imported the doctor, so the fixture costs
    nothing elsewhere."""
    import sys

    module = sys.modules.get("jasper.cli.doctor._evidence")
    if module is not None:
        module.evidence.reset()
    yield
    module = sys.modules.get("jasper.cli.doctor._evidence")
    if module is not None:
        module.evidence.reset()


@pytest.fixture(autouse=True)
def _isolate_environ():
    """Snapshot os.environ before each test, restore after."""
    saved = os.environ.copy()
    try:
        yield
    finally:
        # Drop anything added during the test.
        for k in set(os.environ.keys()) - set(saved.keys()):
            del os.environ[k]
        # Restore anything modified or removed.
        for k, v in saved.items():
            if os.environ.get(k) != v:
                os.environ[k] = v


_host_state_dirs = itertools.count()

# (env var, file name) — reader module + why absent is the hermetic baseline.
_HOST_STATE_FILES = (
    # identity.reader.resolve_hostname's JASPER_HOSTNAME source; absent falls back to the
    # env-or-DEFAULT_HOSTNAME baseline.
    ("JASPER_IDENTITY_FILE", "identity.env"),
    ("JASPER_IDENTITY_CHECKED_FILE", "jasper-identity.checked"),
    # output_hardware.load_state defaults to /run/jasper-output-hardware/...; absent means
    # load_state() returns None, the hermetic baseline.
    ("JASPER_OUTPUT_HARDWARE_STATE_PATH", "output_hardware.json"),
    # per-test absent marker so a host's real tripped boot-loop guard can't leak into drift
    # tests.
    ("JASPER_BOOTLOOP_MARKER_FILE", "state.json"),
    # jasper.control.reboot_record and park_record: a reboot request in a test must not
    # write the host's /var/lib/jasper, and /state must not read the host's parks or firmware.
    ("JASPER_REBOOT_RECORD_DIR", "reboot"),
    ("JASPER_FIRMWARE_RSTS", "rsts"),
    ("JASPER_PARK_DIR", "jasper-park"),
)


@pytest.fixture(autouse=True)
def _isolate_host_state_paths(tmp_path_factory, monkeypatch):
    """One absent per-test path per host-state file the product reads."""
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
    """The session's ``VolumeDoor`` over one (set, get) fader pair: its own owner,
    a real measurement claim and a PHYSICAL read, as production binds it."""
    from jasper.active_speaker.crossover_v2.volume_claim import MeasurementVolumeClaim, OwnerVolumeDoor  # lazy: conftest loads for every test
    from jasper.camilla.volume_owner import VolumeOwner  # lazy: conftest loads for every test

    owner = VolumeOwner(set_fader_db=set_fader_db, get_fader_db=get_fader_db)
    return OwnerVolumeDoor(owner, read_fader=get_fader_db, claim=MeasurementVolumeClaim(owner))


@pytest.fixture
def a_process_with_a_volume_owner(monkeypatch):
    """Stand up the precondition every crossover-v2 session has in production."""
    fader = {"db": -20.0}

    async def _set(db: float) -> bool:
        fader["db"] = float(db)
        return True

    async def _get() -> float:
        return fader["db"]

    seat_process_volume_owner(monkeypatch, _set, _get)


@pytest.fixture
def no_real_pi_paths(tmp_path, monkeypatch):
    """Point ``round_inputs``' two on-Pi SSOT defaults at absent temp files."""
    from jasper.active_speaker.crossover_v2 import round_inputs

    for name in (
        "DRIVERS_DEFAULT_PATH",
        "APPLIED_PROFILE_DEFAULT_PATH",
    ):
        monkeypatch.setattr(round_inputs, name, tmp_path / f"unset-{name}.json")


@contextlib.contextmanager
def bare_root_logger():
    """The root and ``jasper`` loggers as a fresh interpreter has them, both
    restored on exit. Yields the root logger."""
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
    """A deterministic single 'journal' StreamHandler on a clean root, yielded
    so tests can assert its level."""
    from jasper.platform import flight_recorder as fr

    with bare_root_logger() as root:
        console = logging.StreamHandler(io.StringIO())
        root.addHandler(console)
        root.setLevel(logging.INFO)
        monkeypatch.setattr(fr, "_ring", None, raising=False)
        yield console
