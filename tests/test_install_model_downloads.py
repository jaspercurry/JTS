# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Tests for installer-facing model staging helpers."""
from __future__ import annotations

import dataclasses
from pathlib import Path

import pytest

from jasper.voice.model_downloads import (
    DEFAULT_MAX_BYTES,
    ModelDownloadError,
    StageAsset,
    stage_model_assets,
)
from jasper.voice import wake_models
from jasper.voice.wake_models import openwakeword_stage_assets


def _asset(path: Path, *, required: bool = True) -> StageAsset:
    return StageAsset(
        key=path.name,
        label="test model",
        dest=path,
        url="https://example.invalid/model.onnx",
        expected_sha256="expected",
        required=required,
    )


def test_stage_skips_present_file_with_matching_hash(tmp_path: Path) -> None:
    dest = tmp_path / "model.onnx"
    dest.write_bytes(b"already here")
    calls: list[object] = []

    result = stage_model_assets(
        [_asset(dest)],
        downloader=lambda *args, **kwargs: calls.append((args, kwargs)),
        hasher=lambda path: "expected",
        log=None,
    )

    assert result.failures == 0
    assert calls == []
    assert dest.read_bytes() == b"already here"


def test_stage_redownloads_hash_mismatch_with_required_limits(tmp_path: Path) -> None:
    dest = tmp_path / "model.onnx"
    dest.write_bytes(b"stale")
    calls: list[dict[str, object]] = []

    def downloader(url: str, path: Path, **kwargs: object) -> None:
        calls.append({"url": url, "path": path, **kwargs})
        path.write_bytes(b"fresh")

    result = stage_model_assets(
        [_asset(dest, required=True)],
        downloader=downloader,
        hasher=lambda path: "wrong",
        log=None,
    )

    assert result.failures == 0
    assert dest.read_bytes() == b"fresh"
    assert calls == [
        {
            "url": "https://example.invalid/model.onnx",
            "path": dest,
            "expected_sha256": "expected",
            "label": "test model model.onnx",
            "timeout_seconds": 30.0,
            "retries": 3,
            "max_bytes": DEFAULT_MAX_BYTES,
        }
    ]


def test_stage_uses_optional_retry_policy_and_counts_failures(tmp_path: Path) -> None:
    required = _asset(tmp_path / "required.onnx", required=True)
    optional = _asset(tmp_path / "optional.onnx", required=False)
    calls: list[tuple[str, int, int]] = []

    def downloader(url: str, path: Path, **kwargs: object) -> None:
        calls.append((
            path.name,
            int(kwargs["retries"]),
            int(kwargs["max_bytes"]),
        ))
        raise ModelDownloadError("nope")

    result = stage_model_assets(
        [required, optional],
        downloader=downloader,
        log=None,
        err_log=None,
    )

    assert result.required_failures == 1
    assert result.optional_failures == 1
    assert calls == [
        ("required.onnx", 3, DEFAULT_MAX_BYTES),
        ("optional.onnx", 1, DEFAULT_MAX_BYTES),
    ]


def test_openwakeword_runtime_and_active_assets_are_required(
    tmp_path: Path,
) -> None:
    assets = openwakeword_stage_assets(tmp_path, active_model="hey_mycroft")
    required = {asset.key for asset in assets if asset.required}
    optional = {asset.key for asset in assets if not asset.required}

    assert {"embedding_model", "melspectrogram", "silero_vad"} <= required
    assert "hey_mycroft" in required
    assert {"hey_jarvis", "weather"} <= optional


@pytest.mark.parametrize("model_present", [True, False])
def test_seed_names_the_default_or_stops_the_install(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, model_present: bool,
) -> None:
    """A fresh speaker has no stock fallback: without its default model file
    the seed exits non-zero (install.sh stops) and writes nothing."""
    model = tmp_path / "default.onnx"
    if model_present:
        model.write_bytes(b"model")
    wake_env = tmp_path / "wake_model.env"
    entry = dataclasses.replace(wake_models.default(), model=str(model))
    monkeypatch.setattr(wake_models, "default", lambda: entry)
    monkeypatch.setattr(wake_models, "WAKE_MODEL_FILE", str(wake_env))
    monkeypatch.setenv("JASPER_ENV_FILE", str(tmp_path / "absent-jasper.env"))
    monkeypatch.delenv("JASPER_WAKE_MODEL", raising=False)

    if model_present:
        wake_models.seed_default_wake_model_env()
        assert wake_env.read_text() == f"JASPER_WAKE_MODEL={model}\n"
    else:
        with pytest.raises(SystemExit) as exc:
            wake_models.seed_default_wake_model_env()
        assert exc.value.code != 0
        assert not wake_env.exists()


def test_seed_leaves_a_stated_model_alone_when_the_default_is_missing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """An upgraded speaker whose jasper.env states another model keeps it:
    a failed default fetch neither stops the install nor writes a wake file."""
    jasper_env = tmp_path / "jasper.env"
    jasper_env.write_text("JASPER_WAKE_MODEL=hey_jarvis\n")
    wake_env = tmp_path / "wake_model.env"
    entry = dataclasses.replace(wake_models.default(), model=str(tmp_path / "absent.onnx"))
    monkeypatch.setattr(wake_models, "default", lambda: entry)
    monkeypatch.setattr(wake_models, "WAKE_MODEL_FILE", str(wake_env))
    monkeypatch.setenv("JASPER_ENV_FILE", str(jasper_env))
    monkeypatch.delenv("JASPER_WAKE_MODEL", raising=False)

    wake_models.seed_default_wake_model_env()

    assert not wake_env.exists()
