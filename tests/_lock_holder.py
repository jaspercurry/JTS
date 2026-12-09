# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Hold an env file's advisory lock the way its other writers do."""
from __future__ import annotations

import os
import subprocess
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from jasper.platform.atomic_io import env_lock_path


@contextmanager
def spawn_lock_holder(
    env_file: Path,
    *,
    hold_seconds: float,
    write_back: str = "",
    reap_timeout: float = 60.0,
) -> Iterator[None]:
    """Hold ``env_file``'s advisory lock for up to ``hold_seconds``.
    """
    lock = env_lock_path(os.fspath(env_file))
    holding = env_file.parent / f".{env_file.name}.holding"
    script = [
        f'exec 9>>"{lock}"',
        "flock 9",
        f'snapshot="$(cat "{env_file}" 2>/dev/null || true)"',
        f': > "{holding}"',
        f"sleep {hold_seconds}",
    ]
    if write_back:
        script.append(
            'printf "%s\\n%s" "$snapshot" "$JTS_LOCK_HOLDER_APPEND" '
            f'> "{env_file}"'
        )
    holder = subprocess.Popen(
        ["bash", "-c", "\n".join(script) + "\n"],
        env={**os.environ, "JTS_LOCK_HOLDER_APPEND": write_back},
    )
    try:
        deadline = time.monotonic() + 10
        while not holding.exists():
            assert time.monotonic() < deadline, "holder never took the lock"
            time.sleep(0.01)
        yield
    finally:
        holder.terminate()
        holder.wait(timeout=reap_timeout)
