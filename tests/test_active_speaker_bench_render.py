# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""R5/R9 — binary resolution and the argv contract, plus the replay paths.

Every subprocess call is mocked (``subprocess.run``) — no real camilladsp
binary, no real systemctl. Deterministic, no sleeps, no network.
"""

from __future__ import annotations

import argparse
import json
import os
import resource
import subprocess
import wave
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import numpy as np
import pytest
import yaml

from jasper.active_speaker.bench import bass_replay, render
from jasper.active_speaker.bench.replay import replay_graph, replay_levels
from jasper.platform.json_fields import sha256_file
from jasper.bass_extension.dynamic_graph import apply_dynamic_bass_graph
from jasper.cli.round_views import dsp_replay
from tests.test_bass_extension_dynamic import _base_graph, _descriptor
from tests.test_active_speaker_emit_bench_derivation import _emit
from tests.test_rear_output_foundation import _cardioid_baseline


class _FakeCompleted:
    def __init__(self, *, returncode: int = 0, stdout: object = b"", stderr: object = b"") -> None:
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


@pytest.mark.parametrize("bands", [None, ((55., 65.),)])
def test_digital_levels_read_the_selected_window_and_verify_output(tmp_path, bands):
    rate = 48000
    tone = np.sin(2 * np.pi * 60 * np.arange(rate) / rate)
    signal = np.concatenate([tone * .1, tone * .2])
    raw = tmp_path / 'output.f64le'
    np.column_stack([signal, signal / 2]).astype('<f8').tofile(raw)
    manifest = {'schema': 'jts_dsp_replay/1', 'render': {'output_sha256': sha256_file(raw)},
                'sample_rate_hz': rate, 'channels': 2, 'graph_sha256': 'graph', 'stimulus_sha256': 'stimulus',
                'main_db': -20}
    result = replay_levels(manifest, raw, (1, 2), **({"bands": bands} if bands else {}))
    expected = list(bands[0]) if bands else [50., 63.]
    band = next(b for b in result['channels'][0]['bands'] if b['band_hz'] == expected)
    if bands:
        assert len(result["channels"][0]["bands"]) == 1
    assert band['level_dbfs'] == pytest.approx(20 * np.log10(.2 / np.sqrt(2)), abs=.01)
    assert result['window_s'] == [1, 2]
    raw.write_bytes(b'changed')
    with pytest.raises(ValueError):
        replay_levels(manifest, raw, (1, 2))


@pytest.mark.parametrize("taper", [False, True])
def test_replay_graph_renders_unless_the_graph_reads_aux1(tmp_path, monkeypatch, taper):
    """A graph that reads Aux1 predates ADR-0359 and this replay carries no
    reference level for it any more (#5710 slice 2): refused. Any other
    graph renders at Main alone."""
    source = yaml.safe_load(_emit())
    if taper:
        source["filters"]["bass_ext_dynamic_loudness"] = {"type": "Loudness", "parameters": {"fader": "Aux1"}}
        source["pipeline"].append({"type": "Filter", "channels": [0], "names": ["bass_ext_dynamic_loudness"]})
    graph, stimulus = tmp_path / "graph.yml", tmp_path / "tone.wav"
    graph.write_text(yaml.safe_dump(source))
    with wave.open(str(stimulus), "wb") as wav:
        wav.setnchannels(2)
        wav.setsampwidth(2)
        wav.setframerate(48000)
        wav.writeframes(bytes(4 * 480))
    rendered = []

    def render_config(binary, config, *, fader_db, **_):
        rendered.append(fader_db)
        return render.RenderInvocation((), 0, 0.0, "", "", "", 0)

    monkeypatch.setattr("jasper.active_speaker.bench.replay.render_config", render_config)
    monkeypatch.setattr("jasper.active_speaker.bench.replay.resolve_render_binary",
                        lambda: SimpleNamespace(path="camilladsp", identity_artifact=dict))
    if taper:
        with pytest.raises(ValueError, match="^dsp_replay_fader_invalid$"):
            replay_graph(graph, stimulus, tmp_path / "out", main_db=-16.0)
        assert rendered == []
    else:
        manifest = replay_graph(graph, stimulus, tmp_path / "out", main_db=-16.0)
        assert rendered == [-16.0]
        assert manifest["main_db"] == -16.0


@pytest.mark.parametrize("cardioid", [False, True])
def test_bass_replay_derives_only_the_requested_comparisons(tmp_path, monkeypatch, cardioid):
    descriptor = _descriptor()
    preset = None
    base = _base_graph()
    if cardioid:
        preset, _, text = _cardioid_baseline(bass_extension=descriptor.payload())
        source = yaml.safe_load(text)
        base = yaml.safe_load(_cardioid_baseline()[2])
    else:
        source = apply_dynamic_bass_graph(base, descriptor, (0, 2))
    graph = tmp_path / 'source.yml'
    graph.write_text(yaml.safe_dump(source))
    calls = []

    def replay(path, stimulus, out, **faders):
        calls.append((yaml.safe_load(path.read_text()), faders))
        return {'output': str(out / 'output.f64le')}

    monkeypatch.setattr(bass_replay, 'replay_graph', replay)
    result = bass_replay.replay_bass(graph, tmp_path / 'tone.wav', tmp_path / 'replay',
        main_db=-16, descriptor=descriptor.payload(), channels=(0, 2), preset=preset)
    assert calls[0][0] == base
    assert calls[-1][0] == source
    assert calls[1][0] == {**source, 'pipeline': [step for step in source['pipeline'] if step['type'] != 'Processor']}
    assert [faders for _, faders in calls] == [{'main_db': -16}] * 3
    assert result['bass_attribution']['channels'] == [0, 2]
    assert yaml.safe_load(graph.read_text()) == source
    with pytest.raises(ValueError):
        bass_replay.replay_bass(graph, tmp_path / 'tone.wav', tmp_path / 'replay',
            main_db=-16, descriptor=descriptor.payload(), channels=(1, 3))
    assert len(calls) == 3


@pytest.mark.parametrize("with_preset", [False, True])
def test_bass_replay_cli_passes_the_optional_preset(tmp_path, monkeypatch, with_preset):
    preset, _, _ = _cardioid_baseline()
    preset_path = tmp_path / "preset.json"
    preset_path.write_text(json.dumps(preset.to_dict()))
    descriptor_path = tmp_path / "bass.json"
    descriptor_path.write_text(json.dumps(_descriptor().payload()))
    calls = []

    def replay(*args, **kwargs):
        calls.append(kwargs)
        return {"output": str(tmp_path / "output.f64le")}

    monkeypatch.setattr(bass_replay, "replay_bass", replay)
    parser = argparse.ArgumentParser()
    dsp_replay.add_parser(parser.add_subparsers(dest="command"))
    args = parser.parse_args([
        "dsp-replay", "source.yml", "tone.wav", "--main-db", "-16",
        "--out", str(tmp_path), "--bass-descriptor", str(descriptor_path), "--bass-channels", "0", "2",
        *(["--preset", str(preset_path)] if with_preset else []),
    ])
    assert args.func(args) == 0
    assert calls[0]["preset"] == (preset if with_preset else None)
    assert calls[0]["channels"] == (0, 2)


def test_bass_levels_attribute_output_changes_and_reject_unmatched_evidence(tmp_path):
    rate = 48000
    tone = np.sin(2 * np.pi * 60 * np.arange(rate) / rate)
    manifests = {}
    for name, gain in (('baseline', 0), ('full_boost', 9), ('delivered', 2)):
        directory = tmp_path if name == 'delivered' else tmp_path / name
        directory.mkdir(exist_ok=True)
        raw = directory / 'output.f64le'
        np.column_stack([tone * .01 * 10 ** (gain / 20), np.zeros(rate)]).astype('<f8').tofile(raw)
        manifests[name] = {'schema': 'jts_dsp_replay/1', 'render': {'output_sha256': sha256_file(raw)},
            'sample_rate_hz': rate, 'channels': 2, 'graph_sha256': name, 'stimulus_sha256': 'stimulus',
            'main_db': -16}
    manifest = manifests.pop('delivered')
    manifest['bass_attribution'] = {'stages': manifests, 'channels': [0], 'descriptor': {}, 'scope': 'net output'}
    raw = tmp_path / 'output.f64le'
    result = bass_replay.bass_replay_levels(manifest, raw, (0, 1))
    band = next(b for b in result['channels'][0]['bands'] if b['band_hz'] == [50., 63.])
    assert [band[key] for key in ('full_boost_gain_db', 'compressor_output_change_db', 'delivered_gain_db')] == [9, -7, 2]
    assert result['channels'][0]['bass_owner'] is True
    assert result['channels'][1]['bass_owner'] is False
    assert all(b['delivered_gain_db'] is None for b in result['channels'][1]['bands'])
    manifests['baseline']['main_db'] = -30
    with pytest.raises(ValueError):
        bass_replay.bass_replay_levels(manifest, raw, (0, 1))
    manifests['baseline']['main_db'] = -16
    (tmp_path / 'full_boost' / 'output.f64le').write_bytes(b'changed')
    with pytest.raises(ValueError):
        bass_replay.bass_replay_levels(manifest, raw, (0, 1))


def _stub_subprocess_run(
    monkeypatch: pytest.MonkeyPatch, responder
) -> None:
    def _run(argv, **kwargs):  # type: ignore[no-untyped-def]
        return responder(argv, kwargs)

    monkeypatch.setattr(subprocess, "run", _run)


# --------------------------------------------------------------------------- #
# R5: binary resolution
# --------------------------------------------------------------------------- #


def test_resolve_render_binary_reads_exec_start_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    binary_path = tmp_path / "camilladsp"
    binary_path.write_bytes(b"fake-elf-binary")
    binary_path.chmod(0o755)

    def _responder(argv, kwargs):  # type: ignore[no-untyped-def]
        if argv[:2] == ["systemctl", "show"]:
            return _FakeCompleted(
                returncode=0, stdout=f"path={binary_path} ; argv[]={binary_path}\n"
            )
        if str(binary_path) in argv and "--version" in argv:
            return _FakeCompleted(returncode=0, stdout="CamillaDSP 4.1.3\n")
        raise AssertionError(f"unexpected subprocess call: {argv}")

    _stub_subprocess_run(monkeypatch, _responder)
    identity = render.resolve_render_binary(env={})
    assert identity.path == str(binary_path)
    assert "4.1.3" in identity.version_output
    assert len(identity.sha256) == 64
    assert identity.camilladsp_build_id == f"camilladsp-v4.1.3-{identity.sha256[:12]}"


def test_resolve_render_binary_refuses_on_set_but_different_env_override(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    binary_path = tmp_path / "camilladsp"
    binary_path.write_bytes(b"fake-elf-binary")
    binary_path.chmod(0o755)

    def _responder(argv, kwargs):  # type: ignore[no-untyped-def]
        return _FakeCompleted(returncode=0, stdout=f"path={binary_path} ;\n")

    _stub_subprocess_run(monkeypatch, _responder)
    with pytest.raises(render.RenderError):
        render.resolve_render_binary(env={"JASPER_CAMILLADSP_BIN": "/some/other/binary"})


def test_resolve_render_binary_accepts_matching_env_override(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    binary_path = tmp_path / "camilladsp"
    binary_path.write_bytes(b"fake-elf-binary")
    binary_path.chmod(0o755)

    def _responder(argv, kwargs):  # type: ignore[no-untyped-def]
        if argv[:2] == ["systemctl", "show"]:
            return _FakeCompleted(returncode=0, stdout=f"path={binary_path} ;\n")
        return _FakeCompleted(returncode=0, stdout="CamillaDSP 4.1.3\n")

    _stub_subprocess_run(monkeypatch, _responder)
    identity = render.resolve_render_binary(env={"JASPER_CAMILLADSP_BIN": str(binary_path)})
    assert identity.path == str(binary_path)


def test_resolve_render_binary_refuses_wrong_version(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    binary_path = tmp_path / "camilladsp"
    binary_path.write_bytes(b"fake-elf-binary")
    binary_path.chmod(0o755)

    def _responder(argv, kwargs):  # type: ignore[no-untyped-def]
        if argv[:2] == ["systemctl", "show"]:
            return _FakeCompleted(returncode=0, stdout=f"path={binary_path} ;\n")
        return _FakeCompleted(returncode=0, stdout="CamillaDSP 4.2.0\n")

    _stub_subprocess_run(monkeypatch, _responder)
    with pytest.raises(render.RenderError):
        render.resolve_render_binary(env={})


def test_resolve_render_binary_refuses_when_systemctl_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _responder(argv, kwargs):  # type: ignore[no-untyped-def]
        return _FakeCompleted(returncode=1, stdout="", stderr="unit not found")

    _stub_subprocess_run(monkeypatch, _responder)
    with pytest.raises(render.RenderError):
        render.resolve_render_binary(env={})


def test_resolve_render_binary_refuses_when_resolved_path_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    missing = tmp_path / "nope"

    def _responder(argv, kwargs):  # type: ignore[no-untyped-def]
        return _FakeCompleted(returncode=0, stdout=f"path={missing} ;\n")

    _stub_subprocess_run(monkeypatch, _responder)
    with pytest.raises(render.RenderError):
        render.resolve_render_binary(env={})


# --------------------------------------------------------------------------- #
# R9: the argv contract
# --------------------------------------------------------------------------- #


def test_render_config_argv_carries_the_bracketed_fader_gain(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """B1/B-A: the render argv MUST carry ``--gain=<fader_db>`` as ONE
    ``=``-joined token — R4(c) always resolves to "reproduce the recorded
    fader gain" for the pinned build, and a render that omits it is
    systematically off by the fader's dB (silently permissive on the
    Discovery path, since finish_discovery never cross-checks against a
    live capture).

    Uses a NEGATIVE ``fader_db`` deliberately: JTS fader values are always
    ``<= 0`` dB, and the pinned v4.1.3 README's "Initial volume" section
    documents that clap (no ``allow_hyphen_values`` on this ``Arg``) parses
    a SPACE-separated ``--gain -6.5`` (two argv tokens) as broken —
    "have a space before the minus sign and do **NOT** work" — while
    ``--gain=-6.5`` (one token) works. A test asserting only the two-token
    shape would pass regardless of which form the code actually emits
    (this mock never invokes real clap), so the assertion below pins the
    single-token ``=`` form specifically."""

    output_path = tmp_path / "out.raw"
    seen_argv: list[Any] = []

    def _responder(argv, kwargs):  # type: ignore[no-untyped-def]
        seen_argv.append(argv)
        output_path.write_bytes(b"\x00" * 16)
        return _FakeCompleted(returncode=0)

    _stub_subprocess_run(monkeypatch, _responder)
    bounds = render.RenderBounds(
        timeout_s=5.0, rlimit_as_bytes=1 << 28, rlimit_cpu_s=5, nice=10
    )
    config_path = tmp_path / "cfg.yml"
    config_path.write_text("devices: {}\n")
    result = render.render_config(
        "/opt/camilladsp/camilladsp",
        config_path,
        output_path=output_path,
        bounds=bounds,
        fader_db=-6.5,
    )
    expected = ("/opt/camilladsp/camilladsp", "--gain=-6.5", str(config_path))
    assert result.argv == expected
    assert seen_argv == [expected]
    # Never two separate tokens ("--gain", "-6.5") — the documented-broken form.
    assert "--gain" not in result.argv


@pytest.mark.parametrize("forbidden", ["--statefile", "-p", "--port", "-a", "--address"])
def test_render_config_refuses_forbidden_argv_tokens_before_starting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, forbidden: str
) -> None:
    called = False

    def _responder(argv, kwargs):  # type: ignore[no-untyped-def]
        nonlocal called
        called = True
        return _FakeCompleted(returncode=0)

    _stub_subprocess_run(monkeypatch, _responder)
    bounds = render.RenderBounds(timeout_s=5.0, rlimit_as_bytes=1 << 28, rlimit_cpu_s=5, nice=10)
    # Simulate a hypothetical caller bug by invoking render_config with a
    # binary "path" that IS the forbidden token, proving the guard fires
    # before any subprocess starts.
    with pytest.raises(render.RenderError):
        render.render_config(
            forbidden,
            tmp_path / "cfg.yml",
            output_path=tmp_path / "out.raw",
            bounds=bounds,
            fader_db=0.0,
        )
    assert not called


@pytest.mark.parametrize("forbidden", ["--statefile", "-p", "--port", "-a", "--address"])
def test_render_config_refuses_forbidden_token_embedded_via_equals(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, forbidden: str
) -> None:
    """N-1: the forbidden-token check must split each argv token on "=" — an
    exact-string membership check alone would miss a hypothetical
    "--port=1234"-shaped single token, now that --gain=<value> establishes
    "=" as a valid argv-token shape in this exact construction path."""

    called = False

    def _responder(argv, kwargs):  # type: ignore[no-untyped-def]
        nonlocal called
        called = True
        return _FakeCompleted(returncode=0)

    _stub_subprocess_run(monkeypatch, _responder)
    bounds = render.RenderBounds(timeout_s=5.0, rlimit_as_bytes=1 << 28, rlimit_cpu_s=5, nice=10)
    with pytest.raises(render.RenderError):
        render.render_config(
            f"{forbidden}=evil",
            tmp_path / "cfg.yml",
            output_path=tmp_path / "out.raw",
            bounds=bounds,
            fader_db=0.0,
        )
    assert not called


def test_render_config_refuses_on_nonzero_exit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def _responder(argv, kwargs):  # type: ignore[no-untyped-def]
        return _FakeCompleted(returncode=1, stdout=b"", stderr=b"bad config")

    _stub_subprocess_run(monkeypatch, _responder)
    bounds = render.RenderBounds(timeout_s=5.0, rlimit_as_bytes=1 << 28, rlimit_cpu_s=5, nice=10)
    with pytest.raises(render.RenderError):
        render.render_config(
            "/opt/camilladsp/camilladsp",
            tmp_path / "cfg.yml",
            output_path=tmp_path / "out.raw",
            bounds=bounds,
            fader_db=0.0,
        )


def test_render_config_refuses_on_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Also the ordering guard for ``render_config``'s two ``subprocess`` arms.

    The match is ANCHORED, and that anchor is the whole guard. ``TimeoutExpired``
    subclasses ``SubprocessError``, so if those two ``except`` arms were ever
    swapped, a timeout would be caught by the bounds arm — whose message
    interpolates the exception, and ``TimeoutExpired`` renders as ``Command
    '...' timed out after 5.0 seconds``. An unanchored ``match="timed out"`` is
    a ``re.search`` and finds that substring in the WRONG message, so it passes
    under the swap and guards nothing (measured: swapped, all 54 cases in this
    file still passed). ``^render timed out after`` cannot match the bounds
    message, so it fails.

    What the swap would cost is diagnosis, not the exit code: every genuine
    300-second render timeout on the Pi would be reported as a bounds-setup
    failure, for a render whose bounds were fine and which then ran for five
    minutes — on the only offline-render instrument the bench has.
    """

    def _responder(argv, kwargs):  # type: ignore[no-untyped-def]
        raise subprocess.TimeoutExpired(cmd=argv, timeout=kwargs.get("timeout", 0))

    _stub_subprocess_run(monkeypatch, _responder)
    bounds = render.RenderBounds(timeout_s=5.0, rlimit_as_bytes=1 << 28, rlimit_cpu_s=5, nice=10)
    with pytest.raises(render.RenderError, match=r"^render timed out after"):
        render.render_config(
            "/opt/camilladsp/camilladsp",
            tmp_path / "cfg.yml",
            output_path=tmp_path / "out.raw",
            bounds=bounds,
            fader_db=0.0,
        )


