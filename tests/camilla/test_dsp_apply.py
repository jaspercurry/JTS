# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import asyncio
import os
import stat
import subprocess
from pathlib import Path

import pytest

import jasper.camilla.apply as dsp_apply_module
from jasper.camilla.apply import (
    _DSP_LOCK_OWNERSHIP,
    DSP_PROOF_ANCHOR_MISSING,
    DSP_PROOF_CANDIDATE_CHANGED,
    DSP_PROOF_CANDIDATE_UNREADABLE,
    CamillaConfigValidationResult,
    DspApplyError,
    DspApplyState,
    DspWriterLockTimeout,
    ValidationStatus,
    apply_dsp_config,
    dsp_write_epoch,
    dsp_write_epoch_from_state,
    dsp_writer_lock,
    last_dsp_apply_state,
    record_dsp_apply_state,
    same_config_file,
    validate_camilla_config,
)
from jasper.platform.json_fields import sha256_file
from tests._log_events import event_field_maps

from tests._async_wait import wait_signalled

ZERO_LIMIT = b"---\ndevices:\n  volume_limit: 0.0\n"
PRISTINE, EMITTED = "---\nrunning: true\n", "---\nemitted: true\n"


# --- the gate before live audio ----------------------------------------------------


@pytest.fixture
def camilladsp(tmp_path, monkeypatch):
    """A binary that writes down its arguments; ``None`` is a box without one."""
    def install(body: str | None) -> Path:
        script, argv = tmp_path / "camilladsp", tmp_path / "argv.txt"
        if body is None:
            monkeypatch.setattr(dsp_apply_module, "_camilladsp_binary", lambda: None)
        else:
            script.write_text(f"#!/bin/sh\nprintf '%s\\n' \"$@\" > '{argv}'\n{body}\n")
            script.chmod(0o755)
            monkeypatch.setenv("JASPER_CAMILLADSP_BIN", str(script))
        return argv
    return install


@pytest.mark.parametrize("body", ["exit 0", None], ids=["binary", "no-binary"])
@pytest.mark.parametrize(("raw", "code"), [
    (b"---\ndevices:\n  volume_limit: 3.0\n", "volume_limit_positive"),
    (b"---\ndevices:\n  volume_limit: 6.0\n", "volume_limit_positive"),
    # Without the key CamillaDSP lets the fader go to +50 dB.
    (b"---\ndevices:\n  samplerate: 48000\n", "volume_limit_missing"),
    (b"---\ndevices:\n  playback:\n    volume_limit: 0.0\n", "volume_limit_missing"),
    # Two answers are no answer.
    (b"---\ndevices:\n  volume_limit: 0.0\ndevices: {volume_limit: 9.0}\n", "volume_limit_missing"),
    (b"---\ndevices:\n  volume_limit: 0.0\n  volume_limit: 9.0\n", "volume_limit_missing"),
    # ADR-0452: a file that cannot be read gets the same verdict as at the path door.
    (b"devices:\n  volume_limit: 0.0\n  device: \xff\xfe\n", "volume_limit_missing"),
    (None, "volume_limit_missing"),
])
def test_no_config_passes_without_its_ceiling_at_or_under_zero(tmp_path, camilladsp, raw, code, body):
    """The own check of CamillaDSP takes every one of these."""
    argv, config = camilladsp(body), tmp_path / "candidate.yml"
    if raw is not None:
        config.write_bytes(raw)
    result = validate_camilla_config(config)
    assert (result.status, result.code, result.ok_to_apply) == (ValidationStatus.INVALID_CONFIG, code, False)
    assert not argv.exists()


@pytest.mark.parametrize(("body", "status", "ok"), [
    ("exit 0", ValidationStatus.VALID, True),
    ("exit 101", ValidationStatus.INVALID_CONFIG, False),
    ("exit 2", ValidationStatus.INVALID_CONFIG, False),
    ("echo 'Usage: camilladsp [OPTIONS]' >&2; exit 2", ValidationStatus.RUNNER_ERROR, False),
    # A development machine has no CamillaDSP.
    (None, ValidationStatus.MISSING, True),
])
def test_camilladsp_has_the_last_word_on_a_config(tmp_path, camilladsp, body, status, ok):
    argv, config = camilladsp(body), tmp_path / "candidate.yml"
    config.write_bytes(ZERO_LIMIT)
    result = validate_camilla_config(config)
    assert (result.status, result.code, result.ok_to_apply) == (status, None, ok)
    if body is not None:
        assert argv.read_text().splitlines() == ["--check", str(config)]


