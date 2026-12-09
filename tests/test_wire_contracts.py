# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Cross-language / cross-process wire-contract guards."""
from __future__ import annotations

import ast
import asyncio
import json
import re
import subprocess
from functools import lru_cache
from pathlib import Path

import pytest

from jasper import mux as mux_module
from jasper.audio_control.assistant_volume import EffectiveVolumeContext
from jasper.platform import wire
from jasper.cli.aec_init import RECENT_WRITES_KEY, _reference_writes
from jasper.mux import _CONTROL_VERBS

REPO = Path(__file__).resolve().parents[1]
FANIN_STATE_RS = REPO / "rust" / "jasper-fanin" / "src" / "state.rs"
FANIN_CONFIG_RS = REPO / "rust" / "jasper-fanin" / "src" / "config.rs"
FANIN_MAIN_RS = REPO / "rust" / "jasper-fanin" / "src" / "main.rs"
OUTPUTD_STATE_RS = REPO / "rust" / "jasper-outputd" / "src" / "state.rs"


def _strip_comment_lines(text: str, *, markers: tuple[str, ...]) -> str:
    return "\n".join(
        line for line in text.splitlines()
        if not line.lstrip().startswith(markers)
    )


# Source-derived fan-in subtrees may be opaque; outputd uses Rust-verified JSON.
OPAQUE = "*"

_RUST_FN_RE = re.compile(r"^(?P<indent> *)(?:pub )?fn (?P<name>\w+)[(<]", re.MULTILINE)

#: One emitting step of a `String`-building writer, in source order.
_RUST_EMIT_RE = re.compile(
    r"""
      \w+\.push_str\(r\#""(?P<obj>\w+)":\{"\#\)      # opens "key":{
    | \w+\.push_str\(r\#""(?P<arr>\w+)":\["\#\)      # opens "key":[
    | \w+\.push_str\(r\#""(?P<frag>\w+)":"\#\)       # "key": <opaque fragment>
    | (?:push_str|format!)\(&?"\\"(?P<esc>\w+)\\":   # "key": built with format!
    | \w+\.push\('(?P<open>\{)'\)
    | \w+\.push\('(?P<close>[\}\]])'\)
    | (?:self\.)?(?P<helper>push_\w+)\(\s*(?:&mut\s+)?\w+,\s*"(?P<key>\w+)"
    | (?:self\.)?push_kv_\w+\(\s*(?:&mut\s+)?\w+,\s*(?P<dynamic>[a-z_][\w.]*)\s*,
    | (?:self\.)?(?P<inline>push_\w+_json)\(\s*(?:&mut\s+)?\w+\s*\)
    """,
    re.VERBOSE,
)


def _rust_fn_bodies(src: str) -> dict[str, str]:
    """Every `fn` body in rustfmt'd source, keyed by name."""
    bodies: dict[str, str] = {}
    lines = src.splitlines()
    for match in _RUST_FN_RE.finditer(src):
        start = src[: match.start()].count("\n")
        close = f"{' ' * len(match.group('indent'))}}}"
        for end in range(start + 1, len(lines)):
            if lines[end] == close:
                bodies[match.group("name")] = "\n".join(lines[start + 1 : end])
                break
    return bodies


def _parse_rust_emitter(
    body: str, node: dict, bodies: dict[str, str], seen: frozenset[str],
) -> None:
    stack = [node]
    for match in _RUST_EMIT_RE.finditer(body):
        top = stack[-1]
        opened = match.group("obj") or match.group("arr")
        if opened:
            stack.append(top.setdefault(opened, {}))
        elif match.group("frag"):
            top.setdefault(match.group("frag"), {})[OPAQUE] = {}
        elif match.group("esc"):
            top.setdefault(match.group("esc"), {})
        elif match.group("open"):
            # An anonymous object: the payload's own opening brace, or one
            # array element. Its keys belong to the node already on top.
            stack.append(top)
        elif match.group("close"):
            if len(stack) > 1:
                stack.pop()
        elif match.group("helper"):
            top.setdefault(match.group("key"), {})
        elif match.group("dynamic"):
            top[OPAQUE] = {}
        elif match.group("inline"):
            helper = bodies.get(match.group("inline"))
            if helper and match.group("inline") not in seen:
                _parse_rust_emitter(
                    helper, top, bodies, seen | {match.group("inline")},
                )


def _merge_json_keys(value: object, tree: dict) -> None:
    for node in value if isinstance(value, list) else [value]:
        if isinstance(node, dict):
            for key, child in node.items():
                _merge_json_keys(child, tree.setdefault(key, {}))


@lru_cache(maxsize=None)
def _status_key_tree(path: Path) -> dict:
    if path == OUTPUTD_STATE_RS:
        tree: dict = {}
        for line in (REPO / "tests/fixtures/outputd-snapshots.jsonl").read_text().splitlines():
            _merge_json_keys(json.loads(line), tree)
        return tree
    src = path.read_text().split("#[cfg(test)]", 1)[0]
    src = _strip_comment_lines(src, markers=("//",))
    bodies = _rust_fn_bodies(src)
    tree: dict = {}
    _parse_rust_emitter(bodies["snapshot_json"], tree, bodies, frozenset())
    return tree


def _rust_emitted_json_keys(path: Path) -> set[str]:
    """Every key name the emitter produces, at any depth — nesting flattened
    away, which is all a consumer read through an already-pinned parent needs.
    """
    def flatten(node: dict) -> set[str]:
        names: set[str] = set()
        for name, child in node.items():
            if name == OPAQUE:
                continue
            names.add(name)
            names |= flatten(child)
        return names

    return flatten(_status_key_tree(path))


def _emits_path(tree: dict, path: tuple[str, ...]) -> bool:
    node = tree
    for name in path:
        if OPAQUE in node:
            return True
        if name not in node:
            return False
        node = node[name]
    return True


