# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

from jasper.control.service_restart import RestartResult

import os
import threading
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

import pytest

from jasper.control import aec_endpoints
from jasper.platform import atomic_io
from jasper.platform.systemd import make_http_server
from jasper.voice import wake_models
from jasper.voice.config import Config
from jasper.web import wake_setup
from jasper.control.service_restart import RestartOutcome
from jasper.web._common import RESTART_CLAUSE


def _stage_bundled_asset(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    *,
    present: bool = True,
) -> None:
    def fake_path(entry: wake_models.WakeModelEntry) -> Path | None:
        asset = wake_models.openwakeword_asset_by_key(entry.key)
        if asset is None:
            return None
        path = tmp_path / asset.filename
        if present:
            path.write_bytes(b"model")
        return path

    monkeypatch.setattr(wake_models, "_bundled_asset_path", fake_path)


# ---------- Registry sanity -----------------------------------------------


def test_registry_is_nonempty():
    assert len(wake_models.REGISTRY) > 0


def test_registry_keys_are_unique():
    keys = [e.key for e in wake_models.REGISTRY]
    assert len(keys) == len(set(keys))


def test_default_key_resolves():
    """DEFAULT_KEY has to point at an entry — install.sh seeds
    /var/lib/jasper/wake_model.env from it on fresh installs, and a
    missing entry would crash the install at runtime."""
    entry = wake_models.default()
    assert entry.key == wake_models.DEFAULT_KEY


def test_at_least_one_bundled_entry():
    """Keep at least one stock openWakeWord row in the user-facing
    registry. install.sh stages those package-resource ONNX files
    explicitly via OPENWAKEWORD_ASSETS."""
    assert any(e.bundled for e in wake_models.REGISTRY)


def test_at_least_one_downloadable_entry():
    """The whole point of the registry is to ship more than just the
    openWakeWord-bundled set. A no-downloadable registry means the
    PR's goal — drop-in Jarvis-without-Hey — wasn't actually wired."""
    assert any(e.download_url for e in wake_models.REGISTRY)


def test_downloadable_entries_use_absolute_paths():
    """Non-bundled entries must point at absolute paths under
    /var/lib/jasper/wake/ so the daemon and the wizard agree on
    where the file lives, regardless of cwd."""
    for entry in wake_models.REGISTRY:
        if entry.download_url:
            assert os.path.isabs(entry.model), (
                f"{entry.key} has download_url but non-absolute model path {entry.model!r}"
            )
            assert entry.model.startswith(wake_models.WAKE_MODELS_DIR), (
                f"{entry.key} model path {entry.model!r} is outside WAKE_MODELS_DIR"
            )


def test_bundled_entries_use_bare_names():
    """openWakeWord resolves bare names like `hey_jarvis` against its
    own package-resource bundle. install.sh owns those ONNX files via
    OPENWAKEWORD_ASSETS, while the user-facing env var stays stable."""
    for entry in wake_models.REGISTRY:
        if entry.bundled:
            assert "/" not in entry.model
            assert not entry.model.endswith(".onnx")
            assert entry.download_url is None


def test_openwakeword_assets_are_pinned():
    """Stock openWakeWord assets are local model files too. They should
    be explicit and hash-checked instead of fetched by the package
    helper at install time."""
    assets = list(wake_models.openwakeword_assets())
    assert assets
    filenames = [asset.filename for asset in assets]
    assert len(filenames) == len(set(filenames))
    assert "embedding_model.onnx" in filenames
    assert "melspectrogram.onnx" in filenames
    assert "silero_vad.onnx" in filenames
    required_filenames = {
        asset.filename
        for asset in wake_models.required_openwakeword_assets()
    }
    assert required_filenames == {
        "embedding_model.onnx",
        "melspectrogram.onnx",
        "silero_vad.onnx",
    }
    assert required_filenames.issubset(filenames)
    for asset in assets:
        assert asset.download_url.startswith(wake_models.OPENWAKEWORD_RELEASE_BASE)
        assert asset.filename.endswith(".onnx")
        assert len(asset.download_sha256) == 64


