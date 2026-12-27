# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import asyncio
import contextlib
import errno
import gc
import os
from pathlib import Path
import stat
import threading
import time

import pytest

from jasper.platform import atomic_io as atomic_io_module, env_file
from jasper.platform.atomic_io import (
    advisory_file_lock,
    advisory_file_lock_async,
    atomic_write_bytes,
    atomic_write_json,
    atomic_write_text,
    format_env_text,
    fsync_directory,
    locked_transform_env_file,
    locked_update_env_file,
    locked_upsert_env_file,
    write_env_file,
)

from jasper.platform.env_file import parse_env_mapping, read_env_file

from tests._async_wait import wait_signalled
from tests._log_events import event_records


def test_write_read_round_trip(tmp_path):
    path = tmp_path / "state.txt"
    atomic_write_text(path, "hello world")
    assert path.read_text(encoding="utf-8") == "hello world"


def test_atomic_write_bytes_publishes_exact_bytes_and_leaves_no_temp_file(
    tmp_path,
):
    path = tmp_path / "clip.bin"
    payload = bytes(range(256)) * 4

    atomic_write_bytes(path, payload)

    assert path.read_bytes() == payload
    assert not any(tmp_path.glob("*.tmp"))


@pytest.mark.parametrize("umask, mode, expected", [
    (0o022, 0o600, 0o600), (0o022, None, 0o644),
    (0o007, None, 0o660), (0o077, None, 0o600),
])
def test_mode_is_applied(tmp_path, umask, mode, expected):
    path = tmp_path / "secret.env"
    previous = os.umask(umask)
    try:
        atomic_write_text(path, "JASPER_X=1\n", mode=mode)
    finally:
        os.umask(previous)
    assert (os.stat(path).st_mode & 0o777) == expected


@pytest.mark.parametrize("value, default, encoded", [(1, None, "1"), (Path("a/b"), str, '"a/b"')])
def test_atomic_write_json_uses_canonical_encoding_and_policy(tmp_path, value, default, encoded):
    path = tmp_path / "state.json"

    atomic_write_json(
        path,
        {"z": value, "a": {"ready": True}},
        default=default,
        mode=0o640,
    )

    assert path.read_text(encoding="utf-8") == (
        '{\n  "a": {\n    "ready": true\n  },\n  "z": ' + encoded + '\n}\n'
    )
    assert stat.S_IMODE(path.stat().st_mode) == 0o640


def test_durable_write_fsyncs_file_and_parent(tmp_path, monkeypatch):
    path = tmp_path / "boot-config.txt"
    calls: list[str] = []
    real_chmod = os.chmod
    real_replace = os.replace

    def recording_chmod(target, mode):
        calls.append("chmod")
        real_chmod(target, mode)

    def recording_replace(source, target):
        calls.append("replace")
        real_replace(source, target)

    monkeypatch.setattr(os, "chmod", recording_chmod)
    monkeypatch.setattr(os, "replace", recording_replace)
    monkeypatch.setattr(os, "fsync", lambda _fd: calls.append("fsync"))

    atomic_write_text(path, "safe\n", durable=True)

    assert path.read_text(encoding="utf-8") == "safe\n"
    assert calls == ["chmod", "fsync", "replace", "fsync"]


def test_post_publish_directory_fsync_failure_is_soft(
    tmp_path,
    monkeypatch,
    caplog,
):
    """The first fsync is for the content; the second, for the directory, comes after
    the file is already published."""
    path = tmp_path / "boot-config.txt"
    fsync_calls = 0

    def fail_directory_fsync(_fd):
        nonlocal fsync_calls
        fsync_calls += 1
        if fsync_calls == 2:
            raise OSError(errno.EIO, "simulated directory fsync failure")

    monkeypatch.setattr(os, "fsync", fail_directory_fsync)

    with caplog.at_level("WARNING"):
        atomic_write_text(path, "published\n", durable=True)

    assert path.read_text(encoding="utf-8") == "published\n"
    assert list(tmp_path.iterdir()) == [path]
    assert event_records(caplog, "atomic_io.post_publish_dir_fsync_failed")
    assert not event_records(caplog, "atomic_io.temp_cleanup_failed")