# ---------------------------------------------------------------------------
# 1. fan-in STATUS JSON — Rust emitter vs Python consumers
#
# jasper-fanin answers `STATUS\n` on its control UDS with hand-rolled JSON.
# Python consumers read it with fail-soft .get() chains, so a renamed Rust key
# silently turns into None on /state, in the doctor, and in correction
# integrity snapshots. outputd's half of this contract executes in its own
# crate (`snapshot_json_emits_every_key_the_python_status_consumers_read` in
# rust/jasper-outputd/src/state.rs); fan-in's own `#[test]`s pin its emitted
# shape but never look at the Python call sites, so fan-in's emitter is
# scanned HERE instead.
#
# Names only. These are the reads section 1b's AST walk cannot resolve —
# per-input blocks keyed by a runtime label, payloads passed to another
# module's helper — so the key must be pinned to a consumer by hand.
# ---------------------------------------------------------------------------

FANIN_STATUS_CONSUMERS: dict[str, set[str]] = {
    # FaninView.sample
    "jasper/control/fanin_view.py": {
        "inputs", "label", "frames_read", "xrun_count",
        "output", "frames_written", "sample_rate", "period_frames",
        "input_buffer_frames", "selected_input",
        "watchdog", "last_progress_age_ms", "pings_skipped",
    },
    # check_fanin_service
    "jasper/cli/doctor/audio_runtime_fanin.py": {
        "output", "pcm", "frames_written", "xrun_count",
        "inputs", "label", "input_buffer_frames",
        "watchdog", "last_progress_age_ms",
    },
}


def test_fanin_status_keys_match_python_consumers():
    emitted = _rust_emitted_json_keys(FANIN_STATE_RS)
    assert emitted, f"no JSON keys extracted from {FANIN_STATE_RS} — extractor broke?"
    problems: list[str] = []
    for consumer_rel, keys in FANIN_STATUS_CONSUMERS.items():
        src = (REPO / consumer_rel).read_text()
        for key in sorted(keys):
            if key not in emitted:
                problems.append(
                    f"{consumer_rel} reads STATUS key {key!r} that "
                    "rust/jasper-fanin/src/state.rs no longer emits"
                )
            if f'"{key}"' not in src and f"'{key}'" not in src:
                problems.append(
                    f"contract pin stale: {consumer_rel} no longer "
                    f"references {key!r} — update this test's pins"
                )
    assert not problems, "\n".join(problems)


# ---------------------------------------------------------------------------
# 1b. STATUS JSON key PATHS — the same seam, with nesting modeled
#
# The flat key-name check above cannot see WHERE a key sits: `/state` read
# outputd's `aec_clock` at the top level while outputd nests it under
# `reference_outputs`, and shipped null fields for months with the flat guard
# green. This half walks each Python consumer's AST for the dotted paths it
# reads out of a STATUS payload and asserts the emitter builds each one at
# that depth. The flat check stays for what the walk cannot resolve — a
# per-input read keyed by a runtime label, a payload handed to another
# module's helper.
# ---------------------------------------------------------------------------

#: Single-argument calls that hand back the same mapping (`_mapping` coerces a
#: non-Mapping to `{}`), and attributes that unwrap an evidence record.
_TRANSPARENT_CALLS = frozenset({"_mapping", "dict"})
_TRANSPARENT_ATTRS = frozenset({"payload"})


def _dotted_name(node: ast.AST) -> str | None:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        base = _dotted_name(node.value)
        return f"{base}.{node.attr}" if base else None
    return None


def _resolve_read(node: ast.AST, env: dict[str, tuple[str, ...]]) -> tuple[str, ...] | None:
    """The `(root, key, key, ...)` an expression reads, or None."""
    if isinstance(node, ast.Name):
        return env.get(node.id, (node.id,))
    if isinstance(node, ast.Attribute):
        if node.attr in _TRANSPARENT_ATTRS:
            return _resolve_read(node.value, env)
        return None
    if isinstance(node, ast.Subscript):
        base = _resolve_read(node.value, env)
        key = node.slice
        if base and isinstance(key, ast.Constant) and isinstance(key.value, str):
            return base + (key.value,)
        return None
    if isinstance(node, ast.BoolOp) and isinstance(node.op, ast.Or):
        return _resolve_read(node.values[0], env)
    if isinstance(node, ast.IfExp):
        return _resolve_read(node.body, env) or _resolve_read(node.orelse, env)
    if isinstance(node, ast.Call):
        name = _dotted_name(node.func)
        if name in _TRANSPARENT_CALLS and node.args:
            return _resolve_read(node.args[0], env)
        if (
            isinstance(node.func, ast.Attribute)
            and node.func.attr == "get"
            and node.args
            and isinstance(node.args[0], ast.Constant)
            and isinstance(node.args[0].value, str)
        ):
            base = _resolve_read(node.func.value, env)
            return base + (node.args[0].value,) if base else None
        # A zero-argument producer: `evidence.outputd_status()`.
        return (name,) if name and not node.args else None
    return None


def _record_reads(node: ast.AST, env: dict, out: set[tuple[str, ...]]) -> None:
    resolved = _resolve_read(node, env)
    if resolved:
        out.add(resolved)
    for child in ast.iter_child_nodes(node):
        _record_reads(child, env, out)


def _walk_reads(node: ast.AST, env: dict, out: set[tuple[str, ...]]) -> None:
    """Collect every resolvable read, tracking `name = <read>` aliases."""
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
        inner = dict(env)
        args = node.args
        for arg in (*args.posonlyargs, *args.args, *args.kwonlyargs):
            inner.pop(arg.arg, None)
        for child in ast.iter_child_nodes(node):
            _walk_reads(child, inner, out)
        return
    if isinstance(node, ast.expr):
        _record_reads(node, env, out)
        return
    if (
        isinstance(node, ast.Assign)
        and len(node.targets) == 1
        and isinstance(node.targets[0], ast.Name)
    ):
        _record_reads(node.value, env, out)
        resolved = _resolve_read(node.value, env)
        name = node.targets[0].id
        if resolved is None:
            env.pop(name, None)
        else:
            env[name] = resolved
        return
    for child in ast.iter_child_nodes(node):
        _walk_reads(child, env, out)


