# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import re
from pathlib import Path

import pytest

from jasper.dsp_control.fanin_coupling import (
    DEFAULT_FANIN_RING_PATH,
    DEFAULT_FANIN_RING_SLOTS,
    RING_A_CHANNELS,
    RING_PATH_ENV_VAR,
    RING_SLOTS_ENV_VAR,
    RING_SLOTS_MAX,
    RING_SLOTS_MIN,
    resolve_ring_slots,
)
from jasper.playback_state.music_sources import MUSIC_SOURCE_SPECS, SOURCE_TO_FANIN_LABEL
from jasper.dsp_control.ring_conf import RING_CONF_DEFAULT_CHANNELS
from tests.ring_abi import ring_abi

_REPO_ROOT = Path(__file__).resolve().parent.parent
_FANIN_CONFIG_RS = _REPO_ROOT / "rust" / "jasper-fanin" / "src" / "config.rs"
_FANIN_MIXER_RS = _REPO_ROOT / "rust" / "jasper-fanin" / "src" / "mixer.rs"
# The mixer module's own body, across the files it is split into; the guards
# below are about that body, not about one path.
_FANIN_MIXER_MODULE_RS = (
    _FANIN_MIXER_RS,
    _REPO_ROOT / "rust" / "jasper-fanin" / "src" / "mixer" / "dsp.rs",
    _REPO_ROOT / "rust" / "jasper-fanin" / "src" / "mixer" / "pcm_open.rs",
    _REPO_ROOT / "rust" / "jasper-fanin" / "src" / "mixer" / "ring_output.rs",
)
_OUTPUTD_TYPES_RS = _REPO_ROOT / "rust" / "jasper-outputd" / "src" / "types.rs"
_RING_IOPLUG_C = _REPO_ROOT / "c" / "jts-ring-ioplug" / "pcm_jts_ring.c"


def _config_rs_text() -> str:
    if not _FANIN_CONFIG_RS.exists():
        pytest.skip(f"rust source not present: {_FANIN_CONFIG_RS}")
    return _FANIN_CONFIG_RS.read_text(encoding="utf-8")


def _mixer_module_rs_texts() -> dict[str, str]:
    for path in _FANIN_MIXER_MODULE_RS:
        if not path.exists():
            pytest.skip(f"rust source not present: {path}")
    src = _REPO_ROOT / "rust" / "jasper-fanin" / "src"
    return {
        str(path.relative_to(src)): path.read_text(encoding="utf-8")
        for path in _FANIN_MIXER_MODULE_RS
    }


def _mixer_rs_text() -> str:
    return "\n".join(_mixer_module_rs_texts().values())


def _source_text(path: Path) -> str:
    if not path.exists():
        pytest.skip(f"source not present: {path}")
    return path.read_text(encoding="utf-8")


def _call_sites(fn: str, code: str) -> int:
    return len(re.findall(rf"(?<!\w){re.escape(fn)}\(", code))


def test_shm_ring_env_var_names_and_defaults_agree():
    # The Rust daemon resolves the ring path + slot count from the SAME env var
    # names, with the SAME defaults, that Python fanin_coupling exposes — the
    # n_slots <-> JASPER_FANIN_RING_SLOTS pairing is the drift axis.
    text = _config_rs_text()
    assert f'"{RING_PATH_ENV_VAR}"' in text, (
        f"Rust must read the ring path from {RING_PATH_ENV_VAR}"
    )
    assert f'"{RING_SLOTS_ENV_VAR}"' in text, (
        f"Rust must read the ring slots from {RING_SLOTS_ENV_VAR}"
    )
    assert f'"{DEFAULT_FANIN_RING_PATH}"' in text, (
        f"Rust must default the ring path to {DEFAULT_FANIN_RING_PATH}"
    )
    # The default slot count is a bare integer literal in the env_u32 fallback.
    assert f'"{RING_SLOTS_ENV_VAR}", {DEFAULT_FANIN_RING_SLOTS}' in text, (
        f"Rust must default JASPER_FANIN_RING_SLOTS to {DEFAULT_FANIN_RING_SLOTS}"
    )


_CHANNEL_DECLARATIONS = (
    (
        "rust/jasper-fanin/src/mixer.rs (CHANNELS)",
        _FANIN_MIXER_RS,
        r"^pub const CHANNELS:\s*u32\s*=\s*(\d+);",
    ),
    (
        "rust/jasper-outputd/src/types.rs (CHANNELS)",
        _OUTPUTD_TYPES_RS,
        r"^pub const CHANNELS:\s*u16\s*=\s*(\d+);",
    ),
    (
        "c/jts-ring-ioplug/pcm_jts_ring.c (JTS_RING_DEFAULT_CHANNELS)",
        _RING_IOPLUG_C,
        r"^#define\s+JTS_RING_DEFAULT_CHANNELS\s+(\d+)",
    ),
)