@pytest.mark.parametrize(
    ("code", "tolerated"),
    [
        (None, True),
        (errno.EINVAL, True),
        (errno.ENOTSUP, True),
        (errno.EOPNOTSUPP, True),
        (errno.EIO, False),
    ],
)
def test_fsync_directory_tolerance_contract(
    tmp_path, monkeypatch, caplog, code, tolerated
):
    closed: list[int] = []
    fsynced: list[int] = []
    real_close = os.close

    def recording_close(descriptor):
        closed.append(descriptor)
        real_close(descriptor)

    def recording_fsync(descriptor):
        fsynced.append(descriptor)
        if code is not None:
            raise OSError(code, "directory fsync refused")

    monkeypatch.setattr(atomic_io_module, "_unsupported_fsync_logged", False)
    monkeypatch.setattr(os, "close", recording_close)
    monkeypatch.setattr(os, "fsync", recording_fsync)

    if tolerated:
        fsync_directory(tmp_path)
    else:
        with pytest.raises(OSError) as raised:
            fsync_directory(tmp_path)
        assert raised.value.errno == code

    assert closed == fsynced != []
    assert bool(event_records(caplog, "atomic_io.dir_fsync_unsupported")) is (
        tolerated and code is not None
    )


@pytest.fixture
def foreign_parent_gid(tmp_path, monkeypatch):
    gid = os.stat(tmp_path).st_gid + 1
    real_stat = os.stat

    def parent_in_a_foreign_group(target, *args, **kwargs):
        st = real_stat(target, *args, **kwargs)
        if not isinstance(target, int) and os.fspath(target) == str(tmp_path):
            return os.stat_result(tuple(st)[:5] + (gid,) + tuple(st)[6:])
        return st

    monkeypatch.setattr(atomic_io_module.os, "stat", parent_in_a_foreign_group)
    return gid


def _write(writer, path):
    return {
        "text": lambda: atomic_write_text(path, "JASPER_X=1\n", mode=0o640),
        "json": lambda: atomic_write_json(path, {"JASPER_X": "1"}, mode=0o640),
        "update": lambda: locked_update_env_file(
            path, {"JASPER_X": "1"}, mode=0o640, owner="a test"
        ),
        "transform": lambda: locked_transform_env_file(
            path, lambda cur: {**cur, "JASPER_X": "1"}, mode=0o640, owner="a test"
        ),
    }[writer]()


@pytest.mark.parametrize("writer", ["update", "transform"])
@pytest.mark.parametrize("can_chown", [True, False])
def test_env_writers_preserve_target_owner_when_permitted(
    tmp_path, monkeypatch, writer, can_chown
):
    path = tmp_path / "wizard.env"
    path.write_text("KEEP=yes\n")
    path.chmod(0o600)
    target = path.stat()
    owner = (target.st_uid + 1, target.st_gid + 1)
    real_stat = os.stat
    chowns = []

    def foreign_owner(p, *args, **kwargs):
        st = real_stat(p, *args, **kwargs)
        if st.st_ino == target.st_ino:
            return os.stat_result(tuple(st)[:4] + owner + tuple(st)[6:])
        return st

    def chown(p, uid, gid):
        chowns.append((real_stat(p).st_ino, uid, gid))
        if not can_chown:
            raise PermissionError(errno.EPERM, "chown denied")

    monkeypatch.setattr(os, "stat", foreign_owner)
    monkeypatch.setattr(os, "chown", chown)
    _write(writer, path)

    assert chowns == [(path.stat().st_ino, *owner)]
    assert read_env_file(path) == {"KEEP": "yes", "JASPER_X": "1"}
    assert stat.S_IMODE(path.stat().st_mode) == 0o640