def _python_status_paths(path: Path, roots: dict[str, str]) -> dict[str, set[tuple[str, ...]]]:
    """Dotted paths a consumer reads, grouped by the daemon that emitted them."""
    reads: set[tuple[str, ...]] = set()
    _walk_reads(ast.parse(path.read_text()), {}, reads)
    found: dict[str, set[tuple[str, ...]]] = {}
    for read in reads:
        daemon = roots.get(read[0])
        if daemon and len(read) > 1:
            found.setdefault(daemon, set()).add(read[1:])
    return found


#: consumer file -> where a STATUS payload ENTERS it -> the daemon that sent
#: it. A root is a parameter/local name, or a zero-argument producer call
#: (`evidence.outputd_status()`), whose value is the whole payload.
STATUS_PATH_CONSUMERS: dict[str, dict[str, str]] = {
    # `outputd` here is the raw payload of `_read_local_status(OUTPUTD_SOCKET)`.
    # Its fan-in half is NOT a root: `current["fanin"]` is the AirPlay
    # sampler's normalized model, not what jasper-fanin emitted.
    "jasper/control/audio_health.py": {"outputd": "outputd"},
    "jasper/audio_control/audio_validation_probes.py": {
        "outputd_status": "outputd",
    },
    "jasper/audio_control/audio_validation_readiness.py": {
        "outputd_status": "outputd",
    },
    "jasper/audio_control/audio_validation_hardware_checks.py": {
        "outputd_status": "outputd",
    },
    "jasper/cli/doctor/audio_runtime_fanin.py": {"evidence.fanin_status": "fanin"},
    "jasper/cli/doctor/audio_runtime_outputd.py": {
        "evidence.outputd_status": "outputd",
    },
    "jasper/cli/doctor/audio_runtime_ring.py": {"evidence.fanin_status": "fanin"},
    "jasper/cli/doctor/aec.py": {
        "evidence.outputd_status": "outputd",
        "outputd_status": "outputd",
    },
    # doctor/usbsink.py is NOT a root: it reads the usbsink lane through
    # `fanin.status`'s projections, which is where the `inputs` nesting is
    # spelled and pinned.
    "jasper/fanin/status.py": {"fanin_status": "fanin"},
    # doctor/grouping.py only FORWARDS `evidence.outputd_status().payload`;
    # the keys are read here, under the parameter it forwards into.
    "jasper/multiroom/state.py": {"local_outputd_status": "outputd"},
}

STATUS_RS = {"outputd": OUTPUTD_STATE_RS, "fanin": FANIN_STATE_RS}

#: (consumer, dotted path) -> why a read of a path no daemon emits stands.
#: Each entry fails once it stops being read, or once the daemon starts
#: emitting the path — remove it then.
STATUS_PATH_EXCEPTIONS: dict[tuple[str, str], str] = {
    # outputd emits `dac.pcm` but never `dac.card`; `_dac_details` falls
    # through to JASPER_AUDIO_DAC_CARD, so the read is dead rather than
    # broken. REMOVAL CONDITION: goes when the dead read goes.
    ("jasper/audio_control/audio_validation_probes.py", "dac.card"): "always-None read; env fallback owns the value",
}


def test_python_status_reads_match_the_rust_emitters_nesting():
    problems: list[str] = []
    for consumer_rel, roots in STATUS_PATH_CONSUMERS.items():
        src = (REPO / consumer_rel).read_text()
        for root in roots:
            if root not in src:
                problems.append(
                    f"contract pin stale: {consumer_rel} no longer names the "
                    f"STATUS payload {root!r} — update this test's roots"
                )
        found = _python_status_paths(REPO / consumer_rel, roots)
        if not found:
            problems.append(
                f"contract pin stale: no STATUS path resolves in "
                f"{consumer_rel} — its reads moved, or the roots did"
            )
        for daemon, paths in sorted(found.items()):
            tree = _status_key_tree(STATUS_RS[daemon])
            # The one way this guard passes vacuously: an OPAQUE at the root
            # accepts every path under it.
            assert OPAQUE not in tree, f"{daemon} emitter tree — extractor broke?"
            for path in sorted(paths):
                dotted = ".".join(path)
                if _emits_path(tree, path):
                    continue
                if (consumer_rel, dotted) in STATUS_PATH_EXCEPTIONS:
                    continue
                problems.append(
                    f"{consumer_rel} reads STATUS path {dotted!r} that "
                    f"{STATUS_RS[daemon].relative_to(REPO)} does not emit at "
                    f"that depth — a silently null field"
                )
    assert not problems, "\n".join(problems)


def test_status_path_exceptions_stay_accurate():
    for (consumer_rel, dotted), reason in STATUS_PATH_EXCEPTIONS.items():
        roots = STATUS_PATH_CONSUMERS[consumer_rel]
        found = _python_status_paths(REPO / consumer_rel, roots)
        path = tuple(dotted.split("."))
        daemons = [d for d, paths in found.items() if path in paths]
        assert daemons, (
            f"exception ({consumer_rel}, {dotted}) ({reason}) is no longer "
            f"read — dead entry; remove it."
        )
        for daemon in daemons:
            assert not _emits_path(_status_key_tree(STATUS_RS[daemon]), path), (
                f"exception ({consumer_rel}, {dotted}) ({reason}) IS emitted "
                f"now — the contract is live; remove the exception."
            )


