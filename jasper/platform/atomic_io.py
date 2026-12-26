# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Atomic publication and locked env-file updates.

Same-directory tempfiles and ``os.replace`` keep readers from seeing partial
writes. Modes are set before publication. Parent-group publication is best
effort: a denied chgrp is logged and the writer keeps its own group;
``group_from_parent=False`` keeps root-only files out of that policy.

``preserve_target_stat`` retains an existing file's uid/gid/mode;
``preserve_target_owner`` retains uid/gid with the caller's requested mode.
Publication raises and cleans up on failure; callers own fail-soft policy.
Only stdlib and the cheap env parser/log emitter belong in this import graph
(ADR-0226).
"""
from __future__ import annotations

import errno
import json
import logging
import os
import stat
import tempfile
import time
from collections.abc import AsyncIterator, Iterable, Mapping
from contextlib import ExitStack, asynccontextmanager, contextmanager
from io import TextIOWrapper
from typing import Any, Callable, Protocol
from uuid import uuid4

import fcntl

from jasper.platform.env_file import parse_env_mapping
from jasper.platform.env_file import remove as env_remove
from jasper.platform.env_file import upsert as env_upsert
from jasper.platform.log_event import log_event

logger = logging.getLogger(__name__)

__all__ = [
    "CONFIG_FILE_MODE",
    "advisory_file_lock",
    "advisory_file_lock_async",
    "atomic_write_bytes",
    "atomic_write_json",
    "atomic_write_text",
    "env_key_action",
    "env_lock_path",
    "flock_held",
    "format_env_text",
    "fsync_directory",
    "locked_transform_env_file",
    "locked_update_env_file",
    "locked_upsert_env_file",
    "read_regular_bytes_nofollow",
    "write_env_file",
]

#: ``(key, value)`` sets one env-file key; ``(key, None)`` drops it.
EnvKeyAction = tuple[str, "str | None"]


class ReconcilerEnvAction(Protocol):
    """The set/unset shape of a reconciler's env action. Structural, because
    importing ``jasper.route.settings.RuntimeEnvAction`` would drag that policy
    layer into this module's import graph (ADR-0226)."""

    @property
    def action(self) -> str: ...

    @property
    def key(self) -> str: ...

    @property
    def value(self) -> str: ...


def env_key_action(action: ReconcilerEnvAction) -> EnvKeyAction:
    return action.key, action.value if action.action == "set" else None


_UNSUPPORTED_DIR_FSYNC = frozenset(
    {errno.EINVAL, errno.ENOTSUP, errno.EOPNOTSUPP}
)
_unsupported_fsync_logged = False


def fsync_directory(path: str | os.PathLike) -> None:
    """Make a directory entry's creation or removal durable: a rename or unlink
    is metadata, which syncing the file's own contents does not cover.

    A filesystem that does not support directory fsync is tolerated, with one
    WARNING per process: it is a static property of the mount, and repeats would
    evict real diagnostics from the flight recorder. Real faults (EIO, EACCES, a
    vanished path) always raise.
    """

    flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_DIRECTORY", 0)
    descriptor = os.open(path, flags)
    try:
        os.fsync(descriptor)
    except OSError as exc:
        if exc.errno not in _UNSUPPORTED_DIR_FSYNC:
            raise
        global _unsupported_fsync_logged
        if not _unsupported_fsync_logged:
            _unsupported_fsync_logged = True
            log_event(
                logger,
                "atomic_io.dir_fsync_unsupported",
                level=logging.WARNING,
                path=path,
                error=exc,
                note="rename durability is best-effort on this filesystem",
            )
    finally:
        os.close(descriptor)


def _publish_parent_group(fd: int, parent_gid: int, *, path: str) -> None:
    """Best-effort chgrp of an unpublished file to its parent's group."""
    if os.fstat(fd).st_gid == parent_gid:
        return
    try:
        os.fchown(fd, -1, parent_gid)
    except PermissionError:
        log_event(
            logger,
            "atomic_io.group_publish_failed",
            level=logging.WARNING,
            path=path,
            gid=parent_gid,
        )


# A peer that cannot open the lock file cannot take the lock, and units disagree
# on ``UMask=``, so the mode is asserted on every acquire rather than left to
# whichever unit creates the file. See ADR-0196.
SHARED_LOCK_MODE = 0o660