@pytest.mark.parametrize("writer", ["text", "json", "update", "transform"])
def test_writers_publish_parent_group_by_default(
    tmp_path, monkeypatch, foreign_parent_gid, writer
):
    """A root-run writer must not publish root:root into a state directory that a
    non-root daemon reads."""
    path = tmp_path / "wizard.env"
    fchowns: list[tuple[int, int, int]] = []
    monkeypatch.setattr(
        atomic_io_module.os,
        "fchown",
        lambda fd, uid, gid: fchowns.append((os.fstat(fd).st_ino, uid, gid)),
    )

    _write(writer, path)

    assert fchowns, "the writers must publish the parent group by default"
    inode, uid, gid = fchowns[-1]
    assert (uid, gid) == (-1, foreign_parent_gid)
    # The rename keeps the inode.
    assert inode == os.stat(path).st_ino


def test_advisory_lock_publishes_parent_group_by_default(
    tmp_path, monkeypatch, foreign_parent_gid
):
    """A lock that root holds must not shut out the other writers of the group."""
    fchowns: list[tuple[int, int]] = []
    monkeypatch.setattr(
        atomic_io_module.os, "fchown", lambda fd, uid, gid: fchowns.append((uid, gid))
    )

    with advisory_file_lock(tmp_path / "wizard.env.lock"):
        pass

    assert fchowns == [(-1, foreign_parent_gid)]


@pytest.mark.parametrize("writer", ["text", "json", "update", "transform"])
def test_writers_keep_their_own_group_when_the_chgrp_is_denied(
    tmp_path, monkeypatch, caplog, foreign_parent_gid, writer
):
    """A non-root CLI may not chgrp, but must still publish, never to a wider group."""
    probe = tmp_path / "probe"
    probe.touch()
    own_gid = probe.stat().st_gid

    def deny(*_args, **_kwargs):
        raise PermissionError("simulated chgrp denial")

    monkeypatch.setattr(atomic_io_module.os, "fchown", deny)
    path = tmp_path / "wizard.env"

    _write(writer, path)

    published = path.stat()
    assert "JASPER_X" in path.read_text(encoding="utf-8")
    assert stat.S_IMODE(published.st_mode) == 0o640
    assert published.st_gid == own_gid != foreign_parent_gid
    assert event_records(caplog, "atomic_io.group_publish_failed")


def test_shared_lock_does_not_chmod_an_already_correct_root_owned_mode(
    tmp_path, monkeypatch
):
    """Only the owner may chmod, so a group writer must not have to."""
    lock_path = tmp_path / "shared.lock"
    lock_path.touch(mode=0o660)
    os.chmod(lock_path, 0o660)

    def unexpected_chmod(*_args, **_kwargs):
        raise AssertionError("an already-correct shared lock must not be chmodded")

    monkeypatch.setattr(os, "fchmod", unexpected_chmod)
    with advisory_file_lock(lock_path, group_from_parent=True):
        pass


def test_lock_is_acquired_when_the_mode_repair_is_denied(tmp_path, monkeypatch, caplog):
    """The open already succeeded, so the lock works. Only the installer can repair
    the mode."""
    lock_path = tmp_path / "foreign.lock"
    lock_path.touch(mode=0o644)

    def deny(*_args, **_kwargs):
        raise PermissionError("simulated chmod denial")

    monkeypatch.setattr(atomic_io_module.os, "fchmod", deny)

    with advisory_file_lock(lock_path) as handle:
        assert not handle.closed

    assert event_records(caplog, "atomic_io.lock_mode_failed")
    assert stat.S_IMODE(lock_path.stat().st_mode) == 0o644


# These tests prove a release by a second acquire. Its limit only stops a hang; it
# is not a timing check (tests/_async_wait.py).
_SUCCESSOR_BUDGET_S = 1.0


async def _successor_acquires(path):
    async with advisory_file_lock_async(path, timeout_sec=_SUCCESSOR_BUDGET_S):
        pass


async def test_async_lock_admits_the_next_waiter_when_the_holder_releases(
    tmp_path,
):
    path = tmp_path / "op.lock"
    entered = asyncio.Event()
    release = asyncio.Event()
    admitted = asyncio.Event()

    async def hold():
        async with advisory_file_lock_async(path, timeout_sec=1.0):
            entered.set()
            await release.wait()

    async def contend():
        async with advisory_file_lock_async(path, timeout_sec=5.0):
            admitted.set()

    holder = asyncio.create_task(hold())
    await wait_signalled(entered, "holder took the async lock", producer=holder)
    contender = asyncio.create_task(contend())
    await asyncio.sleep(0.03)
    assert not admitted.is_set()

    release.set()
    await holder
    await contender
    assert admitted.is_set()