def test_openwakeword_assets_cover_stock_model_names():
    """Operator-set stock names should continue to work even when they
    are not surfaced in the curated picker."""
    assets_by_key = {asset.key for asset in wake_models.openwakeword_assets()}
    assert {
        "hey_jarvis",
        "hey_mycroft",
        "hey_rhasspy",
        "timer",
        "weather",
    }.issubset(assets_by_key)


def test_bundled_registry_entries_have_package_assets():
    assets_by_key = {asset.key for asset in wake_models.openwakeword_assets()}
    for entry in wake_models.REGISTRY:
        if entry.bundled:
            assert entry.key in assets_by_key


def test_openwakeword_asset_for_model_maps_stock_names():
    assert wake_models.openwakeword_asset_for_model("hey_jarvis").filename == (
        "hey_jarvis_v0.1.onnx"
    )
    assert wake_models.openwakeword_asset_for_model("timer").filename == (
        "timer_v0.1.onnx"
    )
    assert wake_models.openwakeword_asset_for_model(
        "/var/lib/jasper/wake/jarvis_v2.onnx",
    ) is None


def test_lookup_by_key():
    entry = wake_models.by_key("hey_jarvis")
    assert entry is not None
    assert entry.label == "Hey Jarvis"
    assert wake_models.by_key("nonexistent") is None


def test_lookup_by_model():
    """Reverse lookup — given a JASPER_WAKE_MODEL string, find the
    registry entry. Used by the wizard to highlight the active row."""
    for entry in wake_models.REGISTRY:
        found = wake_models.by_model(entry.model)
        assert found is entry, f"by_model({entry.model!r}) didn't roundtrip {entry.key}"
    # Custom paths return None so the wizard knows to render a
    # "Custom: <path>" row instead of trying to highlight a built-in.
    assert wake_models.by_model("/some/hand-rolled/custom.onnx") is None


def test_only_one_recommended_entry():
    """More than one "recommended" badge would confuse the household.
    Constrain the design to exactly one recommended row."""
    recs = [e for e in wake_models.REGISTRY if e.recommended]
    assert len(recs) == 1, f"expected exactly 1 recommended entry, got {[e.key for e in recs]}"


# ---------- Pure helpers ---------------------------------------------------


def test_load_state_returns_empty_for_missing_file(tmp_path: Path):
    assert wake_setup._load_state(str(tmp_path / "nope.env")) == {}


def test_load_state_round_trips(tmp_path: Path):
    p = str(tmp_path / "w.env")
    atomic_io.write_env_file(p, {"JASPER_WAKE_MODEL": "/var/lib/jasper/wake/jarvis_v2.onnx"})
    assert wake_setup._load_state(p) == {
        "JASPER_WAKE_MODEL": "/var/lib/jasper/wake/jarvis_v2.onnx",
    }


def test_active_model_prefers_state_over_env(monkeypatch):
    """When wake_model.env has a value AND JASPER_WAKE_MODEL is in
    the process env (operator set it in /etc/jasper/jasper.env), the
    wizard's view of "active" is the wake_model.env value — that's
    what the daemon will actually load."""
    monkeypatch.setenv("JASPER_WAKE_MODEL", "hey_mycroft")
    state = {"JASPER_WAKE_MODEL": "hey_jarvis"}
    assert wake_setup._active_model(state) == "hey_jarvis"


def test_active_model_falls_back_to_env(monkeypatch):
    monkeypatch.setenv("JASPER_WAKE_MODEL", "hey_mycroft")
    assert wake_setup._active_model({}) == "hey_mycroft"