@pytest.mark.parametrize(("error", "status", "tails"), [
    # The output of a killed run is bytes, and the state file is JSON.
    (subprocess.TimeoutExpired(["camilladsp"], 10, b"partial stdout", b"partial stderr"),
     ValidationStatus.TIMEOUT, ("partial stdout", "partial stderr")),
    (PermissionError(), ValidationStatus.RUNNER_ERROR, ("", "")),
])
def test_a_check_that_did_not_finish_approves_nothing(tmp_path, camilladsp, monkeypatch, error, status, tails):
    def run(*_args, **_kwargs):
        raise error

    camilladsp("exit 0")
    config = tmp_path / "candidate.yml"
    config.write_bytes(ZERO_LIMIT)
    monkeypatch.setattr(dsp_apply_module.subprocess, "run", run)
    result = validate_camilla_config(config)
    assert (result.status, result.ok_to_apply) == (status, False)
    assert (result.to_dict()["stdout_tail"], result.to_dict()["stderr_tail"]) == tails


# --- the lock that all writers share -------------------------------------------------


@pytest.fixture
async def release_holder():
    """Another task holds the lock until the test calls this."""
    entered, release = asyncio.Event(), asyncio.Event()

    async def hold() -> None:
        async with dsp_writer_lock(source="holder"):
            entered.set()
            await release.wait()

    holder = asyncio.create_task(hold())
    await wait_signalled(entered, "holder acquired the lock", producer=holder)

    async def let_go() -> None:
        release.set()
        await holder

    yield let_go
    await let_go()


async def test_dsp_writer_lock_file_is_group_writable_under_restrictive_umask():
    old_umask = os.umask(0o077)
    try:
        async with dsp_writer_lock(source="test_lock_mode"):
            pass
    finally:
        os.umask(old_umask)
    assert stat.S_IMODE(dsp_apply_module.CANONICAL_DSP_WRITER_LOCK_PATH.stat().st_mode) == 0o660


async def test_dsp_writer_lock_times_out_without_stealing_ownership(release_holder, caplog):
    caplog.set_level("INFO")
    with pytest.raises(DspWriterLockTimeout) as caught:
        async with dsp_writer_lock(timeout_s=0.05, source="contender"):
            pytest.fail("contended writer lock was admitted")
    assert (caught.value.source, caught.value.timeout_s) == ("contender", pytest.approx(0.05))
    assert caught.value.lock_path == dsp_apply_module.CANONICAL_DSP_WRITER_LOCK_PATH
    assert caught.value.waited_s >= 0.04
    assert [(event["result"], event["source"]) for event in event_field_maps(caplog, "dsp.writer_lock")] == [
        ("waiting", "contender"), ("timeout", "contender")]


async def test_cancelled_dsp_writer_waiter_cannot_acquire_late(release_holder, caplog):
    caplog.set_level("INFO")

    async def wait() -> None:
        async with dsp_writer_lock(timeout_s=1.0, source="waiter"):
            pytest.fail("cancelled waiter acquired the writer lock")

    waiter = asyncio.create_task(wait())
    await asyncio.sleep(0.03)
    waiter.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiter
    assert [event["result"] for event in event_field_maps(caplog, "dsp.writer_lock")] == ["waiting", "cancelled"]
    await release_holder()
    async with dsp_writer_lock(timeout_s=0.1, source="successor"):
        pass


async def test_a_waiter_gets_the_lock_before_its_deadline_and_its_cancel_is_no_wait(release_holder, caplog):
    caplog.set_level("INFO")
    entered = asyncio.Event()

    async def own() -> None:
        async with dsp_writer_lock(timeout_s=0.5, source="owner"):
            entered.set()
            await asyncio.Event().wait()

    owner = asyncio.create_task(own())
    await asyncio.sleep(0.03)
    await release_holder()
    await wait_signalled(entered, "contended owner acquired the lock", producer=owner)
    owner.cancel()
    with pytest.raises(asyncio.CancelledError):
        await owner
    assert [event["result"] for event in event_field_maps(caplog, "dsp.writer_lock")] == ["waiting", "acquired"]


# --- one apply, from the file to the live graph ----------------------------------------