async def test_async_lock_releases_a_lock_settled_after_the_deadline(
    tmp_path, monkeypatch,
):
    """A busy executor can give the lock back after the deadline."""
    path = tmp_path / "op.lock"
    real_lock = atomic_io_module.advisory_file_lock

    @contextlib.contextmanager
    def stalled(lock_path, **kwargs):
        time.sleep(0.05)
        with real_lock(lock_path, **kwargs) as handle:
            yield handle

    monkeypatch.setattr(atomic_io_module, "advisory_file_lock", stalled)
    with pytest.raises(TimeoutError):
        async with advisory_file_lock_async(path, timeout_sec=0.01):
            pytest.fail("a lock won after the deadline was entered")
    monkeypatch.undo()

    await _successor_acquires(path)


async def test_async_lock_releases_a_lock_won_after_the_waiter_was_cancelled(
    tmp_path, monkeypatch,
):
    """``asyncio.to_thread`` cannot be cancelled, so its worker still wins."""
    path = tmp_path / "op.lock"
    entered = asyncio.Event()
    release = asyncio.Event()
    waiter_released = threading.Event()
    real_lock = atomic_io_module.advisory_file_lock

    class Watched:
        """Not a generator: its finaliser would report a release that the helper never
        made."""

        def __init__(self, lock_path, **kwargs):
            self._inner = real_lock(lock_path, **kwargs)

        def __enter__(self):
            return self._inner.__enter__()

        def __exit__(self, *exc_info):
            try:
                return self._inner.__exit__(*exc_info)
            finally:
                waiter_released.set()

    async def hold():
        async with advisory_file_lock_async(path, timeout_sec=1.0):
            entered.set()
            await release.wait()

    async def wait_then_enter():
        async with advisory_file_lock_async(path, timeout_sec=1.0):
            pytest.fail("a cancelled waiter entered the lock")

    holder = asyncio.create_task(hold())
    await wait_signalled(entered, "holder took the async lock", producer=holder)
    # Set only now, so the event reports the release of the WAITER, not of the holder.
    monkeypatch.setattr(
        atomic_io_module,
        "advisory_file_lock",
        lambda lock_path, **kwargs: Watched(lock_path, **kwargs),
    )
    waiter = asyncio.create_task(wait_then_enter())
    await asyncio.sleep(0.03)
    waiter.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiter
    release.set()
    await holder
    assert await asyncio.to_thread(waiter_released.wait, 1.0)
    monkeypatch.undo()

    await _successor_acquires(path)


async def test_async_lock_retrieves_an_acquire_that_fails_after_a_cancel(
    tmp_path, monkeypatch,
):
    reported: list[dict] = []
    asyncio.get_running_loop().set_exception_handler(
        lambda _loop, context: reported.append(context)
    )

    def failing(lock_path, **kwargs):
        time.sleep(0.05)
        raise RuntimeError("acquire failed")

    monkeypatch.setattr(atomic_io_module, "advisory_file_lock", failing)

    async def wait_then_enter():
        async with advisory_file_lock_async(
            tmp_path / "op.lock", timeout_sec=1.0,
            on_contended=lambda: None, contended_after_sec=1.0,
        ):
            pytest.fail("a failed acquire was entered")

    waiter = asyncio.create_task(wait_then_enter())
    await asyncio.sleep(0.01)
    waiter.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiter
    del waiter
    await asyncio.sleep(0.1)
    gc.collect()
    assert reported == []


@pytest.mark.parametrize("writer", ["update", "transform"])
def test_env_lock_is_group_writable_whatever_the_creators_umask(tmp_path, writer):
    """Two service users write some env files, and their units differ in ``UMask=``:
    a lock that the second user cannot open would shut it out."""
    path = tmp_path / "wake_model.env"
    previous_umask = os.umask(0o022)
    try:
        _write(writer, path)
    finally:
        os.umask(previous_umask)

    lock = tmp_path / ".wake_model.env.lock"
    assert stat.S_IMODE(lock.stat().st_mode) == 0o660