def test_aec_init_reads_the_chip_ref_sample_ring_outputd_publishes():
    """The chip-ref writer's per-write observation ring (#2253)."""
    writes = _reference_writes({
        RECENT_WRITES_KEY: [
            {
                "frames_written": 128, "snd_pcm_delay_frames": 400,
                "reference_sequence": None, "age_ms": 12,
            },
            {
                "frames_written": 256, "snd_pcm_delay_frames": 401,
                "reference_sequence": 1, "age_ms": 4,
            },
        ],
    })
    assert [write.frames for write in writes] == [128, 256]
    assert [write.delay for write in writes] == [400, 401]
    assert [write.sequence for write in writes] == [None, 1]
    assert [write.age_ms for write in writes] == [12, 4]

    capacity = re.search(
        r"pub const CHIP_REF_RECENT_WRITES: usize = (\d+);",
        OUTPUTD_STATE_RS.read_text(),
    )
    fixture = re.search(
        r"^RING_CAPACITY = (\d+)$",
        (REPO / "tests" / "test_aec_init.py").read_text(),
        re.MULTILINE,
    )
    assert capacity and fixture
    assert capacity.group(1) == fixture.group(1)



#: The head of fan-in's one-line control dispatch, and the catch-all arm that
#: closes it. Extraction is bounded to that block — same idiom as
#: ``tests/test_dac_profiles.py::_rust_env_match_literals`` — so a verb-shaped
#: match arm or ``starts_with`` anywhere else in state.rs, its own
#: ``#[cfg(test)]`` module included, cannot enter the dispatch vocabulary.
_FANIN_DISPATCH_ANCHOR = "fn response_for_command(&self, command: &str) -> String {"
_FANIN_DISPATCH_END = "other =>"

#: fan-in's dispatch arms, in both spellings its match uses: an exact-match arm
#: (``"STATUS" =>``) and a prefix arm (``cmd.starts_with("SELECT ")``).
_FANIN_VERB_RE = re.compile(
    r'^\s*"([A-Z_]+)" =>|starts_with\("([A-Z_]+) "\)', re.MULTILINE,
)


def _fanin_dispatch_verbs() -> set[str]:
    """The verb vocabulary fan-in's control dispatch actually handles."""
    source = FANIN_STATE_RS.read_text()
    assert _FANIN_DISPATCH_ANCHOR in source, (
        f"could not locate the control dispatch match in {FANIN_STATE_RS} — if it "
        "was reshaped, update this parser; do not delete the contract it feeds"
    )
    block = source.split(_FANIN_DISPATCH_ANCHOR, 1)[1].split(_FANIN_DISPATCH_END, 1)[0]
    verbs = {exact or prefixed for exact, prefixed in _FANIN_VERB_RE.findall(block)}
    assert "STATUS" in verbs, (
        f"no control verbs extracted from {FANIN_STATE_RS} — extractor broke?"
    )
    return verbs


async def test_fanin_control_command_vocabulary_matches_mux(monkeypatch, tmp_path):
    """Every verb mux puts on fan-in's control UDS is one fan-in dispatches,
    and every one of them goes to the socket mux is configured with.
    """
    override = "/tmp/override.sock"
    sent: list[tuple[str, str]] = []

    async def record(command: str, **kwargs) -> dict:
        sent.append((command, kwargs["socket_path"]))
        return {}

    monkeypatch.setattr(mux_module, "fanin_command", record)
    monkeypatch.setattr(mux_module, "FANIN_CONTROL_SOCKET", override)
    m = mux_module.Mux(librespot_state_path=str(tmp_path / "librespot.state.env"))

    await m._fanin_select(mux_module.Source.AIRPLAY, reason="test")
    await m._fanin_select_label("correction", reason="test")
    await m._fanin_none(reason="test")
    await m._fanin_lane_mute("usbsink", True)
    await m._fanin_lane_mute("usbsink", False)

    verbs = {command.split(" ", 1)[0] for command, _ in sent}
    # The fan-in half of `jasper.platform.wire`, verb-only: that module owns
    # these spellings now, so the expected set is read from it rather than
    # restated as literals (test_formatter_bytes_match_the_literal_they_replaced pins their bytes).
    assert verbs == {
        wire.FANIN_NONE,
        wire.fanin_select("label").split(" ", 1)[0],
        wire.fanin_lane_mute("label", muted=True).split(" ", 1)[0],
        wire.fanin_lane_mute("label", muted=False).split(" ", 1)[0],
    }
    assert verbs <= _fanin_dispatch_verbs(), (
        f"mux sends {sorted(verbs - _fanin_dispatch_verbs())} that "
        f"{FANIN_STATE_RS.relative_to(REPO)} does not dispatch"
    )
    assert {socket_path for _, socket_path in sent} == {override}