def test_stereo_program_channel_count_agrees_across_python_rust_and_c():
    """The stereo program's WIDTH is declared five times and was pinned nowhere."""
    assert RING_A_CHANNELS == RING_CONF_DEFAULT_CHANNELS, (
        "the two Python spellings of the stereo width disagree: "
        f"jasper.dsp_control.fanin_coupling.RING_A_CHANNELS={RING_A_CHANNELS}, "
        f"jasper.dsp_control.ring_conf.RING_CONF_DEFAULT_CHANNELS={RING_CONF_DEFAULT_CHANNELS}"
    )
    for label, path, pattern in _CHANNEL_DECLARATIONS:
        found = re.findall(pattern, _source_text(path), re.MULTILINE)
        assert len(found) == 1, (
            f"expected exactly one channel-count declaration in {label}, found "
            f"{len(found)} — this pin would silently guard only the first. "
            "Narrow the pattern or pin each site."
        )
        assert int(found[0]) == RING_A_CHANNELS, (
            f"stereo program width drifted: {label} declares {found[0]}, Python's "
            f"RING_A_CHANNELS declares {RING_A_CHANNELS}. Change every site in the "
            "same commit — the ring header's channel count is compared field by "
            "field on attach, so a mismatch surfaces as a failed ioplug attach "
            "on-Pi, not here."
        )


def test_shm_ring_slots_out_of_range_fails_loud_on_both_sides():

    assert resolve_ring_slots(None) == DEFAULT_FANIN_RING_SLOTS
    assert resolve_ring_slots(str(RING_SLOTS_MIN)) == RING_SLOTS_MIN
    assert resolve_ring_slots(str(RING_SLOTS_MAX)) == RING_SLOTS_MAX
    for bad in (RING_SLOTS_MAX + 1, RING_SLOTS_MIN - 1, 0, 100):
        with pytest.raises(ValueError):
            resolve_ring_slots(str(bad))

    text = _config_rs_text()
    assert ring_abi()["min_n_slots"] == RING_SLOTS_MIN, (
        "jasper_ring::MIN_N_SLOTS must match the Python RING_SLOTS_MIN bound"
    )
    assert ring_abi()["max_n_slots"] == RING_SLOTS_MAX, (
        "jasper_ring::MAX_N_SLOTS must match the Python RING_SLOTS_MAX bound"
    )
    opener = "if !(RING_SLOTS_MIN..=RING_SLOTS_MAX).contains(&ring_slots) {"
    assert opener in text, (
        "Rust must range-check JASPER_FANIN_RING_SLOTS against the shared bounds"
    )
    # Format placeholders contain braces; match the guard's closing line.
    body = text.split(opener, 1)[1]
    guard, sep, _ = body.partition("\n    }\n")
    assert sep, "could not find the ring-slots guard's closing brace"
    assert "must be a whole multiple" not in guard, (
        "the ring-slots guard slice over-captured into the adjacent "
        "slot-shear guard — the assertions below would pass on the wrong block"
    )
    assert "anyhow::bail!" in guard or "return Err(anyhow::anyhow!(" in guard, (
        "Rust out-of-range ring slots must FAIL LOUD (bail!/return Err), not clamp"
    )
    assert "clamp" not in guard.lower(), "Rust must not silently clamp ring slots"


def _rust_code_only(text: str) -> str:
    return "\n".join(
        line for line in text.splitlines() if not line.lstrip().startswith("//")
    )


def test_fanin_mixer_publishes_slots_and_opens_no_playback_pcm():
    """The mixer publishes 128-frame slots — and opens NO playback PCM at all.
    See ADR-0100.
    """
    text = _mixer_rs_text()
    assert "RingOutput" in text
    assert "RingWriter" in text
    assert ".publish_bytes(" in text
    # The 128-frame slot is pinned via the shared RING_SLOT_FRAMES constant.
    assert "RING_SLOT_FRAMES" in text

    code = _rust_code_only(text)
    for filename, file_text in _mixer_module_rs_texts().items():
        assert "Direction::Playback" not in _rust_code_only(file_text), (
            f"{filename}: the fan-in mixer must open no ALSA playback device — the "
            "SHM ring is the whole output (ADR-0100). (If that hit is inside a "
            "TRAILING comment, the strip only drops whole-line comments — move it "
            "onto its own line.)"
        )
    # POSITIVE CONTROL: every surviving open is a capture one, so the absence
    # above is a real fact about the opens rather than about an empty string.
    assert _call_sites("PCM::new", code) == code.count("Direction::Capture") > 0, (
        "every PCM::new in the fan-in mixer must be a Direction::Capture open — "
        "if this fails, the assertion above is not proving anything"
    )