def test_render_config_refuses_when_no_output_produced(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def _responder(argv, kwargs):  # type: ignore[no-untyped-def]
        return _FakeCompleted(returncode=0)  # exits 0 but writes nothing

    _stub_subprocess_run(monkeypatch, _responder)
    bounds = render.RenderBounds(timeout_s=5.0, rlimit_as_bytes=1 << 28, rlimit_cpu_s=5, nice=10)
    with pytest.raises(render.RenderError):
        render.render_config(
            "/opt/camilladsp/camilladsp",
            tmp_path / "cfg.yml",
            output_path=tmp_path / "out.raw",
            bounds=bounds,
            fader_db=0.0,
        )


_BOUNDS = render.RenderBounds(
    timeout_s=5.0, rlimit_as_bytes=1 << 28, rlimit_cpu_s=5, nice=10
)


def test_binary_identity_tap_implementation_id_excludes_binary_path() -> None:
    a = render.BinaryIdentity(
        path="/path/one", version_output="v", sha256="a" * 64, camilladsp_build_id="b"
    )
    b = render.BinaryIdentity(
        path="/path/two", version_output="v", sha256="a" * 64, camilladsp_build_id="b"
    )
    assert a.tap_implementation_id == b.tap_implementation_id
    artifact = a.identity_artifact()
    assert artifact["binary_path"] == "/path/one"
    assert "camilladsp_version" in artifact
    assert "binary_sha256" in artifact


# --------------------------------------------------------------------------- #
# the module's failure contract: OSError never escapes as itself
# --------------------------------------------------------------------------- #

#: Three conversion sites are reachable only through an unsearchable directory,
#: and root ignores the mode bits — so under root these do NOT pass vacuously,
#: they FAIL: the operation succeeds, and the case either matches the wrong
#: refusal or gets no refusal at all. A false red is as costly as a false
#: green, so they skip. (JTS CI runs unprivileged, so they do execute there.)
_NEEDS_UNPRIVILEGED = pytest.mark.skipif(
    hasattr(os, "geteuid") and os.geteuid() == 0,
    reason="chmod-based permission triggers do not apply to root",
)


def test_hashing_an_unreadable_file_is_a_render_error(tmp_path: Path) -> None:
    """``_sha256_file`` is the single conversion site for both of its callers."""

    with pytest.raises(render.RenderError, match="could not read .* to hash it"):
        render._sha256_file(tmp_path / "absent.raw")


def test_a_directory_at_the_render_destination_is_a_render_error(
    tmp_path: Path,
) -> None:
    """The case #2020 measured escaping to exit 1.

    A directory satisfies the ``exists()`` guard and then fails to unlink. The
    refusal lands before any subprocess starts, so no binary is involved.
    """

    output_path = tmp_path / "output.raw"
    output_path.mkdir()
    with pytest.raises(
        render.RenderError, match="could not prepare the render destination"
    ):
        render.render_config(
            "/opt/camilladsp/camilladsp",
            tmp_path / "config.yml",
            output_path=output_path,
            bounds=_BOUNDS,
            fader_db=0.0,
        )


@_NEEDS_UNPRIVILEGED
def test_a_child_that_cannot_apply_the_bounds_is_a_render_error(
    tmp_path: Path,
) -> None:
    """A ``preexec_fn`` failure is ``SubprocessError``, NOT ``OSError``.

    CPython's ``_posixsubprocess`` deliberately declines to report the child's
    failure as an ``OSError``, so an ``except OSError`` alone never sees it and
    it escapes to the caller as itself.

    The trigger is real, not stubbed: ``nice=-5`` makes ``os.nice()`` inside
    the actual ``_rlimit_preexec`` raise ``PermissionError`` in the actual
    child. So this exercises the whole path — real ``subprocess.run``, real
    ``preexec_fn``, real fork — rather than asserting the handler against a
    hand-thrown exception. It needs no camilladsp: the child dies in
    ``preexec_fn``, before ``exec``.

    The precise condition is narrower than "requires privilege": on Linux it is
    governed by ``RLIMIT_NICE``, which defaults to 0 but can be raised by
    ``ulimit -e``, a unit's ``LimitNICE=``, or ``docker --ulimit nice=``. On a
    host that has raised it, the child SUCCEEDS, ``/bin/echo`` exits 0, and this
    case fails on "produced no output file" instead of the expected match — a
    false red rather than a false green, and not CI-exposed, since GitHub
    runners and Docker both default it to 0.
    """

    bounds = render.RenderBounds(
        timeout_s=30.0,
        rlimit_as_bytes=resource.RLIM_INFINITY,
        rlimit_cpu_s=600,
        nice=-5,
    )
    with pytest.raises(
        render.RenderError, match="could not apply the render bounds"
    ):
        render.render_config(
            "/bin/echo",
            tmp_path / "config.yml",
            output_path=tmp_path / "out.raw",
            bounds=bounds,
            fader_db=0.0,
        )


@_NEEDS_UNPRIVILEGED
def test_an_unstattable_render_binary_is_a_render_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``is_file()`` on the resolved binary, under an unsearchable parent."""

    locked = tmp_path / "locked"
    locked.mkdir()
    binary_path = locked / "camilladsp"
    binary_path.write_bytes(b"fake-elf-binary")
    binary_path.chmod(0o755)

    def _responder(argv, kwargs):  # type: ignore[no-untyped-def]
        return _FakeCompleted(
            returncode=0, stdout=f"path={binary_path} ; argv[]={binary_path}\n"
        )

    _stub_subprocess_run(monkeypatch, _responder)
    locked.chmod(0o000)
    try:
        with pytest.raises(
            render.RenderError, match="could not stat the resolved render binary"
        ):
            render.resolve_render_binary(env={})
    finally:
        locked.chmod(0o755)


@_NEEDS_UNPRIVILEGED
def test_an_uninspectable_render_output_is_a_render_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The result block: ``is_file()``/``stat()`` after the binary exited 0.

    The bundle goes unsearchable DURING the render, which is the only trigger
    that can be constructed hardware-free: the destination-prep block ran while
    the directory was still fine, and a plain missing file is reported as
    "produced no output file" rather than as an OS failure. It is not the only
    trigger that exists — ``stat`` also fails on EIO from failing media, on
    ESTALE over NFS, and on a symlink loop introduced during the render window.
    """

    bundle = tmp_path / "bundle"
    bundle.mkdir()
    output_path = bundle / "output.raw"

    def _responder(argv, kwargs):  # type: ignore[no-untyped-def]
        output_path.write_bytes(b"rendered")
        bundle.chmod(0o000)
        return _FakeCompleted(returncode=0)

    _stub_subprocess_run(monkeypatch, _responder)
    try:
        with pytest.raises(render.RenderError, match="could not be inspected"):
            render.render_config(
                "/opt/camilladsp/camilladsp",
                tmp_path / "config.yml",
                output_path=output_path,
                bounds=_BOUNDS,
                fader_db=0.0,
            )
    finally:
        bundle.chmod(0o755)