def test_control_socket_paths_agree_across_processes(monkeypatch):
    """fan-in's control socket path is a hardcoded Rust constant (its
    config.rs reads no env override), outputd's unit pins the env explicitly,
    and mux's is hardcoded on both sides — fan-in's source-notify thread spells
    it in Rust, so it is pinned against the Python constant here.
    """
    from jasper import mux
    from jasper.cli.doctor import audio_runtime_fanin, audio_runtime_outputd
    from jasper.control import grouping_supervisor
    from jasper.fanin import status as fanin_status
    from jasper.peering.config import PEERING_UDS_PATH
    from jasper.platform import status_socket, uds

    from .doctor_test_support import _fresh_cfg

    fanin_sock = "/run/jasper-fanin/control.sock"
    outputd_sock = "/run/jasper-outputd/control.sock"
    mux_sock = "/run/jasper-mux/control.sock"

    assert f'"{fanin_sock}"' in FANIN_CONFIG_RS.read_text()
    assert f'"{mux_sock}"' in FANIN_MAIN_RS.read_text()
    unit = (REPO / "deploy" / "systemd" / "jasper-outputd.service").read_text()
    assert f'Environment="JASPER_OUTPUTD_CONTROL_SOCKET={outputd_sock}"' in unit

    assert {
        status_socket.FANIN_STATUS_SOCKET,
        fanin_status.FANIN_STATUS_SOCKET,
        audio_runtime_fanin.FANIN_STATUS_SOCKET,
    } == {fanin_sock}
    assert {
        status_socket.OUTPUTD_STATUS_SOCKET,
        grouping_supervisor.OUTPUTD_CONTROL_SOCKET,
        audio_runtime_outputd.OUTPUTD_STATUS_SOCKET,
    } == {outputd_sock}
    assert {
        status_socket.MUX_CONTROL_SOCKET_PATH,
        mux.MUX_CONTROL_SOCKET_PATH,
        uds.MUX_CONTROL_SOCKET_PATH,
    } == {mux_sock}

    # voice connects where jasper-control's peering daemon binds.
    monkeypatch.delenv("JASPER_PEERING_UDS", raising=False)
    cfg = _fresh_cfg(monkeypatch, GEMINI_API_KEY="AIzaSyTest")
    assert cfg.peering_uds_socket == PEERING_UDS_PATH

    control_unit = (REPO / "deploy/systemd/jasper-control.service").read_text()
    voice_unit = (REPO / "deploy/systemd/jasper-voice.service").read_text()
    assert "User=jasper-control" in control_unit
    assert "Group=jasper" in control_unit
    assert "RuntimeDirectory=jasper-control" in control_unit
    assert "RuntimeDirectoryMode=0750" in control_unit
    assert "Group=jasper" in voice_unit


async def test_state_aggregate_probes_both_daemon_control_sockets(
    monkeypatch, tmp_path,
):
    """`/state` reaches both daemons over the paths their units bind, and
    forks nothing to do it (ADR-0233 rule 2).
    """
    from jasper.control import state_aggregate

    probed: list[str] = []

    async def record_status(path, *_args, **_kwargs):
        probed.append(path)
        return None

    async def no_status(*_args, **_kwargs):
        return None

    spawned: list[tuple] = []

    def record_spawn(*args, **_kwargs):
        spawned.append(args)
        raise AssertionError("/state must not spawn a process per request")

    monkeypatch.setattr(subprocess, "run", record_spawn)
    monkeypatch.setattr(subprocess, "Popen", record_spawn)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", record_spawn)
    monkeypatch.setattr(asyncio, "create_subprocess_shell", record_spawn)
    monkeypatch.setenv("JASPER_VOLUME_STATE_PATH", str(tmp_path / "volume.json"))
    monkeypatch.setenv("JASPER_LIBRESPOT_STATE", str(tmp_path / "spotify.env"))
    await state_aggregate.get_state(
        camilla_host="127.0.0.1",
        camilla_port=1234,
        voice_socket_path=str(tmp_path / "voice.sock"),
        voice_socket_command=no_status,
        mux_socket_command=no_status,
        local_status_json=record_status,
    )

    assert "/run/jasper-fanin/control.sock" in probed
    assert "/run/jasper-outputd/control.sock" in probed
    assert spawned == []


# ---------------------------------------------------------------------------
# `/state`'s own key set (ADR-0270).
#
# jasper-doctor parses this payload by key, and every reader of it is
# fail-soft: a key that moved a level down serves null on every real speaker
# and throws nowhere (outputd's `aec_clock`, read one nesting level too high,
# did exactly that). So the sets are written out here rather than derived from
# the producer. `schema_version` is what a consumer pins against — bump it in
# `state_aggregate` when a set changes.
#
# Scope: the whole wire set — the aggregate builds every key `/state` serves.
# `tests/test_control_server_system.py` pins an HTTP response against this same
# set, so a key attached anywhere else is caught rather than shipped unpinned.
# ---------------------------------------------------------------------------

#: Fed to the aggregate as the daemons' STATUS bodies. The blocks below must
#: publish each body flat and verbatim — nesting or wrapping one is the bug
#: this pins.
_FAKE_FANIN_STATUS = {"inputs": {}, "pings_skipped": 0}
_FAKE_OUTPUTD_STATUS = {"dac": {"aec_clock": {"offset_ppm": 0.0}}, "xruns": 0}

_STATE_KEY_SETS: dict[tuple[str, ...], set[str]] = {
    (): {
        "schema_version", "ts", "voice", "cues", "fanin", "outputd",
        "source_selection", "audio", "audio_health", "active_source",
        "resilience", "measurement", "debug",
    },
    ("fanin",): set(_FAKE_FANIN_STATUS),
    ("outputd",): set(_FAKE_OUTPUTD_STATUS),
    # The three supervisors that live only in this process's memory. Every
    # other resilience fact is read from its own module (ADR-0270).
    ("resilience",): {"shairport", "grouping_supervisor", "system_supervisor"},
}


async def _state_payload(monkeypatch, tmp_path, **overrides):
    """The real aggregate over stub daemon bodies."""
    from jasper.control import state_aggregate

    async def no_status(*_args, **_kwargs):
        return None

    async def daemon_status(path, *_args, **_kwargs):
        if path.endswith("jasper-fanin/control.sock"):
            return dict(_FAKE_FANIN_STATUS)
        return dict(_FAKE_OUTPUTD_STATUS)

    monkeypatch.setenv("JASPER_VOLUME_STATE_PATH", str(tmp_path / "volume.json"))
    monkeypatch.setenv("JASPER_LIBRESPOT_STATE", str(tmp_path / "spotify.env"))
    return await state_aggregate.get_state(**{
        "camilla_host": "127.0.0.1",
        "camilla_port": 1234,
        "voice_socket_path": str(tmp_path / "voice.sock"),
        "voice_socket_command": no_status,
        "mux_socket_command": no_status,
        "local_status_json": daemon_status,
        **overrides,
    })