# NOTE — the retired `mirror_frames` / `mirror_drops` keys are deliberately NOT
# re-pinned here as a source grep. `state.rs`'s
# `snapshot_json_shm_ring_reports_ring_observability` asserts their absence on
# the PARSED ring object, which is strictly stronger than reading the emitter's
# text, and nothing on the Python side ever consumed them (no doctor, dashboard,
# or /state reader). One fact, one owner.


def test_step_fills_the_ring_payload_once_above_the_ring_publish():
    """`step()` fills the ring payload ONCE, above the ring publish."""
    text = _mixer_rs_text()

    opener = "fn step(&mut self) -> Result<()> {"
    assert opener in text, "the mixer must still have a step() render period"
    body, sep, _ = text[text.index(opener) :].partition("\n    }\n")
    # Containment: the slice must stop at step()'s OWN closing brace. A sentinel
    # that misses it lands on the next method's instead, and the assertions below
    # would then read text that is not step()'s — a fill in a later method or
    # a unit test could satisfy them while step() itself was gutted. (The count is
    # 1, not 0: the slice starts AT step()'s own opener. It counts `fn `, not
    # `pub fn `, because mixer.rs's methods are private.)
    assert sep, "could not find step()'s closing brace"
    assert body.count("fn ") == 1, "the step() slice ran past its own function"

    fill = "fill_ring_payload(&self.sum_buf, &mut self.ring_payload)"
    publish = "write_ring_period("
    assert body.count(fill) == 1, (
        "step() must fill the ring payload with exactly ONE call — a second one "
        "means the call was duplicated"
    )
    assert body.count(publish) == 1, "step() must publish to the ring exactly once"
    assert body.index(fill) < body.index(publish), (
        "the fill that builds the ring payload must sit ABOVE the ring publish — "
        "below it, the box publishes a stale payload into Ring A"
    )


def _compiled_fanin_lanes() -> list[tuple[str, str]]:
    """``INPUT_LANES`` as ``(label, capture pcm)`` pairs."""
    rs = _config_rs_text()
    m = re.search(r"pub const INPUT_LANES:.*?= \[(.*?)\];", rs, re.S)
    assert m, "could not find INPUT_LANES in config.rs"
    # A label is either a bare "label" literal or a named const spelled
    # via a `pub const NAME: &str = "...";` reference (issue #3461).
    consts = dict(re.findall(r'pub const (\w+): &str = "([^"]+)";', rs))
    items = re.findall(r'\(\s*("[^"]+"|\w+),\s*"([^"]*)"\s*\)', m.group(1))
    return [(consts.get(label.strip('"'), label.strip('"')), pcm) for label, pcm in items]


def _compiled_fanin_lane_labels() -> list[str]:
    return [label for label, _pcm in _compiled_fanin_lanes()]


def test_every_aloop_lane_reads_the_pair_its_renderer_writes():
    """fan-in's capture half of each aloop cable is the same pair the
    renderer alias plays into, so a swapped or renumbered pair in Rust
    cannot pass silently."""
    from jasper.cli.doctor.audio_runtime_fanin import _ALOOP_LANES

    compiled = {label: pcm for label, pcm in _compiled_fanin_lanes() if pcm}
    expected = {label: f"hw:Loopback,1,{pair}" for label, _alias, pair in _ALOOP_LANES}
    assert compiled == expected


@pytest.mark.parametrize("spec", MUSIC_SOURCE_SPECS, ids=lambda s: s.id.value)
def test_every_music_source_names_a_real_fanin_lane(spec):
    fanin_labels = _compiled_fanin_lane_labels()
    assert spec.fanin_label in fanin_labels, (
        f"MUSIC_SOURCE_SPECS[{spec.id.value}].fanin_label "
        f"{spec.fanin_label!r} is missing from fan-in's compiled "
        f"INPUT_LANES {fanin_labels} (scraped from {_FANIN_CONFIG_RS.name})"
    )


@pytest.mark.parametrize(
    "source",
    sorted(SOURCE_TO_FANIN_LABEL, key=lambda s: s.value),
    ids=lambda s: s.value,
)
def test_every_source_to_fanin_label_entry_names_a_real_fanin_lane(source):
    """``SOURCE_TO_FANIN_LABEL`` is the dict control-plane callers actually
    read (mux's source gate, in particular); pin it directly rather than
    trusting it stays a faithful projection of MUSIC_SOURCE_SPECS above."""
    label = SOURCE_TO_FANIN_LABEL[source]
    fanin_labels = _compiled_fanin_lane_labels()
    assert label in fanin_labels, (
        f"SOURCE_TO_FANIN_LABEL[{source.value}] = {label!r} is missing from "
        f"fan-in's compiled INPUT_LANES {fanin_labels} "
        f"(scraped from {_FANIN_CONFIG_RS.name})"
    )