@pytest.mark.skipif(not hasattr(os, "O_NOFOLLOW"), reason="requires O_NOFOLLOW")
def test_shared_lock_refuses_symlink_without_mutating_target(tmp_path):
    target = tmp_path / "target"
    target.write_text("sentinel", encoding="utf-8")
    os.chmod(target, 0o600)
    lock_path = tmp_path / "shared.lock"
    lock_path.symlink_to(target)

    with pytest.raises(OSError):
        with advisory_file_lock(lock_path, group_from_parent=True):
            pass

    assert target.read_text(encoding="utf-8") == "sentinel"
    assert (os.stat(target).st_mode & 0o777) == 0o600


@pytest.mark.skipif(not hasattr(os, "O_NOFOLLOW"), reason="requires O_NOFOLLOW")
@pytest.mark.parametrize("operation", ["update", "transform"])
def test_locked_env_writer_refuses_symlinked_data_without_disclosing_target(
    tmp_path, operation,
):

    target = tmp_path / "root-secret.env"
    target.write_text("API_SECRET=sentinel\n", encoding="utf-8")
    os.chmod(target, 0o600)
    path = tmp_path / "source_intent.env"
    path.symlink_to(target)

    with pytest.raises(OSError):
        if operation == "update":
            locked_update_env_file(path, {"SAFE": "enabled"}, owner="a test")
        else:
            locked_transform_env_file(
                path,
                lambda state: {**state, "SAFE": "enabled"},
                owner="a test",
            )

    assert path.is_symlink()
    assert target.read_text(encoding="utf-8") == "API_SECRET=sentinel\n"
    assert (os.stat(target).st_mode & 0o777) == 0o600


def test_locked_env_writer_rejects_fifo_without_blocking(tmp_path):
    path = tmp_path / "source_intent.env"
    os.mkfifo(path)

    with pytest.raises(OSError) as raised:
        locked_update_env_file(path, {"SAFE": "disabled"}, owner="a test")
    assert raised.value.errno == errno.EINVAL


def test_locked_env_writer_byte_cap_rejects_without_replacing_file(tmp_path):
    path = tmp_path / "source_intent.env"
    original = b"A=" + b"x" * 64
    path.write_bytes(original)

    with pytest.raises(OSError) as raised:
        locked_update_env_file(path, {"SAFE": "disabled"}, max_bytes=32, owner="a test")
    assert raised.value.errno == errno.EFBIG

    assert path.read_bytes() == original


def test_locked_update_env_file_owner_header_is_written_once(tmp_path):
    path = tmp_path / "source_intent.env"
    locked_update_env_file(path, {"A_KEY": "abc"}, owner="the /example wizard")
    text = path.read_text(encoding="utf-8")
    assert text.splitlines()[0] == "# Written by the /example wizard."
    assert text.count("# Written by") == 1

    locked_update_env_file(path, {"B_KEY": "def"}, owner="the /example wizard")
    text = path.read_text(encoding="utf-8")
    assert text.splitlines()[0] == "# Written by the /example wizard."
    assert text.count("# Written by") == 1


def test_default_mode_is_0644(tmp_path):
    path = tmp_path / "plain.env"
    atomic_write_text(path, "x")
    assert (os.stat(path).st_mode & 0o777) == 0o644


def test_parent_dir_created_when_missing(tmp_path):
    path = tmp_path / "nested" / "deeper" / "state.json"
    assert not path.parent.exists()
    atomic_write_text(path, "{}")
    assert path.read_text(encoding="utf-8") == "{}"


def test_overwrites_existing_file_atomically(tmp_path):
    path = tmp_path / "state.txt"
    atomic_write_text(path, "old contents")
    atomic_write_text(path, "new contents")
    assert path.read_text(encoding="utf-8") == "new contents"
    assert [p.name for p in tmp_path.iterdir()] == ["state.txt"]