@pytest.mark.parametrize(
    "path", sorted(_STATE_KEY_SETS),
    ids=lambda path: ".".join(path) or "top_level",
)
async def test_state_payload_key_set_is_pinned(path, monkeypatch, tmp_path):
    payload = await _state_payload(monkeypatch, tmp_path)
    block = payload
    for key in path:
        block = block[key]
    assert set(block) == _STATE_KEY_SETS[path]


async def test_state_carries_its_schema_version(monkeypatch, tmp_path):
    payload = await _state_payload(monkeypatch, tmp_path)
    assert payload["schema_version"] == 6


async def test_state_opens_no_secret_compartment(monkeypatch, tmp_path):
    """No /state section reads a secrets compartment (ADR-0270)."""
    import builtins
    from pathlib import Path

    from jasper.voice import provider_state

    monkeypatch.setattr(
        provider_state, "read_active_provider_state",
        lambda *a, **k: provider_state.ActiveProviderState(
            provider="openai", status="configured",
            path="/var/lib/jasper/voice_provider.env",
        ),
    )

    opened: list[str] = []
    real_open, real_read_text = builtins.open, Path.read_text
    monkeypatch.setattr(
        builtins, "open",
        lambda f, *a, **k: (opened.append(str(f)), real_open(f, *a, **k))[1],
    )
    monkeypatch.setattr(
        Path, "read_text",
        lambda self, *a, **k: (
            opened.append(str(self)), real_read_text(self, *a, **k)
        )[1],
    )

    await _state_payload(monkeypatch, tmp_path)

    assert [p for p in opened if "secrets" in p] == []


# ---------------------------------------------------------------------------
# 3. /system/snapshot payload — jasper-control vs the dashboard ES module
#
# The /system/ dashboard polls data.json (proxied to jasper-control's
# /system/snapshot). renderSection() is fail-soft: a renamed payload key
# silently blanks a section. Every name the ES modules read is checked against
# the payload the real builder/sampler/composer returns.
# ---------------------------------------------------------------------------

_SYSTEM_STATUS_JS_DIR = REPO / "deploy" / "assets" / "system-status" / "js"


def _system_status_js_text() -> str:
    return "\n".join(
        p.read_text() for p in sorted(_SYSTEM_STATUS_JS_DIR.glob("*.js"))
    )


def _payload_key_names(payload: object) -> set[str]:
    """Every key name a JSON-shaped payload carries, at any nesting depth."""
    names: set[str] = set()
    if isinstance(payload, dict):
        for name, child in payload.items():
            names.add(name)
            names |= _payload_key_names(child)
    elif isinstance(payload, list):
        for item in payload:
            names |= _payload_key_names(item)
    return names


def _system_snapshot_payload() -> dict:
    """Run the real /system/snapshot builder with its samplers absent."""
    from jasper.control.handlers.system import SystemRoutes

    class _Probe(SystemRoutes):
        def __init__(self) -> None:
            self._sampler = None
            self._audio_health_sampler = None
            self._ha_status_cache = type(
                "_HaCache", (), {"snapshot": staticmethod(dict)},
            )
            self._install_profile = staticmethod(lambda: "full")
            self.payload: dict = {}

        def _send_json(self, payload, **_status) -> None:
            self.payload = payload

    probe = _Probe()
    probe._get_system_snapshot()
    return probe.payload


def test_dashboard_snapshot_top_level_keys_exist_in_server_payload():
    js = _system_status_js_text()
    snap_keys = set(re.findall(r"\bsnap\.([a-z_0-9]+)\b", js))
    assert snap_keys, "no snap.* reads found in system-status JS — extractor broke?"
    payload = _system_snapshot_payload()
    problems = [
        f"dashboard JS reads snap.{key} but /system/snapshot builds no {key!r} "
        f"key — that card goes silently blank"
        for key in sorted(snap_keys)
        if key not in payload
    ]
    assert not problems, "\n".join(problems)


# Metric names the vitals / network / software cards read from
# snap.metrics.current (vitalsCards / networkList / softwareList in
# sections.js + views.js).
DASHBOARD_METRICS_CURRENT_KEYS = {
    "mem_total_mb", "temp_c", "throttled_now", "throttled_history",
    "fan_present", "fan_rpm", "fan_pwm", "disk_used_pct", "disk_total_gb",
    "uptime_sec", "net_rx_bytes", "net_tx_bytes", "per_core_cpu_pct",
}


def test_dashboard_metrics_current_keys_exist_in_sampler():
    from jasper.control.system_metrics import SystemSampler

    js = _system_status_js_text()
    current = SystemSampler().snapshot()["current"]
    problems: list[str] = []
    for key in sorted(DASHBOARD_METRICS_CURRENT_KEYS):
        if key not in current:
            problems.append(
                f"dashboard reads metrics.current.{key} but the system sampler "
                f"snapshot produces no {key!r}"
            )
        if f"cur.{key}" not in js:
            problems.append(
                f"contract pin stale: system-status JS no longer reads "
                f"cur.{key} — update this test's pins"
            )
    assert not problems, "\n".join(problems)


# audio-view.js / audio-sections.js render only this normalized presentation
# model; raw AirPlay counters stay a compatibility/technical surface.
DASHBOARD_AUDIO_HEALTH_KEYS = {
    "schema_version", "sampled_at", "overall", "signal_path", "latency",
    "sources", "issues", "technical", "status", "headline", "detail",
    "active_source", "since", "applicable", "kind",
    "runtime", "state", "started_at", "last_seen_at", "recovered_at",
    "current_stream", "current_incident", "recent_incidents", "media",
    "processing", "output", "signal", "session", "summary", "details",
    "id", "key", "severity", "title", "source_id", "duration_seconds",
    "duration_label", "count", "recurrence", "impact", "observed",
    "likely_area", "evidence", "first_at", "last_at", "window_seconds",
    "interruptions", "latency_events", "sync_events", "degraded_seconds",
    "last_incident_at",
}
_HEALTH_SAMPLED_AT = 1000.0