def test_every_reader_of_an_unset_wake_model_resolves_the_registry_default(
    monkeypatch, tmp_path: Path,
):
    """No wake file and no env value: the daemon, the picker, the control
    status card and the install staging all name ``wake_models.default()``."""
    monkeypatch.delenv("JASPER_WAKE_MODEL", raising=False)
    monkeypatch.setenv("JASPER_VOICE_PROVIDER", "gemini")
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    monkeypatch.setattr(aec_endpoints, "_WAKE_MODEL_FILE", str(tmp_path / "absent.env"))
    expected = wake_models.default().model

    assert Config.from_env().wake_model == expected
    assert wake_setup._active_model({}) == expected
    assert aec_endpoints._read_wake_word_status()["model"] == expected
    assert wake_models.active_wake_model(
        env={},
        jasper_env_path=str(tmp_path / "absent-jasper.env"),
        wake_env_path=str(tmp_path / "absent-wake.env"),
    ) == expected


def test_is_available_for_present_bundled_asset(monkeypatch, tmp_path: Path):
    """Bundled openWakeWord names are available only when install.sh
    staged the matching package-resource ONNX file."""
    _stage_bundled_asset(monkeypatch, tmp_path)
    entry = wake_models.by_key("hey_jarvis")
    assert entry is not None
    assert wake_models.is_available(entry) is True


def test_is_available_for_missing_bundled_asset(monkeypatch, tmp_path: Path):
    _stage_bundled_asset(monkeypatch, tmp_path, present=False)
    entry = wake_models.by_key("hey_jarvis")
    assert entry is not None
    assert wake_models.is_available(entry) is False


def test_is_available_for_missing_external_file(tmp_path: Path):
    fake = wake_models.WakeModelEntry(
        key="fake",
        label="Fake",
        pronunciation="...",
        description="...",
        model=str(tmp_path / "nope.onnx"),
        fa_per_hour=None,
        source_url="https://example.invalid",
        download_url="https://example.invalid/x.onnx",
    )
    assert wake_models.is_available(fake) is False


def test_is_available_for_present_external_file(tmp_path: Path):
    p = tmp_path / "real.onnx"
    p.write_bytes(b"\x00" * 100)
    fake = wake_models.WakeModelEntry(
        key="fake",
        label="Fake",
        pronunciation="...",
        description="...",
        model=str(p),
        fa_per_hour=None,
        source_url="https://example.invalid",
        download_url="https://example.invalid/x.onnx",
    )
    assert wake_models.is_available(fake) is True


# ---------- Page render ----------------------------------------------------


def test_index_html_renders_all_registry_entries():
    html = wake_setup._index_html({}).decode()
    for entry in wake_models.REGISTRY:
        assert entry.label in html, f"{entry.label!r} missing from rendered page"
        assert f'value="{entry.key}"' in html
    assert "Use JTS as a computer microphone" in html
    assert "Use JTS as a Mac microphone" not in html
    assert "never changes what JTS uses for voice or wake" in html
    assert 'id="usb-mic-leg-description"' in html


def test_index_html_marks_active_row(monkeypatch):
    monkeypatch.delenv("JASPER_WAKE_MODEL", raising=False)
    state = {"JASPER_WAKE_MODEL": "hey_mycroft"}
    html = wake_setup._index_html(state).decode()
    # The "hey_mycroft" radio must be checked, the others must not be.
    active_idx = html.find('value="hey_mycroft"')
    assert active_idx >= 0
    # Look just at the radio input tag for hey_mycroft.
    active_input_end = html.find(">", active_idx)
    active_input = html[active_idx - 100 : active_input_end + 1]
    assert "checked" in active_input
    # And an "active" badge appears in the same row.
    assert '<span class="badge badge--ok">active</span>' in html


@pytest.mark.parametrize("stored", [
    pytest.param("/home/pi/hand-rolled/custom_wake.onnx", id="hand_rolled_onnx"),
    pytest.param("alexa", id="model_no_longer_in_registry"),
])
def test_index_html_renders_custom_row_for_unknown_active(monkeypatch, stored):
    """A stored model the registry does not know shows as the Custom row."""
    monkeypatch.delenv("JASPER_WAKE_MODEL", raising=False)
    html = wake_setup._index_html({"JASPER_WAKE_MODEL": stored}).decode()
    assert f'value="{stored}"' not in html
    assert "Custom:" in html
    assert stored in html