# Per-request web paths wait on these locks; a coarser sleep would round every
# handoff up.
_LOCK_POLL_SECONDS = 0.01


def flock_held(
    path: str | os.PathLike,
    *,
    missing: bool | None,
    nofollow: bool = False,
) -> bool | None:
    """Is a writer holding an exclusive advisory lock on ``path`` right now?

    ``None`` means "cannot say". The probe creates NOTHING: under
    ``ProtectSystem=strict`` the lock directory may not be writable, and a
    created file would answer for a lock nobody has taken. It takes a SHARED,
    non-blocking lock, so two probes never exclude each other, but a writer whose
    non-blocking acquire lands inside a probe's window must retry.

    ``missing`` is the answer for an absent file: ``False`` where that proves no
    writer, else ``None``. ``nofollow`` answers ``None`` for a symlink.
    """
    flags = os.O_RDONLY | (getattr(os, "O_NOFOLLOW", 0) if nofollow else 0)
    try:
        fd = os.open(os.fspath(path), flags)
    except FileNotFoundError:
        return missing
    except OSError:
        return None
    try:
        fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    except OSError:
        return None
    finally:
        os.close(fd)
    return False


@contextmanager
def advisory_file_lock(
    path: str | os.PathLike,
    *,
    mode: int = SHARED_LOCK_MODE,
    group_from_parent: bool = True,
    timeout_sec: float | None = None,
):
    """Hold an exclusive advisory lock on ``path``.

    Pass a ``mode`` narrower than :data:`SHARED_LOCK_MODE` only for a lock no
    second service user may take. ``group_from_parent`` keeps a root-run holder
    from locking a non-root peer out of a shared state directory. Mode and group
    are BEST EFFORT: a non-owner cannot repair either, so a denial is logged and
    the acquire proceeds. ``timeout_sec`` bounds the wait; ``None`` blocks, for
    tiny state updates with no latency contract.
    """

    fspath = os.fspath(path)
    parent = os.path.dirname(fspath) or "."
    os.makedirs(parent, exist_ok=True)
    # Read-only: flock needs no more, and a card that went read-only still opens
    # an existing file this way. O_NONBLOCK: a read-only open of a FIFO waits for
    # a writer, before its type is checked; a regular file ignores the flag.
    flags = (
        os.O_RDONLY | os.O_CREAT | os.O_NONBLOCK | getattr(os, "O_NOFOLLOW", 0)
    )
    fd = os.open(fspath, flags, 0o666)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError(errno.EINVAL, "lock path is not a regular file", fspath)
        if group_from_parent:
            _publish_parent_group(fd, os.stat(parent).st_gid, path=fspath)
        # A group writer can open a root-owned lock but cannot chmod it, so skip
        # the chmod when the mode is already right.
        if stat.S_IMODE(os.fstat(fd).st_mode) != mode:
            try:
                os.fchmod(fd, mode)
            except PermissionError:
                # The open already succeeded, so the lock is functional.
                log_event(
                    logger,
                    "atomic_io.lock_mode_failed",
                    level=logging.WARNING,
                    path=fspath,
                    mode=f"0o{mode:o}",
                )
        lock: TextIOWrapper = os.fdopen(fd, encoding="utf-8")
    except (OSError, ValueError):
        os.close(fd)
        raise
    acquired = False
    try:
        if timeout_sec is None:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
            acquired = True
        else:
            if timeout_sec < 0:
                raise ValueError("timeout_sec must be non-negative")
            deadline = time.monotonic() + timeout_sec
            while True:
                try:
                    fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    acquired = True
                    break
                except BlockingIOError:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise TimeoutError(
                            f"timed out waiting for lock {fspath}"
                        ) from None
                    time.sleep(min(_LOCK_POLL_SECONDS, remaining))
        yield lock
    finally:
        if acquired:
            fcntl.flock(lock.fileno(), fcntl.LOCK_UN)
        lock.close()