def test_dashboard_audio_health_keys_exist_in_normalized_sampler():
    """Every name the Audio view reads must survive producer → payload."""
    from jasper.control.audio_health import compose_audio_health
    from jasper.control.audio_incidents import IssueTracker, SessionRollup, issue_row

    # An active USB source with one recurring, recovered incident — the one box
    # shape that reaches every optional block of the composed contract.
    candidate = issue_row(
        "audio.dropout", scope="source", source_id="usbsink",
        impact="continuity", severity="warn", title="Playback interrupted",
        detail="The stream stopped briefly.",
    )
    tracker = IssueTracker()
    tracker.update([candidate], _HEALTH_SAMPLED_AT - 300.0)
    tracker.update([candidate], _HEALTH_SAMPLED_AT - 295.0)
    tracker.update([], _HEALTH_SAMPLED_AT - 290.0)
    tracker.update([candidate], _HEALTH_SAMPLED_AT - 10.0)
    rollup = SessionRollup()
    rollup.reset("usbsink", _HEALTH_SAMPLED_AT - 300.0)
    rollup.observe_state([candidate], _HEALTH_SAMPLED_AT - 300.0)

    health = compose_audio_health(
        airplay={
            "current": {
                "fanin": {
                    "selected_input": "usbsink",
                    "inputs": {"usbsink": {"rms_dbfs": -20.0}},
                },
                "camilla": {"capture_rate": 48000},
            },
        },
        outputd={"backend": "alsa", "dac": {"sample_rate": 48000}},
        route={"fixed_sample_rate": 48000},
        issues=tracker.snapshot(),
        sampled_at=_HEALTH_SAMPLED_AT,
        session=rollup.snapshot(_HEALTH_SAMPLED_AT),
        mux_status={"sources": {"usbsink": {"playing": True}}},
    )
    missing = sorted(DASHBOARD_AUDIO_HEALTH_KEYS - _payload_key_names(health))
    assert not missing, (
        "dashboard Audio view reads keys the composed audio-health snapshot "
        f"does not build: {missing}"
    )


# The transport-park card (sections.js transportParkCard) reads NESTED names,
# which the top-level `snap.*` sweep above cannot see. Each entry is the JS
# access spelling -> the payload key it must find, so a rename on either side
# fails here instead of silently blanking the one surface a browser can learn
# about a park from.
DASHBOARD_TRANSPORT_PARK_READS = {
    "park.status": "status",
    "park.parks": "parks",
    "park.converge_refused": "converge_refused",
    "park.error": "error",
    "entry.park_class": "park_class",
    "entry.issue": "issue",
    "entry.remedy": "remedy",
    "entry.detail": "detail",
}


#: A complete `<object>.<property>` access, bounded on both ends. Whole
#: tokens rather than a substring scan, because `park.converge_refused` is
#: CONTAINED IN `park.converge_refused_text` — containment would wave an
#: appending rename straight through the pin it exists to hold.
_JS_PROPERTY_ACCESS = re.compile(r"\b([A-Za-z_$][\w$]*\.[A-Za-z_$][\w$]*)(?![\w$])")


def _js_property_accesses(js: str) -> set[str]:
    return set(_JS_PROPERTY_ACCESS.findall(js))


def test_dashboard_transport_park_keys_exist_in_park_snapshot():
    """Every name the park card reads must survive the park reader → payload."""
    from jasper.control import transport_eligibility

    js = _js_property_accesses(_system_status_js_text())
    names = _payload_key_names(transport_eligibility.snapshot(env={}))
    # The unavailable branch: an object `_assess` cannot classify.
    names |= _payload_key_names(
        transport_eligibility.snapshot(topology=object(), env={})
    )
    names |= _payload_key_names(
        transport_eligibility.TransportPark(
            park_class="a_shape", issue="#1", remedy="run this", detail="why",
        ).to_dict()
    )

    problems: list[str] = []
    for spelling, key in sorted(DASHBOARD_TRANSPORT_PARK_READS.items()):
        if spelling not in js:
            problems.append(
                f"contract pin stale: system-status JS no longer reads "
                f"{spelling} — update this test's pins"
            )
        if key not in names:
            problems.append(
                f"the park card reads {spelling} but transport_eligibility.snapshot() "
                f"builds no {key!r} key — that row goes silently blank"
            )
    assert not problems, "\n".join(problems)


TTS_PROTOCOL_RS = REPO / "rust" / "jasper-tts-protocol" / "src" / "lib.rs"
VOICE_CONTROL_SOCKET_PY = REPO / "jasper" / "voice" / "control_socket.py"

_CONTEXT = EffectiveVolumeContext(
    canonical_db=-18.25,
    downstream_db=-6.5,
    tts_envelope_lufs=-21.0,
    muted=True,
    stamp_boot_ns=1234567890123,
)