def test_index_html_renders_echo_status_card():
    """The echo card is read-only status plus the firmware and commission
    actions."""
    html = wake_setup._index_html({}).decode()
    assert "Echo cancellation" in html
    for dom_id in (
        "echo-status-title",
        "echo-status-detail",
        "echo-status-action",
        "echo-commission-button",
        "echo-commission-detail",
        "firmware-update-card",
        "firmware-update-button",
    ):
        assert f'id="{dom_id}"' in html


def test_index_html_renders_microphone_status_card():
    """The compact mic card gives a fresh install visibility into the
    detected mic/topology without making users read env files."""
    html = wake_setup._index_html({}).decode()
    assert "Microphone" in html
    for dom_id in (
        "mic-status-name",
        "mic-status-firmware",
        "mic-status-mode",
        "mic-status-session-source",
        "mic-status-wake-word",
        "mic-status-warning",
    ):
        assert f'id="{dom_id}"' in html


def test_index_html_includes_sensitivity_slider():
    """Sensitivity is on /assistant/wake/ as a native wake-word tuning control."""
    html = wake_setup._index_html({}).decode()
    assert 'type="range"' in html
    assert 'id="sensitivity-input"' in html
    assert 'id="sensitivity-save"' in html


def test_index_html_discloses_wake_event_recordings():
    html = wake_setup._index_html({}).decode()
    assert "Wake recordings and privacy" in html
    assert "/var/lib/jasper/wake-events/" in html
    assert "wake-event WAV windows" in html
    assert "Nothing leaves the speaker automatically" in html
    assert "scripts/reset-wake-events.sh" in html
    assert "archives before resetting" in html
    assert "delete old archives manually" in html


def test_index_html_no_system_crosslink_for_wake_detection():
    """The stale system-dashboard crosslink must not return now that
    microphone and wake controls live together on /assistant/wake/."""
    html = wake_setup._index_html({}).decode()
    assert 'moved-panel' not in html
    assert '/system/' not in html


# ---------- End-to-end HTTP exercise ---------------------------------------


@pytest.fixture
def running_server(tmp_path: Path):
    """Spin up the actual ThreadingHTTPServer on a kernel-picked port
    so a request against it goes through the real handler — same
    coverage shape as test_voice_setup."""
    state_path = str(tmp_path / "wake_model.env")
    server = make_http_server(
        ("127.0.0.1", 0), wake_setup._make_handler({"state_path": state_path}),
    )
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{port}", state_path
    finally:
        server.shutdown()
        thread.join(timeout=2)


def test_http_get_returns_html(running_server):
    base, _ = running_server
    with urllib.request.urlopen(base + "/") as resp:
        body = resp.read().decode()
    assert "Wake word" in body
    assert "Jarvis" in body


def test_http_post_save_persists_state(running_server, monkeypatch):
    from ._web_test_helpers import post_with_csrf
    base, state_path = running_server
    _stage_bundled_asset(monkeypatch, Path(state_path).parent)
    # Stub the systemctl shellout — we don't want a unit test to
    # actually try to restart jasper-voice.
    called = []
    monkeypatch.setattr(
        wake_setup, "restart_voice_daemon",
        lambda: RestartResult(called.append("restart") or RestartOutcome.RAN),
    )
    post_with_csrf(base, "/save", {"model": "hey_mycroft"})
    # Wizard wrote the env file at mode 0644 (path-only, no secret).
    assert os.path.exists(state_path)
    assert os.stat(state_path).st_mode & 0o777 == 0o644
    assert wake_setup._load_state(state_path) == {
        "JASPER_WAKE_MODEL": "hey_mycroft",
    }
    assert called == ["restart"]