@asynccontextmanager
async def advisory_file_lock_async(
    path: str | os.PathLike,
    *,
    timeout_sec: float,
    mode: int = SHARED_LOCK_MODE,
    group_from_parent: bool = True,
    on_contended: Callable[[], None] | None = None,
    contended_after_sec: float = 0.0,
) -> AsyncIterator[TextIOWrapper]:
    """Hold :func:`advisory_file_lock` without blocking the event loop.

    ``asyncio.to_thread`` cannot be cancelled, so a waiter that leaves
    (cancelled, or past its deadline) can still have a worker win the flock
    afterwards. Such a lock is released, never entered: admission always means
    "inside ``timeout_sec``", and a late one raises ``TimeoutError``. The
    deadline starts on the loop, so ``timeout_sec`` below roughly 5 ms cannot be
    met across the thread hop. ``on_contended`` fires on the loop once the
    acquire has been pending for ``contended_after_sec``.
    """

    # Lazy: importing asyncio costs ~60 ms, and short-lived synchronous env
    # writers on a 415 MB Pi import this module (ADR-0226).
    import asyncio

    deadline = time.monotonic() + timeout_sec
    held = ExitStack()

    def _acquire() -> TextIOWrapper:
        return held.enter_context(
            advisory_file_lock(
                path,
                mode=mode,
                group_from_parent=group_from_parent,
                timeout_sec=max(0.0, deadline - time.monotonic()),
            )
        )

    acquire = asyncio.ensure_future(asyncio.to_thread(_acquire))

    def _release_when_settled(settled: asyncio.Future[Any]) -> None:
        if not settled.cancelled():
            # Retrieve, so a failed acquire is not an unretrieved task exception.
            settled.exception()
        held.close()

    try:
        if on_contended is not None:
            finished, _pending = await asyncio.wait(
                {acquire}, timeout=contended_after_sec
            )
            if not finished:
                on_contended()
        lock = await asyncio.shield(acquire)
        if time.monotonic() >= deadline:
            raise TimeoutError(f"timed out waiting for lock {os.fspath(path)}")
        yield lock
    finally:
        if acquire.done():
            _release_when_settled(acquire)
        else:
            acquire.add_done_callback(_release_when_settled)


def atomic_write_bytes(
    path: str | os.PathLike,
    data: bytes,
    *,
    mode: int | None = 0o644,
    group_from_parent: bool = True,
    preserve_target_stat: bool = False,
    preserve_target_owner: bool = False,
    durable: bool = False,
) -> None:
    """Atomically publish bytes. ``mode=None`` retains the creator's umask.

    A reader sees the old file or the complete new one, never a partial write.
    The parent directory is created if missing. Mode and group are applied to the
    tempfile BEFORE the rename, so there is no wider-permission window.

    ``preserve_target_stat=True`` replaces in place: an existing target's uid,
    gid and mode WIN over ``mode`` and ``group_from_parent``. Use it to rewrite a
    file the writing process does not own (``group_from_parent`` sets the GID
    only, so a root-run rewrite would leave the UID as root).
    ``preserve_target_owner=True`` copies uid/gid but keeps ``mode`` as stated,
    for a writer that owns the file's permissions and not its ownership. Both
    chowns are best-effort, and both fall back when there is no target.

    ``durable=True`` fsyncs the tempfile before publication; a failure there
    raises and nothing is published. A failed fsync of the parent directory after
    the rename is only logged: the content is already published.

    ``data`` is written in one shot from memory, so a large payload (an audio
    capture, a tens-of-megabytes download on a 415 MB Pi) must NOT come through
    here; such callers keep their own streamed tempfile+rename.

    Raises ``OSError`` on any I/O failure, after a best-effort unlink of the
    tempfile.
    """
    fspath = os.fspath(path)
    parent = os.path.dirname(fspath) or "."
    os.makedirs(parent, exist_ok=True)
    parent_gid = os.stat(parent).st_gid if group_from_parent else None
    target_stat = None
    if preserve_target_stat or preserve_target_owner:
        try:
            target_stat = os.stat(fspath)
        except FileNotFoundError:
            target_stat = None
    if target_stat is not None:
        if preserve_target_stat:
            mode = stat.S_IMODE(target_stat.st_mode)
        parent_gid = None  # the target's own gid is more specific
    # Same directory, so os.replace is an atomic same-filesystem rename. The
    # "." + basename prefix makes a stray temp recognisable after a crash.
    basename = os.path.basename(fspath)
    if mode is None:
        tmp = os.path.join(parent, f".{basename}.{uuid4().hex}.tmp")
        fd = os.open(tmp, os.O_RDWR | os.O_CREAT | os.O_EXCL, 0o666)
    else:
        fd, tmp = tempfile.mkstemp(prefix="." + basename + ".", suffix=".tmp", dir=parent)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            if parent_gid is not None:
                _publish_parent_group(f.fileno(), parent_gid, path=fspath)
        if target_stat is not None:
            try:
                os.chown(tmp, target_stat.st_uid, target_stat.st_gid)
            except PermissionError:
                # A non-root caller cannot chown to another uid.
                pass
        if mode is not None:
            os.chmod(tmp, mode)  # before the rename: no wider-permission window
        if durable:
            # After ownership/mode changes, so the sync covers that metadata too.
            flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
            file_fd = os.open(tmp, flags)
            try:
                os.fsync(file_fd)
            finally:
                os.close(file_fd)
        os.replace(tmp, fspath)
        if durable:
            try:
                fsync_directory(parent)
            except OSError as exc:
                # Already published: only rename durability is degraded.
                log_event(
                    logger,
                    "atomic_io.post_publish_dir_fsync_failed",
                    level=logging.WARNING,
                    path=parent,
                    error=exc,
                )
    except Exception:  # noqa: BLE001
        try:
            os.unlink(tmp)
        except OSError as cleanup_exc:
            log_event(
                logger,
                "atomic_io.temp_cleanup_failed",
                level=logging.WARNING,
                path=tmp,
                error=cleanup_exc,
            )
        raise