def test_utf8_round_trip(tmp_path):
    path = tmp_path / "unicode.txt"
    value = "café — naïve — 日本語 — 🔊"
    atomic_write_text(path, value)
    assert path.read_text(encoding="utf-8") == value


def test_failure_cleans_up_temp_and_propagates(tmp_path, monkeypatch):
    path = tmp_path / "state.txt"

    def boom(*_args, **_kwargs):
        raise OSError("simulated rename failure")

    monkeypatch.setattr(os, "replace", boom)

    with pytest.raises(OSError):
        atomic_write_text(path, "doomed")

    assert list(tmp_path.iterdir()) == []


def test_cleanup_failure_is_observable_without_masking_publish_error(
    tmp_path,
    monkeypatch,
    caplog,
):
    path = tmp_path / "state.txt"

    def fail_replace(*_args, **_kwargs):
        raise OSError("simulated rename failure")

    def fail_cleanup(*_args, **_kwargs):
        raise OSError("simulated cleanup failure")

    monkeypatch.setattr(os, "replace", fail_replace)
    monkeypatch.setattr(os, "unlink", fail_cleanup)

    with pytest.raises(OSError):
        atomic_write_text(path, "doomed")

    assert event_records(caplog, "atomic_io.temp_cleanup_failed")
    assert list(tmp_path.glob(".state.txt.*.tmp"))


def test_chmod_failure_also_cleans_up_temp(tmp_path, monkeypatch):
    # A chmod fails before the rename, unlike os.replace above.
    path = tmp_path / "state.txt"

    def boom(*_args, **_kwargs):
        raise OSError("simulated chmod failure")

    monkeypatch.setattr(os, "chmod", boom)

    with pytest.raises(OSError):
        atomic_write_text(path, "doomed")
    assert list(tmp_path.iterdir()) == []


def test_accepts_str_path(tmp_path):
    p = str(tmp_path / "as_str.txt")
    atomic_write_text(p, "y")
    with open(p, encoding="utf-8") as f:
        assert f.read() == "y"


def test_never_publishes_a_mixed_file_under_concurrent_writers(tmp_path):
    # The threaded wizard server runs several /save handlers on one file.
    path = str(tmp_path / "race.env")
    values = [f"value_{i}_" + "x" * 200 for i in range(8)]
    errors: list[Exception] = []

    def writer(v):
        try:
            for _ in range(50):
                atomic_write_text(path, f"V={v}\n")
        except Exception as e:  # noqa: BLE001
            errors.append(e)

    threads = [threading.Thread(target=writer, args=(v,)) for v in values]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert not errors, errors
    assert (tmp_path / "race.env").read_text() in {f"V={v}\n" for v in values}
    assert [f for f in os.listdir(tmp_path) if f.endswith(".tmp")] == []


def test_bare_filename_uses_cwd(tmp_path, monkeypatch):
    # Without a directory part, os.path.dirname() gives "".
    monkeypatch.chdir(tmp_path)
    atomic_write_text("bare.txt", "x")
    assert (tmp_path / "bare.txt").read_text(encoding="utf-8") == "x"
    assert [p.name for p in tmp_path.iterdir()] == ["bare.txt"]


def test_preserve_target_stat_keeps_the_existing_mode(tmp_path):
    """A repair of another owner's file must not change its permissions."""
    p = tmp_path / "owned.json"
    p.write_text("old", encoding="utf-8")
    p.chmod(0o600)

    atomic_write_text(p, "new", mode=0o644, preserve_target_stat=True)

    assert p.read_text(encoding="utf-8") == "new"
    assert stat.S_IMODE(p.stat().st_mode) == 0o600
    assert list(tmp_path.glob("*.tmp")) == []


def test_preserve_target_stat_falls_back_to_mode_when_absent(tmp_path):
    p = tmp_path / "fresh.json"

    atomic_write_text(p, "x", mode=0o640, preserve_target_stat=True)

    assert p.read_text(encoding="utf-8") == "x"
    assert stat.S_IMODE(p.stat().st_mode) == 0o640