class _Box:
    """A speaker that runs ``running``, and an apply of ``candidate`` that
    raises ``error`` at its ``fault`` step."""

    def __init__(self, tmp_path: Path, fault: str = "", error: BaseException | None = None) -> None:
        self.candidate, self.running = tmp_path / "candidate.yml", tmp_path / "running.yml"
        self.state_path = tmp_path / "dsp_apply_state.json"
        self.fault, self.error = fault, error or RuntimeError(fault)
        self.loaded: list[Path] = []
        self.persisted = False
        for config in (self.candidate, self.running):
            config.write_text(PRISTINE)

    def _step(self, name: str) -> None:
        if self.fault == name:
            raise self.error

    def prepare(self) -> None:
        self.candidate.write_text(EMITTED)
        self._step("prepare")

    def validate(self, path) -> CamillaConfigValidationResult:
        return CamillaConfigValidationResult(
            ValidationStatus.INVALID_CONFIG if self.fault == "validate" else ValidationStatus.VALID, str(path))

    async def load(self, path: str) -> bool:
        self.loaded.append(Path(path))
        if Path(path).read_text() == EMITTED:
            self._step("load")
        return not (self.fault == "refuse" and Path(path).read_text() == EMITTED)

    async def current(self) -> str:
        if self.loaded and self.loaded[-1] == self.candidate:
            self._step("confirm")
        return str(self.loaded[-1] if self.loaded else self.running)

    async def persist(self) -> None:
        self._step("persist")
        self.persisted = True

    async def apply(self, **options) -> DspApplyState:
        return await apply_dsp_config(**{
            "source": "sound", "candidate_path": self.candidate, "load_config": self.load, "prepare": self.prepare,
            "persist": self.persist, "get_current_config_path": self.current, "validate": self.validate,
            "state_path": self.state_path, **options})


@pytest.mark.parametrize(("fault", "in_place", "result", "loads", "left", "rollback"), [
    ("", False, "success", ["candidate"], EMITTED, (False, None)),
    ("", True, "success", ["candidate"], EMITTED, (False, None)),
    # Nothing was loaded, so no rollback is claimed: the doctor turns a failed one red.
    ("prepare", True, "prepare_failed", [], PRISTINE, (False, None)),
    ("validate", True, "invalid_config", [], PRISTINE, (False, None)),
    ("validate", False, "invalid_config", [], EMITTED, (False, None)),
    # A rejected candidate stays on the disk as the evidence.
    ("load", False, "load_failed_rolled_back", ["candidate", "running"], EMITTED, (True, True)),
    ("refuse", False, "load_failed_rolled_back", ["candidate", "running"], EMITTED, (True, True)),
    ("confirm", False, "confirm_failed_rolled_back", ["candidate", "running"], EMITTED, (True, True)),
    ("persist", False, "persist_failed_rolled_back", ["candidate", "running"], EMITTED, (True, True)),
    # The candidate is the file that runs (#2572): only its old bytes are a rollback.
    ("load", True, "load_failed_rolled_back", ["candidate", "candidate"], PRISTINE, (True, True)),
])
async def test_each_end_of_an_apply_says_what_the_box_runs(tmp_path, fault, in_place, result, loads, left, rollback):
    box = _Box(tmp_path, fault)
    prior = box.candidate if in_place else box.running
    if fault:
        with pytest.raises(DspApplyError) as failed:
            await box.apply(prior_config_path=prior)
        state = failed.value.state
    else:
        state = await box.apply(prior_config_path=prior)
    assert state.result == result
    assert [path.stem for path in box.loaded] == loads
    assert box.persisted is (not fault)
    assert box.candidate.read_text() == left
    assert (state.rollback_attempted, state.rollback_succeeded, state.rollback_error) == (*rollback, None)
    assert last_dsp_apply_state(state_path=box.state_path) == state.to_dict()
    if left == EMITTED:
        assert state.config_sha256 == sha256_file(box.candidate)


@pytest.mark.parametrize(("fault", "in_place", "left", "rollback"), [
    # The file goes back, and the box is not loaded again.
    ("load", True, PRISTINE, (True, None)),
    ("load", False, EMITTED, (False, None)),
    # The graph is confirmed and live by now.
    ("persist", True, EMITTED, (False, None)),
])
async def test_a_cancelled_apply_loads_nothing_more(tmp_path, fault, in_place, left, rollback):
    box = _Box(tmp_path, fault, asyncio.CancelledError())
    with pytest.raises(asyncio.CancelledError):
        await box.apply(prior_config_path=box.candidate if in_place else None)
    assert box.loaded == [box.candidate]
    assert box.candidate.read_text() == left
    state = last_dsp_apply_state(state_path=box.state_path)
    assert (state["rollback_attempted"], state["rollback_succeeded"]) == rollback