@pytest.mark.parametrize("command, expected", [
    # jasper-fanin control socket (mux's source gate).
    (wire.STATUS, "STATUS"),
    (wire.FANIN_NONE, "NONE"),
    (wire.fanin_select("spotify"), "SELECT spotify"),
    (wire.fanin_lane_mute("usbsink", muted=True), "MUTE usbsink"),
    (wire.fanin_lane_mute("usbsink", muted=False), "UNMUTE usbsink"),
    # jasper-mux control socket.
    (wire.MUX_AUTO, "AUTO"),
    (wire.mux_select("airplay"), "SELECT airplay"),
    (wire.mux_preempt("airplay"), "PREEMPT airplay"),
    (wire.mux_test_select("correction", "doctor"), "TEST_SELECT correction doctor"),
    (wire.mux_test_release("doctor"), "TEST_RELEASE doctor"),
    # TTS playout socket.
    (wire.TTS_CLOSE, "CLOSE"),
    (wire.TTS_FLUSH_SYNC, "FLUSH_SYNC"),
    (wire.TTS_SEGMENT_END, "SEGMENT_END"),
    (wire.TTS_CONTENT_METER_PAUSE, "CONTENT_METER_PAUSE"),
    (wire.TTS_CONTENT_METER_RESUME, "CONTENT_METER_RESUME"),
    (wire.tts_program_duck(True), "PROGRAM_DUCK_ON"),
    (wire.tts_program_duck(False), "PROGRAM_DUCK_OFF"),
    (wire.tts_audio(1920), "AUDIO32 1920"),
    (wire.tts_segment_start("speech", "item-7", None), "SEGMENT_START speech item-7"),
    (
        wire.tts_segment_start("speech", "item-7", ("openai", "gpt", "cedar")),
        "SEGMENT_START speech item-7 openai gpt cedar",
    ),
    (
        wire.tts_volume_context(_CONTEXT),
        "VOLUME_CONTEXT -18.250 -6.500 -21.000 1 1234567890123",
    ),
    (
        wire.tts_prepare_assistant(
            provider="openai", model="gpt", voice="cedar",
            tts_envelope_lufs=-21.0,
        ),
        "PREPARE_ASSISTANT openai gpt cedar -21.00",
    ),
    (
        wire.tts_prepare_assistant(
            provider="openai", model="gpt", voice="cedar",
            tts_envelope_lufs=-21.0, volume_context=_CONTEXT,
        ),
        "PREPARE_ASSISTANT openai gpt cedar -21.00 "
        "-18.250 -6.500 -21.000 1 1234567890123",
    ),
    # jasper-voice control socket (external IPC into the wake loop).
    (wire.STATUS, "STATUS"),
    (wire.voice_start(), "START"),
    (wire.voice_start("airplay"), "START airplay"),
    (wire.VOICE_END, "END"),
    (wire.voice_cue_play("doorbell"), "CUE_PLAY doorbell"),
    (wire.voice_mic_mute(True), "MUTE"),
    (wire.voice_mic_mute(False), "UNMUTE"),
    (wire.VOICE_MEASURE_PAUSE, "MEASURE_PAUSE"),
    (wire.VOICE_MEASURE_RESUME, "MEASURE_RESUME"),
])
def test_formatter_bytes_match_the_literal_they_replaced(command, expected):
    assert command == expected
    assert wire.encode(command) == (expected + "\n").encode("ascii")


def test_unmuted_volume_context_carries_the_zero_token():
    unmuted = EffectiveVolumeContext(
        canonical_db=0.0, downstream_db=0.0, tts_envelope_lufs=0.0,
        muted=False, stamp_boot_ns=0,
    )
    assert wire.tts_volume_context(unmuted) == "VOLUME_CONTEXT 0.000 0.000 0.000 0 0"


@pytest.mark.parametrize("command, reader", [
    (wire.STATUS, FANIN_STATE_RS),
    (wire.FANIN_NONE, FANIN_STATE_RS),
    (wire.fanin_select("x"), FANIN_STATE_RS),
    (wire.fanin_lane_mute("x", muted=True), FANIN_STATE_RS),
    (wire.fanin_lane_mute("x", muted=False), FANIN_STATE_RS),
    (wire.TTS_CLOSE, TTS_PROTOCOL_RS),
    (wire.TTS_FLUSH_SYNC, TTS_PROTOCOL_RS),
    (wire.TTS_SEGMENT_END, TTS_PROTOCOL_RS),
    (wire.TTS_CONTENT_METER_PAUSE, TTS_PROTOCOL_RS),
    (wire.TTS_CONTENT_METER_RESUME, TTS_PROTOCOL_RS),
    (wire.tts_program_duck(True), TTS_PROTOCOL_RS),
    (wire.tts_program_duck(False), TTS_PROTOCOL_RS),
    (wire.tts_audio(0), TTS_PROTOCOL_RS),
    (wire.tts_segment_start("k", "i", None), TTS_PROTOCOL_RS),
    (wire.tts_volume_context(_CONTEXT), TTS_PROTOCOL_RS),
    (
        wire.tts_prepare_assistant(
            provider="p", model="m", voice="v", tts_envelope_lufs=0.0,
        ),
        TTS_PROTOCOL_RS,
    ),
    (wire.STATUS, _CONTROL_VERBS),
    (wire.MUX_AUTO, _CONTROL_VERBS),
    (wire.mux_select("x"), _CONTROL_VERBS),
    (wire.mux_preempt("x"), _CONTROL_VERBS),
    (wire.mux_test_select("l", "o"), _CONTROL_VERBS),
    (wire.mux_test_release("o"), _CONTROL_VERBS),
    (wire.STATUS, VOICE_CONTROL_SOCKET_PY),
    (wire.voice_start(), VOICE_CONTROL_SOCKET_PY),
    (wire.voice_start("airplay"), VOICE_CONTROL_SOCKET_PY),
    (wire.VOICE_END, VOICE_CONTROL_SOCKET_PY),
    (wire.voice_cue_play("doorbell"), VOICE_CONTROL_SOCKET_PY),
    (wire.voice_mic_mute(True), VOICE_CONTROL_SOCKET_PY),
    (wire.voice_mic_mute(False), VOICE_CONTROL_SOCKET_PY),
    (wire.VOICE_MEASURE_PAUSE, VOICE_CONTROL_SOCKET_PY),
    (wire.VOICE_MEASURE_RESUME, VOICE_CONTROL_SOCKET_PY),
])
def test_every_verb_is_still_handled_by_its_reader(command, reader):
    verb = command.split(" ", 1)[0]
    if reader is _CONTROL_VERBS:
        assert verb in reader
        return
    handled = re.search(rf'"{re.escape(verb)}[" ]', reader.read_text())
    assert handled, f"{reader.name} no longer handles {verb}"