@pytest.mark.parametrize("outcome", list(RestartOutcome))
def test_http_post_save_describes_the_restart_it_actually_got(
    running_server, monkeypatch, outcome,
):
    from ._web_test_helpers import post_with_csrf

    base, state_path = running_server
    _stage_bundled_asset(monkeypatch, Path(state_path).parent)
    monkeypatch.setattr(wake_setup, "restart_voice_daemon", lambda: RestartResult(outcome))
    jar = post_with_csrf(base, "/save", {"model": "hey_mycroft"})
    flash = next(
        urllib.parse.unquote(c.value)
        for c in jar if c.name == "jts_flash"
    )
    entry = wake_models.by_model("hey_mycroft")
    label = entry.label if entry else "hey_mycroft"
    assert flash.partition(":")[2] == f"Saved {label}.{RESTART_CLAUSE[outcome]}"


def test_http_post_save_preserves_existing_threshold(running_server, monkeypatch):
    """Form save (model picker) and JSON POST /sensitivity write the
    same wake_model.env."""
    from ._web_test_helpers import post_with_csrf
    base, state_path = running_server
    _stage_bundled_asset(monkeypatch, Path(state_path).parent)
    called = []
    monkeypatch.setattr(
        wake_setup, "restart_voice_daemon",
        lambda: RestartResult(called.append("restart") or RestartOutcome.RAN),
    )
    # Seed wake_model.env as if /sensitivity had previously landed.
    with open(state_path, "w") as f:
        f.write("JASPER_WAKE_THRESHOLD=0.42\nJASPER_WAKE_MODEL=jarvis_v2\n")
    post_with_csrf(base, "/save", {"model": "hey_mycroft"})
    state = wake_setup._load_state(state_path)
    assert state["JASPER_WAKE_MODEL"] == "hey_mycroft"
    assert state["JASPER_WAKE_THRESHOLD"] == "0.42"
    assert called == ["restart"]


@pytest.mark.parametrize("model", [
    pytest.param("", id="custom_active_posts_no_model"),
    pytest.param("__custom__", id="custom_placeholder"),
    pytest.param("totally-not-a-thing", id="unknown"),
    pytest.param("hey_jarvis", id="not_downloaded"),
])
def test_http_post_save_refusal_writes_nothing(running_server, monkeypatch, model):
    """A refused save flashes and leaves the file and the daemon alone: a
    `__custom__` or undownloaded model would crash voice at startup, and a
    bad submit must not wipe a valid prior selection."""
    from ._web_test_helpers import post_with_csrf
    base, state_path = running_server
    _stage_bundled_asset(monkeypatch, Path(state_path).parent, present=False)
    restarts = []
    monkeypatch.setattr(wake_setup, "restart_voice_daemon", lambda: RestartResult(restarts.append(1)))
    Path(state_path).write_text("JASPER_WAKE_MODEL=hey_mycroft\n")

    post_with_csrf(base, "/save", {"model": model}, expect_status=422)

    assert Path(state_path).read_text() == "JASPER_WAKE_MODEL=hey_mycroft\n"
    assert restarts == []


def test_a_failed_model_save_keeps_the_picked_row_checked(monkeypatch, tmp_path):
    """The badge stays on the model the speaker still uses."""
    from ._web_test_helpers import make_real_handler
    _stage_bundled_asset(monkeypatch, tmp_path)

    def fails(*_a, **_k):
        raise OSError("disk full")

    monkeypatch.setattr(wake_models, "select_wake_model", fails)
    state_path = tmp_path / "wake_model.env"
    state_path.write_text("JASPER_WAKE_MODEL=hey_mycroft\n")
    h, _ = make_real_handler(
        wake_setup._make_handler({"state_path": str(state_path)}), "/save",
        body=b"model=hey_jarvis&csrf_token=" + b"t" * 64,
        headers={"Cookie": "jts_csrf=" + "t" * 64},
    )
    h.do_POST()

    assert h.status == 422
    rows = h.wfile.getvalue().decode().split("<label")
    [picked] = [row for row in rows if 'value="hey_jarvis"' in row]
    [used] = [row for row in rows if 'value="hey_mycroft"' in row]
    assert " checked" in picked and ">active<" not in picked
    assert " checked" not in used and ">active<" in used
