# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Binary resolution and bounded-subprocess offline render invocation.

Native-render derivation: see
``docs/adr/0304-the-bass-level-axis-is-fixed-level-windows.md``.

This module owns its own binary resolution and subprocess shape. It does
**not** import :mod:`jasper.camilla.apply` — that module's ``_camilladsp_binary``
prefers ``JASPER_CAMILLADSP_BIN`` (R5 explicitly forbids that for renders: a
set-but-different override must refuse, not be silently preferred), and its
``--check`` validation invocation is a different operation from a real render.
The bounded-subprocess *shape* (explicit argv, timeout, captured
stdout/stderr, typed result) mirrors ``jasper/camilla/apply.py``'s pattern per R5's own
text, tightened with the R9 rlimits.

Upstream citations verified against the pinned CamillaDSP v4.1.3 source
(https://github.com/HEnquist/camilladsp/tree/v4.1.3):

* **No websocket / statefile without the flags.** ``src/bin.rs``: the
  websocket server only starts ``if let Some(port) = matches.get_one::<usize>
  ("port")`` — omitting ``-p``/``--port`` (and therefore ``-a``/``--address``,
  which ``.requires("port")``) starts no server. ``--statefile`` is a
  separate, independent flag. Passing only a bare positional config path
  loads it, processes until the ``WavFile`` capture reaches EOF, and (since
  ``--wait`` is not passed) the outer loop's ``!wait && !has_commands`` branch
  returns ``EXIT_OK`` — a clean one-shot batch run.
* **``--version`` reports "4.1.3".** ``Cargo.toml`` pins ``version = "4.1.3"``
  with the ``cargo`` clap feature enabled, so clap's derived ``--version``
  output contains that exact string.
* **``--gain`` reproduces the recorded fader gain, immediately, no ramp.**
  ``src/bin.rs``: ``Arg::new("gain").short('g').long("gain")`` takes one
  numeric value (``parse_gain_value``, range [-120, 20]) and sets
  ``initial_volumes[0]`` — index 0, the exact index
  ``Pipeline::from_config`` reads via ``processing_params.current_volume(0)``
  for ``self.volume``. ``filters/basicfilters.rs``'s ``Volume::new`` sets
  ``ramp_start: current_volume`` and starts with ``ramp_step: 0`` ("not in a
  ramp") — the first processed chunk already applies the ``--gain`` value
  directly, no startup fade.
* **``--gain`` and its value MUST be one ``=``-joined argv token.** The
  ``gain`` ``Arg`` above has no ``.allow_hyphen_values(true)``, and clap is
  pinned at ``4.5.4`` (``Cargo.toml``). The README's own "Initial volume"
  section is explicit: ``--gain=-12.3`` and ``-g-12.3`` work; ``--gain
  -12.3`` (a space, i.e. two argv elements) is listed under "have a space
  before the minus sign and do **NOT** work." JTS fader values are always
  ``<= 0`` dB, so :func:`render_config` always emits the single-token
  ``--gain=<value>`` form — see its docstring.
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

from jasper.audio_measurement.evidence_identity import json_fingerprint
from jasper.platform.json_fields import sha256_file

PINNED_CAMILLADSP_VERSION = "v4.1.3"
_VERSION_SUBSTRING = "4.1.3"
# The deployed release binary (deploy/install.sh's camilladsp-linux-aarch64
# tarball for CAMILLA_VERSION=v4.1.3) is built by upstream's `linux_aarch64`
# release job as plain `cargo build --release` (no --features), so it carries
# no `32bit` Cargo feature. `src/lib.rs` then pins `PrcFmt = f64` for that
# build: the deployed processing precision is 64-bit float. "F64_LE" is the
# CORRECT CamillaDSP v4.1.3 device-format spelling for that precision
# (src/config/mod.rs `FileSampleFormat`/`BinarySampleFormat`, both
# `{..., S24_4_RJ_LE, S24_4_LJ_LE, S24_3_LE, S32_LE, F32_LE, F64_LE}`) —
# "FLOAT64LE" is a retired v1/v2 spelling and is REJECTED by this pinned
# build (`deny_unknown_fields`). See derivation.py's module docstring for
# the full citation chain.
DEPLOYED_PROCESSING_PRECISION = "F64_LE"
# Increment when offline derivation changes the transform or device geometry.
DERIVATION_FUNCTION_VERSION = "1"

_DEFAULT_UNIT_NAME = "jasper-camilla.service"
_EXEC_START_PATH_RE = re.compile(r"path=(\S+)")
_FORBIDDEN_ARGV_TOKENS = frozenset({"--statefile", "-p", "--port", "-a", "--address"})


class RenderError(RuntimeError):
    """A binary resolution or render invocation failed.

    **This module's whole failure surface.** Every filesystem operation
    converts ``OSError``; every subprocess call converts ``OSError`` and
    ``TimeoutExpired``; and the ONE call that carries a ``preexec_fn``
    (:func:`render_config`) additionally converts ``SubprocessError``. That
    asymmetry is deliberate rather than an oversight: ``subprocess.run``
    reports an ordinary startup failure as an ``OSError`` subclass, and the
    only route by which a child's failure arrives as something else is a
    ``preexec_fn`` raising — which CPython reports as ``SubprocessError``. The
    other two sites pass no ``preexec_fn``, so an arm there would handle an
    exception that cannot occur for any cause a maintainer will meet. (Not
    strictly none: CPython also falls back to ``SubprocessError("Bad exception
    data from child: …")`` when the errpipe payload does not split into three
    fields. That is memory-corruption-grade, and an arm for it would still be
    dead weight.) A caller that handles ``RenderError`` has therefore handled
    the module.

    That is load-bearing rather than tidy: callers refuse on ``RenderError``
    and map it to a "no verdict was reached" exit, while anything escaping them
    lands as "a graded branch did not match" — a finding reported for a run
    that never rendered a sample. Anything added here that touches the
    filesystem or spawns a child converts too;
    ``tests/test_active_speaker_bench_render.py`` pins the sites.
    """


@dataclass(frozen=True, slots=True)
class RenderBounds:
    """R9's process-local bounds — recorded campaign-manifest inputs, never
    unstated constants."""

    timeout_s: float
    rlimit_as_bytes: int
    rlimit_cpu_s: int
    nice: int


@dataclass(frozen=True, slots=True)
class BinaryIdentity:
    """R5's resolved, recorded render-binary identity."""

    path: str
    version_output: str
    sha256: str
    camilladsp_build_id: str

    @property
    def tap_implementation_id(self) -> str:
        """The frozen protocol's string ``tap_implementation_id`` fingerprint.

        The canonical lowercase SHA-256 ``json_fingerprint`` over
        ``{camilladsp_version, binary_sha256, derivation_function_version}``.
        ``binary_path`` is deliberately excluded (a filesystem path is not a
        stable identity input); it lives only in the retained identity
        artifact alongside the fingerprinted fields.
        """

        return json_fingerprint(
            {
                "camilladsp_version": PINNED_CAMILLADSP_VERSION,
                "binary_sha256": self.sha256,
                "derivation_function_version": DERIVATION_FUNCTION_VERSION,
            },
            field_name="tap_implementation_id",
        )

    def identity_artifact(self) -> dict[str, object]:
        """The retained identity artifact: the fingerprinted fields plus the
        (non-fingerprinted) resolved path, so the resolution stays replayable."""

        return {
            "binary_path": self.path,
            "camilladsp_version": PINNED_CAMILLADSP_VERSION,
            "version_output": self.version_output,
            "binary_sha256": self.sha256,
            "derivation_function_version": DERIVATION_FUNCTION_VERSION,
            "tap_implementation_id": self.tap_implementation_id,
            "camilladsp_build_id": self.camilladsp_build_id,
        }


def _sha256_file(path: Path) -> str:
    try:
        return sha256_file(path)
    except OSError as exc:
        raise RenderError(f"could not read {path} to hash it: {exc}") from exc


def _running_unit_exec_start_path(unit_name: str) -> str:
    """R5: resolve the binary path from the running unit's ``ExecStart``.

    Uses ``systemctl show <unit> --property=ExecStart --value``: systemd's own
    resolved view (handles drop-ins / relative-to-absolute resolution), rather
    than hand-parsing the unit file text (line continuations, comments). The
    property value is systemd's structured
    ``{ path=... ; argv[]=... ; ... }`` form for a single ``ExecStart=``; the
    ``path=`` field is the exact executable path systemd invokes. This is the
    simplest robust read available without a D-Bus client dependency; verify
    the parse holds on-device before relying on it (there is no CI host with
    a real systemd + jasper-camilla.service to exercise this against).
    """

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
    """R5: resolve, verify, and record the render binary's identity.

    ``JASPER_CAMILLADSP_BIN`` is ignored for renders; if it is set AND differs
    from the unit-resolved path, the campaign refuses rather than silently
    preferring the override. The recorded version must equal
    :data:`PINNED_CAMILLADSP_VERSION` or the campaign refuses.
    """

    environ = os.environ if env is None else env
    resolved_path = _running_unit_exec_start_path(unit_name)
    override = environ.get("JASPER_CAMILLADSP_BIN")
    if override and override != resolved_path:
        raise RenderError(
            "JASPER_CAMILLADSP_BIN is set to "
            f"{override!r} but the running unit resolves to {resolved_path!r} — "
            "refusing rather than silently preferring the override (R5)"
        )
    binary_path = Path(resolved_path)
    # The `raise RenderError` NESTED inside this `try` propagates rather than
    # being caught by the `except OSError` below it — RenderError subclasses
    # RuntimeError, never OSError. Three sites in this module take that shape
    # (here, and both blocks in `render_config`) because hoisting the check out
    # would cost more in readability than it buys. It is not a latent bug; do
    # not "fix" it, and do not reorder it into one by widening the except.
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

    sha256 = _sha256_file(binary_path)
    build_id = f"camilladsp-{PINNED_CAMILLADSP_VERSION}-{sha256[:12]}"
    return BinaryIdentity(
        path=str(binary_path),
        version_output=version_output.strip(),
        sha256=sha256,
        camilladsp_build_id=build_id,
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
    """Render files with the recorded Main fader value.

    Negative gains need the single-token ``--gain=<db>`` syntax in v4.1.3.
    Omitting websocket/statefile flags keeps this process isolated.
    """

    argv = (binary_path, f"--gain={fader_db}", str(config_path))
    # Split each token on its FIRST "=" before the membership check: an
    # embedded forbidden flag (e.g. a hypothetical "--port=1234" token)
    # would otherwise bypass an exact-string check that only ever sees
    # "--gain=<value>"-shaped tokens as a single opaque string.
    if any(token.split("=", 1)[0] in _FORBIDDEN_ARGV_TOKENS for token in argv):
        raise RenderError(
            "render argv carries a statefile or websocket-bind token — refusing "
            f"before start: {argv!r}"
        )
    try:
        if not output_path.parent.exists():
            raise RenderError(
                f"render output directory does not exist: {output_path.parent}"
            )
        if output_path.exists():
            output_path.unlink()
    except OSError as exc:
        # Not redundant with the guards above: `exists()` re-raises anything
        # that is not ENOENT/ENOTDIR (an unsearchable bundle directory), and a
        # DIRECTORY at output_path satisfies `exists()` and then fails to
        # unlink. Both are OSError, which is not this module's failure type.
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
        # MUST stay ahead of the SubprocessError arm below — TimeoutExpired
        # SUBCLASSES SubprocessError, so swapping these two silently relabels
        # every genuine render timeout as a bounds-setup failure. A swap is
        # caught by tests/test_active_speaker_bench_render.py::
        # test_render_config_refuses_on_timeout, but ONLY because its match is
        # ANCHORED at "^render timed out after". Do not relax that anchor: the
        # bounds message below interpolates the exception, and TimeoutExpired
        # renders as "Command '...' timed out after 5.0 seconds", so an
        # unanchored search for "timed out" matches the WRONG message and the
        # guard silently stops guarding. Verified by mutation, both ways.
        raise RenderError(
            f"render timed out after {bounds.timeout_s}s: argv={argv!r}"
        ) from exc
    except subprocess.SubprocessError as exc:
        # An exception inside `preexec_fn` reaches the parent as
        # SubprocessError, NOT OSError: CPython's _posixsubprocess deliberately
        # declines to report the child's failure as an OSError, so the arm
        # below never sees it. With check=False that makes this the only way
        # this arm fires in practice — the child could not apply the bounds,
        # typically because an ambient hard rlimit is already below the one
        # requested, or because the platform refuses that limit outright
        # (macOS rejects a finite RLIMIT_AS at any value).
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
    "DERIVATION_FUNCTION_VERSION",
    "PINNED_CAMILLADSP_VERSION",
    "RenderBounds",
    "RenderError",
    "RenderInvocation",
    "render_config",
    "resolve_render_binary",
]