def atomic_write_text(
    path: str | os.PathLike,
    text: str,
    *,
    mode: int | None = 0o644,
    group_from_parent: bool = True,
    preserve_target_stat: bool = False,
    preserve_target_owner: bool = False,
    durable: bool = False,
) -> None:
    """UTF-8 :func:`atomic_write_bytes`; see it for the full contract."""
    atomic_write_bytes(
        path,
        text.encode("utf-8"),
        mode=mode,
        group_from_parent=group_from_parent,
        preserve_target_stat=preserve_target_stat,
        preserve_target_owner=preserve_target_owner,
        durable=durable,
    )


# Group-readable for the non-root jasper-control; the group comes from the parent
# directory (``group_from_parent``).
CONFIG_FILE_MODE = 0o640


def atomic_write_json(
    path: str | os.PathLike,
    payload: Any,
    *,
    mode: int | None = 0o644,
    group_from_parent: bool = True,
    preserve_target_stat: bool = False,
    durable: bool = False,
    default: Callable[[Any], Any] | None = None,
) -> None:
    """Publish UTF-8 JSON with sorted keys, two-space indent and a final newline."""

    atomic_write_text(
        path,
        json.dumps(payload, indent=2, sort_keys=True, default=default) + "\n",
        mode=mode,
        group_from_parent=group_from_parent,
        preserve_target_stat=preserve_target_stat,
        durable=durable,
    )


def read_json_mapping(path: str | os.PathLike) -> dict[str, Any] | None:
    """One JSON object off disk, or ``None``; never raises. ``None`` covers
    missing, unreadable, not UTF-8, unparsable and a non-object top level."""
    try:
        with open(path, encoding="utf-8") as f:
            payload = json.load(f)
    except (OSError, ValueError):
        return None
    return payload if isinstance(payload, dict) else None


def format_env_text(values: Mapping[str, str], *, owner: str | None = None) -> str:
    """Render ``values`` as systemd ``EnvironmentFile`` text, one unquoted
    ``KEY=value`` line per key. Raises ``ValueError`` for a value carrying a
    newline, which would split into a bogus second assignment. ``owner``
    prepends a ``# Written by {owner}.`` header, which parsers skip.
    """
    lines: list[str] = []
    if owner is not None:
        lines.append(f"# Written by {owner}.\n")
    for key, value in values.items():
        if "\n" in value or "\r" in value:
            raise ValueError(f"env value for {key} contains newline")
        lines.append(f"{key}={value}\n")
    return "".join(lines)


def write_env_file(
    path: str | os.PathLike[str],
    values: Mapping[str, str],
    *,
    mode: int = 0o600,
    owner: str | None = None,
) -> None:
    """Atomically publish ``values`` as the file's COMPLETE contents.

    Two writers that each read, change one key and publish do lose each other's
    key: use :func:`locked_update_env_file` where writers race.

    ``mode`` defaults to 0600 because these files carry API keys and OAuth
    secrets; pass a group-readable mode for one a non-root daemon must read.
    ``owner`` is the writer name that AGENTS.md's Map section requires in the
    header of a ``/var/lib/jasper/*.env`` file.
    """
    atomic_write_text(path, format_env_text(values, owner=owner), mode=mode)


