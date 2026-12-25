# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Binary resolution and bounded-subprocess offline render invocation. See ADR-0304.

Facts of the pinned CamillaDSP v4.1.3 (``src/bin.rs``) that the argv rests on:

* A bare config path starts no websocket server and no statefile: both need
  their own flag. Without ``--wait`` the process exits when the ``WavFile``
  capture reaches its end.
* ``--gain`` sets the Main fader before the first chunk, with no ramp.
* A negative gain must be one ``=``-joined token (``--gain=-12.3``); as two
  tokens the value is refused.
"""

from __future__ import annotations

import os
import re
import resource
import shutil
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path

from jasper.platform.json_fields import sha256_file

PINNED_CAMILLADSP_VERSION = "v4.1.3"
_VERSION_SUBSTRING = "4.1.3"
# The deployed release binary carries no `32bit` Cargo feature, so it processes
# in 64-bit float; v4.1.3 spells that sample format "F64_LE" and rejects the
# retired "FLOAT64LE".
DEPLOYED_PROCESSING_PRECISION = "F64_LE"

_DEFAULT_UNIT_NAME = "jasper-camilla.service"
_EXEC_START_PATH_RE = re.compile(r"path=(\S+)")


class RenderError(RuntimeError):
    """A binary resolution or render invocation failed: this module's whole failure surface."""


@dataclass(frozen=True, slots=True)
class RenderBounds:
    timeout_s: float
    rlimit_as_bytes: int
    rlimit_cpu_s: int
    nice: int


@dataclass(frozen=True, slots=True)
class BinaryIdentity:
    path: str
    version_output: str
    sha256: str

    def identity_artifact(self) -> dict[str, object]:
        return {
            "binary_path": self.path,
            "camilladsp_version": PINNED_CAMILLADSP_VERSION,
            "version_output": self.version_output,
            "binary_sha256": self.sha256,
        }


def _sha256_file(path: Path) -> str:
    try:
        return sha256_file(path)
    except OSError as exc:
        raise RenderError(f"could not read {path} to hash it: {exc}") from exc