@pytest.mark.parametrize(("digest", "result"), [
    (sha256_file, "success"),
    # A caller without a digest, and a fault of the disk, are no race (#2519).
    (lambda _path: "", DSP_PROOF_ANCHOR_MISSING),
    (lambda path: path.unlink() or "a" * 64, DSP_PROOF_CANDIDATE_UNREADABLE),
    (lambda _path: "b" * 64, DSP_PROOF_CANDIDATE_CHANGED),
])
async def test_only_the_bytes_that_were_proven_are_loaded(tmp_path, digest, result):
    box = _Box(tmp_path)
    expected = digest(box.candidate)
    if result == "success":
        # Every hook is optional.
        assert (await box.apply(prepare=None, persist=None, get_current_config_path=None,
                                expected_candidate_sha256=expected)).result == result
        assert box.loaded == [box.candidate]
        return
    with pytest.raises(DspApplyError) as refused:
        await box.apply(prepare=None, expected_candidate_sha256=expected)
    assert refused.value.state.result == result
    assert box.loaded == []


async def test_a_candidate_that_changed_is_put_back_in_place(tmp_path):
    box = _Box(tmp_path)
    with pytest.raises(DspApplyError) as refused:
        await box.apply(prior_config_path=box.candidate, expected_candidate_sha256="0" * 64)
    assert (refused.value.state.result, refused.value.state.rollback_attempted) == (DSP_PROOF_CANDIDATE_CHANGED, False)
    assert (box.candidate.read_text(), box.loaded) == (PRISTINE, [])


@pytest.mark.parametrize("already_owned", [False, True])
async def test_an_apply_loads_under_the_lock_and_does_not_wait_for_its_own_caller(tmp_path, already_owned):
    box, owners = _Box(tmp_path), []

    async def load(path: str) -> bool:
        owners.append(_DSP_LOCK_OWNERSHIP.get())
        return await box.load(path)

    async def apply() -> DspApplyState:
        return await box.apply(load_config=load, lock_timeout_s=0.2)

    if already_owned:
        async with dsp_writer_lock(source="outer"):
            state = await apply()
    else:
        state = await apply()
    assert state.result == "success"
    [owner] = owners
    assert (owner.task, owner.path) == (asyncio.current_task(), dsp_apply_module.CANONICAL_DSP_WRITER_LOCK_PATH)


async def test_confirm_accepts_another_spelling_of_the_loaded_file(tmp_path):
    box, link = _Box(tmp_path), tmp_path / "link.yml"
    link.symlink_to(box.candidate)

    async def current() -> str:
        return str(box.candidate)

    state = await box.apply(candidate_path=link, prior_config_path=box.running, get_current_config_path=current)
    assert (state.result, state.rollback_attempted, box.loaded) == ("success", False, [link])


def test_same_config_file_resolves_and_never_raises(tmp_path):
    real, link = tmp_path / "config.yml", tmp_path / "link.yml"
    real.write_text("devices: {}\n", encoding="utf-8")
    link.symlink_to(real)
    assert same_config_file(link, real) is True
    assert same_config_file(tmp_path / "sub" / ".." / "config.yml", real) is True
    assert same_config_file(real, tmp_path / "other.yml") is False
    # A path that cannot be resolved (#2537).
    assert same_config_file("/tmp/a\x00b.yml", "/tmp/a\x00b.yml") is True
    assert same_config_file("/tmp/a\x00b.yml", "/tmp/other.yml") is False


def test_dsp_write_epoch_tracks_latest_apply_state(tmp_path):
    state_path = tmp_path / "dsp_apply_state.json"
    assert dsp_write_epoch_from_state(None) == dsp_write_epoch(state_path=state_path) == "none"
    record_dsp_apply_state(DspApplyState(
        schema_version=1, op_id="op-123", source="test", phase="done", result="success",
        started_at="2026-05-28T00:00:00Z", finished_at="2026-05-28T00:00:01Z", prior_config_path=None,
        candidate_config_path="/tmp/test.yml"), state_path=state_path)
    assert dsp_write_epoch(state_path=state_path) == "op-123"