def env_lock_path(path: str) -> str:
    parent = os.path.dirname(path) or "."
    basename = os.path.basename(path)
    return os.path.join(parent, f".{basename}.lock")


# Matches the `flock -w 10` in deploy/lib/jasper-env-file.sh, so a shell writer
# and a Python one back off over the same bound.
ENV_FILE_LOCK_TIMEOUT_SECONDS = 10.0


def read_regular_bytes_nofollow(
    path: str | os.PathLike,
    *,
    max_bytes: int | None = None,
) -> bytes:
    """Read a bounded regular file by descriptor without following symlinks.

    ``O_NONBLOCK`` keeps a hostile FIFO from blocking before its type is checked;
    it has no effect on regular files. The cap is enforced while reading, so a
    growing inode cannot make a privileged reader allocate without bound.
    """

    fspath = os.fspath(path)
    if max_bytes is not None and max_bytes < 0:
        raise ValueError("max_bytes must be nonnegative")
    flags = (
        os.O_RDONLY
        | getattr(os, "O_CLOEXEC", 0)
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_NONBLOCK", 0)
    )
    fd = os.open(fspath, flags)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError(errno.EINVAL, "path is not a regular file", fspath)
        chunks: list[bytes] = []
        total = 0
        while True:
            read_size = 64 * 1024
            if max_bytes is not None:
                read_size = min(read_size, max_bytes + 1 - total)
                if read_size <= 0:
                    raise OSError(
                        errno.EFBIG,
                        f"path exceeds the {max_bytes}-byte cap",
                        fspath,
                    )
            chunk = os.read(fd, read_size)
            if not chunk:
                return b"".join(chunks)
            chunks.append(chunk)
            total += len(chunk)
            if max_bytes is not None and total > max_bytes:
                raise OSError(
                    errno.EFBIG,
                    f"path exceeds the {max_bytes}-byte cap",
                    fspath,
                )
    finally:
        os.close(fd)


def _read_env_state_nofollow(
    path: str,
    *,
    max_bytes: int | None = None,
) -> dict[str, str]:
    """Read one regular env file without following a replaceable symlink.

    These files often live in group-writable state directories and may be updated
    by a more-privileged peer; a plain ``open`` would let another group member
    redirect that peer to an arbitrary readable file.
    """

    return parse_env_mapping(_decode_env(
        read_regular_bytes_nofollow(path, max_bytes=max_bytes)
    ))


def _decode_env(data: bytes) -> str:
    """For the writers. systemd ignores a whole file with one byte that is not
    UTF-8, so every write must repair it. The damaged value stays, marked, and is
    not dropped: a missing key can mean its default, such as a source that is on."""
    return data.decode("utf-8", errors="replace")


def locked_update_env_file(
    path: str | os.PathLike,
    updates: Mapping[str, str],
    *,
    mode: int = 0o644,
    owner: str | None = None,
    group_from_parent: bool = True,
    lock_mode: int = SHARED_LOCK_MODE,
    max_bytes: int | None = None,
    lock_timeout_sec: float | None = None,
) -> dict[str, str]:
    """Serialize a read-modify-write update of a systemd EnvironmentFile.

    The advisory flock spans the read, the update and the replace, so cooperating
    writers preserve each other's keys. Returns the merged mapping as systemd
    would see it: a quoted value from another writer arrives resolved.
    """
    fspath = os.fspath(path)
    parent = os.path.dirname(fspath) or "."
    os.makedirs(parent, exist_ok=True)
    lock_path = env_lock_path(fspath)
    with advisory_file_lock(
        lock_path,
        mode=lock_mode,
        group_from_parent=group_from_parent,
        timeout_sec=lock_timeout_sec,
    ):
        try:
            state = _read_env_state_nofollow(fspath, max_bytes=max_bytes)
        except FileNotFoundError:
            state = {}
        state.update(dict(updates))
        text = format_env_text(state, owner=owner)
        atomic_write_text(
            fspath, text, mode=mode, group_from_parent=group_from_parent,
            preserve_target_owner=True,
        )
        return dict(state)