def _running_unit_exec_start_path(unit_name: str) -> str:
    """The executable path systemd runs for the unit, from its structured ``ExecStart`` property."""

    try:
        result = subprocess.run(
            ["systemctl", "show", unit_name, "--property=ExecStart", "--value"],
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise RenderError(
            f"could not query systemctl for {unit_name}'s ExecStart: {exc}"
        ) from exc
    if result.returncode != 0:
        raise RenderError(
            f"systemctl show {unit_name} failed (rc={result.returncode}): "
            f"{result.stderr.strip()}"
        )
    match = _EXEC_START_PATH_RE.search(result.stdout)
    if match is None:
        raise RenderError(
            f"could not parse a path= field from {unit_name}'s ExecStart: "
            f"{result.stdout!r}"
        )
    return match.group(1)


def resolve_render_binary(
    *, unit_name: str = _DEFAULT_UNIT_NAME, env: dict[str, str] | None = None
) -> BinaryIdentity:
    """The binary the running unit executes, refused unless it is :data:`PINNED_CAMILLADSP_VERSION`.

    A ``JASPER_CAMILLADSP_BIN`` that names another path refuses: a render must
    use the binary the speaker plays through.
    """

    environ = os.environ if env is None else env
    resolved_path = _running_unit_exec_start_path(unit_name)
    override = environ.get("JASPER_CAMILLADSP_BIN")
    if override and override != resolved_path:
        raise RenderError(
            "JASPER_CAMILLADSP_BIN is set to "
            f"{override!r} but the running unit resolves to {resolved_path!r} — "
            "refusing rather than silently preferring the override"
        )
    binary_path = Path(resolved_path)
    try:
        if not binary_path.is_file():
            raise RenderError(f"resolved render binary does not exist: {binary_path}")
    except OSError as exc:
        raise RenderError(
            f"could not stat the resolved render binary {binary_path}: {exc}"
        ) from exc
    resolved = shutil.which(str(binary_path)) or (
        str(binary_path) if os.access(binary_path, os.X_OK) else None
    )
    if resolved is None:
        raise RenderError(f"resolved render binary is not executable: {binary_path}")

    try:
        version_result = subprocess.run(
            [str(binary_path), "--version"],
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise RenderError(f"could not run {binary_path} --version: {exc}") from exc
    version_output = (version_result.stdout or "") + (version_result.stderr or "")
    if _VERSION_SUBSTRING not in version_output:
        raise RenderError(
            f"render binary {binary_path} --version did not report "
            f"{PINNED_CAMILLADSP_VERSION}: {version_output!r}"
        )

    return BinaryIdentity(
        path=str(binary_path),
        version_output=version_output.strip(),
        sha256=_sha256_file(binary_path),
    )


@dataclass(frozen=True, slots=True)
class RenderInvocation:
    """One completed render's recorded argv, outcome, and timing."""

    argv: tuple[str, ...]
    returncode: int
    duration_s: float
    stdout_tail: str
    stderr_tail: str
    output_sha256: str
    output_byte_size: int


def _tail(text: str, limit: int = 2000) -> str:
    return text[-limit:] if len(text) > limit else text


def _rlimit_preexec(bounds: RenderBounds):
    def _apply() -> None:
        resource.setrlimit(
            resource.RLIMIT_AS, (bounds.rlimit_as_bytes, bounds.rlimit_as_bytes)
        )
        resource.setrlimit(
            resource.RLIMIT_CPU, (bounds.rlimit_cpu_s, bounds.rlimit_cpu_s)
        )
        os.nice(bounds.nice)

    return _apply


def render_config(
    binary_path: str,
    config_path: Path,
    *,
    output_path: Path,
    bounds: RenderBounds,
    fader_db: float,
) -> RenderInvocation:
    """Render files with the recorded Main fader value."""

    argv = (binary_path, f"--gain={fader_db}", str(config_path))
    try:
        if not output_path.parent.exists():
            raise RenderError(
                f"render output directory does not exist: {output_path.parent}"
            )
        if output_path.exists():
            output_path.unlink()
    except OSError as exc:
        raise RenderError(
            f"could not prepare the render destination {output_path}: {exc}"
        ) from exc

    start = time.monotonic()
    try:
        result = subprocess.run(
            argv,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=bounds.timeout_s,
            check=False,
            preexec_fn=_rlimit_preexec(bounds),
        )
    except subprocess.TimeoutExpired as exc:
        # Ahead of its parent class below, which means the bounds were not applied.
        raise RenderError(
            f"render timed out after {bounds.timeout_s}s: argv={argv!r}"
        ) from exc
    except subprocess.SubprocessError as exc:
        # CPython reports a raising `preexec_fn` this way, never as OSError. macOS
        # refuses every finite RLIMIT_AS.
        raise RenderError(
            f"could not apply the render bounds in the child process: {exc} "
            f"(requested {bounds})"
        ) from exc
    except OSError as exc:
        raise RenderError(f"could not start render subprocess: {exc}") from exc
    duration_s = time.monotonic() - start

    stdout_tail = _tail((result.stdout or b"").decode("utf-8", errors="replace"))
    stderr_tail = _tail((result.stderr or b"").decode("utf-8", errors="replace"))
    if result.returncode != 0:
        raise RenderError(
            f"render exited {result.returncode}: argv={argv!r} "
            f"stdout={stdout_tail!r} stderr={stderr_tail!r}"
        )
    try:
        if not output_path.is_file():
            raise RenderError(
                f"render exited 0 but produced no output file: {output_path}"
            )
        output_byte_size = output_path.stat().st_size
    except OSError as exc:
        raise RenderError(
            f"render exited 0 but its output {output_path} could not be "
            f"inspected: {exc}"
        ) from exc
    return RenderInvocation(
        argv=argv,
        returncode=result.returncode,
        duration_s=duration_s,
        stdout_tail=stdout_tail,
        stderr_tail=stderr_tail,
        output_sha256=_sha256_file(output_path),
        output_byte_size=output_byte_size,
    )


__all__ = [
    "BinaryIdentity",
    "DEPLOYED_PROCESSING_PRECISION",
    "PINNED_CAMILLADSP_VERSION",
    "RenderBounds",
    "RenderError",
    "RenderInvocation",
    "render_config",
    "resolve_render_binary",
]