def test_preserve_target_stat_copies_owner_when_it_can(tmp_path, monkeypatch):
    """A root-run migration of a daemon's file needs this. A real chown needs root, so
    the test looks at the call."""
    p = tmp_path / "owned.json"
    p.write_text("old", encoding="utf-8")
    target = p.stat()

    chowns: list[tuple[int, int]] = []
    real_chown = os.chown

    def spy(path, uid, gid):
        chowns.append((uid, gid))
        return real_chown(path, uid, gid)

    monkeypatch.setattr(atomic_io_module.os, "chown", spy)
    atomic_write_text(p, "new", preserve_target_stat=True)

    assert chowns == [(target.st_uid, target.st_gid)]
    assert p.read_text(encoding="utf-8") == "new"


def test_preserve_target_stat_survives_a_chown_permission_error(tmp_path, monkeypatch):
    """A non-root caller is normally the owner already, so the write must succeed."""
    p = tmp_path / "owned.json"
    p.write_text("old", encoding="utf-8")
    p.chmod(0o600)

    def deny(path, uid, gid):
        raise PermissionError("not root")

    monkeypatch.setattr(atomic_io_module.os, "chown", deny)
    atomic_write_text(p, "new", preserve_target_stat=True)

    assert p.read_text(encoding="utf-8") == "new"
    assert stat.S_IMODE(p.stat().st_mode) == 0o600


def test_locked_transform_replaces_and_can_drop_keys(tmp_path):
    path = tmp_path / "weather.env"
    path.write_text("A=1\nB=2\nC=3\n", encoding="utf-8")

    def transform(cur):
        return {"A": cur["A"], "C": "changed", "D": "new"}

    result = locked_transform_env_file(path, transform, owner="a test")
    assert result == {"A": "1", "C": "changed", "D": "new"}
    text = path.read_text(encoding="utf-8")
    assert "B=" not in text
    assert "A=1" in text and "C=changed" in text and "D=new" in text


def test_locked_transform_none_deletes_file(tmp_path):
    path = tmp_path / "weather.env"
    path.write_text("A=1\n", encoding="utf-8")
    assert locked_transform_env_file(path, lambda cur: None, owner="a test") is None
    assert not path.exists()


def test_locked_transform_absent_file_is_empty_dict(tmp_path):
    path = tmp_path / "weather.env"
    seen = {}

    def transform(cur):
        seen["cur"] = dict(cur)
        return {"X": "1"}

    locked_transform_env_file(path, transform, owner="a test")
    assert seen["cur"] == {}
    assert read_env_file(path) == {"X": "1"}