def locked_transform_env_file(
    path: str | os.PathLike,
    transform: Callable[[dict[str, str]], "dict[str, str] | None"],
    *,
    mode: int = 0o644,
    owner: str | None = None,
    group_from_parent: bool = True,
    lock_mode: int = SHARED_LOCK_MODE,
    max_bytes: int | None = None,
    lock_timeout_sec: float | None = None,
) -> dict[str, str] | None:
    """Serialize a full read-transform-write (or delete) of an EnvironmentFile.

    For writers that must DROP keys or DELETE the file. ``transform`` receives
    the current parsed dict (empty when the file is absent) and returns the
    COMPLETE new dict, or ``None`` to delete the file; its read runs under the
    lock, which closes the check-then-act race. Holds the SAME flock as
    :func:`locked_update_env_file`. Returns the written dict, or ``None`` when
    the file was deleted or left absent.
    """
    fspath = os.fspath(path)
    parent = os.path.dirname(fspath) or "."
    os.makedirs(parent, exist_ok=True)
    lock_path = env_lock_path(fspath)
    with advisory_file_lock(
        lock_path,
        mode=lock_mode,
        group_from_parent=group_from_parent,
        timeout_sec=lock_timeout_sec,
    ):
        try:
            state = _read_env_state_nofollow(fspath, max_bytes=max_bytes)
        except FileNotFoundError:
            state = {}
        new_state = transform(dict(state))
        if new_state is None:
            try:
                os.unlink(fspath)
            except FileNotFoundError:
                pass
            return None
        text = format_env_text(new_state, owner=owner)
        atomic_write_text(
            fspath, text, mode=mode, group_from_parent=group_from_parent,
            preserve_target_owner=True,
        )
        return dict(new_state)


def locked_upsert_env_file(
    path: str | os.PathLike,
    build_actions: Callable[[str], Iterable[EnvKeyAction]],
    *,
    mode: int = 0o644,
    dir_mode: int | None = None,
    delete_when_empty: bool = False,
) -> tuple[str, bool]:
    """Fold per-key edits onto one env file's TEXT under one hold of its lock.

    The dict-based siblings drop comments, blank lines and assignment order,
    which a reconciler that owns a few keys in a shared file must keep (see
    :mod:`jasper.platform.env_file`). ``build_actions`` runs against the text
    read while the lock is held, so a concurrent writer's key is folded in rather
    than lost (ADR-0235 G8). ``jasper_env_lock_path`` in
    ``deploy/lib/jasper-env-file.sh`` names the same lock, so shell and Python
    writers of a file exclude each other.

    ``dir_mode`` creates an ABSENT parent at that mode and never re-modes an
    existing one: the installer owns each env directory's mode and group.
    ``delete_when_empty`` unlinks a file the edits emptied.

    ``preserve_target_owner=True``: root creates these files at install with a
    service group (``root:jasper 0640``) inside a ``root:root`` directory, so
    publishing by parent group alone would lock the non-root status daemons out.
    ``mode`` is asserted on every write, which repairs a file some other writer
    left too narrow to read.

    Returns ``(text, changed)``. Raises ``OSError`` when the lock, the read or
    the write failed.
    """
    fspath = os.fspath(path)
    parent = os.path.dirname(fspath) or "."
    if dir_mode is not None and not os.path.isdir(parent):
        os.makedirs(parent, exist_ok=True)
        os.chmod(parent, dir_mode)
    with advisory_file_lock(
        env_lock_path(fspath), timeout_sec=ENV_FILE_LOCK_TIMEOUT_SECONDS
    ):
        try:
            data = read_regular_bytes_nofollow(fspath)
        except FileNotFoundError:
            data = b""
        text = _decode_env(data)
        changed = text.encode() != data
        for key, value in build_actions(text):
            text, moved = (
                env_remove(text, key)
                if value is None
                else env_upsert(text, key, value)
            )
            changed = changed or moved
        if not changed:
            return text, False
        if not text and delete_when_empty:
            try:
                os.unlink(fspath)
            except FileNotFoundError:
                pass
        else:
            atomic_write_text(
                fspath, text, mode=mode, preserve_target_owner=True
            )
    return text, changed