def test_locked_transform_serializes_concurrent_read_modify_writes(tmp_path):
    path = tmp_path / "weather.env"
    path.write_text("", encoding="utf-8")
    n = 12

    def add_key(i):
        def transform(cur):
            result = dict(cur)
            # Without the lock another writer would read here, and one key would be lost.
            time.sleep(0.005)
            result[f"K{i}"] = str(i)
            return result
        locked_transform_env_file(path, transform, owner="a test")

    threads = [threading.Thread(target=add_key, args=(i,)) for i in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(5.0)

    final = parse_env_mapping(path.read_text(encoding="utf-8"))
    assert final == {f"K{i}": str(i) for i in range(n)}


def test_locked_upsert_preserves_the_targets_owner_and_surrounding_text(
    tmp_path, monkeypatch
):
    """The installer gives the file root:jasper 0640 in a root:root directory. The
    parent's group would shut out the non-root daemons that read it."""

    path = tmp_path / "outputd.env"
    path.write_text("# owned by the reconciler\nKEEP=yes\nDROP=1\n", encoding="utf-8")
    path.chmod(0o600)
    target = path.stat()

    chowns: list[tuple[int, int]] = []
    real_chown = os.chown

    def spy(p, uid, gid):
        chowns.append((uid, gid))
        return real_chown(p, uid, gid)

    monkeypatch.setattr(atomic_io_module.os, "chown", spy)
    text, changed = locked_upsert_env_file(
        path, lambda _cur: [("NEW", "1"), ("DROP", None)], mode=0o640
    )

    assert changed is True
    assert chowns == [(target.st_uid, target.st_gid)]
    assert stat.S_IMODE(path.stat().st_mode) == 0o640
    assert text == path.read_text(encoding="utf-8")
    assert path.read_text(encoding="utf-8") == (
        "# owned by the reconciler\nKEEP=yes\nNEW=1\n"
    )


@pytest.mark.parametrize("write", [
    pytest.param(lambda p: locked_update_env_file(p, {"NEW": "1"}, owner="a test"), id="update"),
    pytest.param(
        lambda p: locked_transform_env_file(p, lambda cur: {**cur, "NEW": "1"}, owner="a test"),
        id="transform",
    ),
    pytest.param(lambda p: locked_upsert_env_file(p, lambda _cur: [("NEW", "1")]), id="upsert"),
    pytest.param(lambda p: locked_upsert_env_file(p, lambda _cur: [("KEEP", "yes")]), id="no-edit"),
])
def test_every_env_writer_repairs_a_byte_that_is_not_utf8(tmp_path, write):
    """systemd ignores the whole file for one such byte."""
    path = tmp_path / "outputd.env"
    path.write_bytes(b"KEEP=yes\nBAD=a\xffb\n")

    write(path)

    env = parse_env_mapping(path.read_text(encoding="utf-8"))
    assert (env["KEEP"], env["BAD"]) == ("yes", "a\ufffdb")


def test_locked_upsert_publishes_an_emptied_file_unless_asked_to_delete_it(tmp_path):
    """The audio-hardware reconciler needs the empty file; the coupling reconciler
    needs the delete."""

    for delete, exists in ((False, True), (True, False)):
        path = tmp_path / f"delete-{delete}.env"
        path.write_text("ONLY=1\n", encoding="utf-8")
        text, changed = locked_upsert_env_file(
            path, lambda _cur: [("ONLY", None)], delete_when_empty=delete
        )
        assert (text, changed) == ("", True)
        assert path.exists() is exists
        if exists:
            assert path.read_bytes() == b""


@pytest.mark.parametrize(
    "value",
    [
        "plain",
        "'single quoted'",
        '"double quoted"',
        "with spaces",
        '"escaped \\" quote"',
        "",
    ],
    ids=["plain", "single", "double", "spaces", "escaped", "empty"],
)
def test_both_env_readers_resolve_one_written_file_identically(tmp_path, value):
    path = tmp_path / "shared.env"
    path.write_text(format_env_text({"K": value}, owner="a test"), encoding="utf-8")

    via_atomic_io = locked_transform_env_file(path, dict, owner="a test")
    via_env_file = read_env_file(path)

    assert via_atomic_io == via_env_file


def test_write_env_file_round_trips_at_the_default_secret_mode(tmp_path):
    # These files hold API keys.
    path = tmp_path / "v.env"
    write_env_file(str(path), {"A_KEY": "abc", "PROVIDER": "acme"}, owner="a test")
    assert os.stat(path).st_mode & 0o777 == 0o600
    assert env_file.read_env_file(str(path)) == {"A_KEY": "abc", "PROVIDER": "acme"}


def test_write_env_file_owner_header_is_a_comment_line_readers_skip(tmp_path):
    # The header names the file's one writer, and must not read as a setting.
    path = tmp_path / "v.env"
    write_env_file(
        str(path), {"A_KEY": "abc"}, owner="the /example wizard",
    )
    text = path.read_text()
    assert text.splitlines()[0] == "# Written by the /example wizard."
    assert env_file.read_env_file(str(path)) == {"A_KEY": "abc"}
    assert env_file.parse_env_mapping(text) == {"A_KEY": "abc"}


def test_write_env_file_rejects_a_newline_value_leaving_the_file_intact(tmp_path):
    # systemd's parser has no escape, so a newline would add a second assignment.
    path = tmp_path / "v.env"
    write_env_file(str(path), {"OK": "first"}, owner="a test")
    with pytest.raises(ValueError):
        write_env_file(str(path), {"OK": "second", "BAD": "no\nline"}, owner="a test")
    assert env_file.read_env_file(str(path)) == {"OK": "first"}
