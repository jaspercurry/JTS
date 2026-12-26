# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Unit tests for the jasper-doctor core domain."""

import asyncio
import json
import os
import stat
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest


import jasper.voice.mic_presence as mic_presence_module
from jasper.cli import doctor
# `main` and `run_async` resolve these names in their own module's
# namespace, so a patch aimed at the package would not apply.
from jasper.cli.doctor import _cli, _evidence, _harness, _shared
from jasper.platform import doctor_contract
from jasper.cli.doctor import CheckResult, render_json
from jasper.cli.doctor import voice as doctor_voice
from jasper.cli.doctor._registry import RegisteredCheck
from jasper.voice.config import Config, VoiceProviderNotConfigured
from jasper.platform.restart_broker import MANAGED_UNITS
from jasper.voice.mic_presence import MicPresence


def _reg(func, *, module="env", **kw) -> RegisteredCheck:
    """A registry entry for the harness tests, which stub `registered_checks`."""
    return RegisteredCheck(module=module, func=func, **kw)


def test_json_mode_reports_unhandled_check_exception(monkeypatch, capsys):
    """Machine-readable mode should stay machine-readable even if a
    diagnostic check raises unexpectedly."""
    monkeypatch.setattr(_cli, "_load_env_files", lambda: None)
    monkeypatch.setattr(Config, "from_env", staticmethod(lambda: object()))

    async def boom(_cfg, **_scope):
        raise RuntimeError("synthetic failure")

    monkeypatch.setattr(_cli, "run_async", boom)
    monkeypatch.setattr(sys, "argv", ["jasper-doctor", "--json"])

    try:
        doctor.main()
    except SystemExit as e:
        assert e.code == 1
    else:  # pragma: no cover - defensive, main() should always exit.
        raise AssertionError("main() did not exit")

    payload = json.loads(capsys.readouterr().out)
    assert payload["fails"] == 1
    assert payload["results"][0]["name"] == "jasper-doctor"
    assert payload["results"][0]["reason"] == doctor.REASON_DOCTOR_CRASHED
    assert "synthetic failure" in payload["error"]


def test_json_mode_streambox_tier_does_not_require_voice_provider(
    monkeypatch,
    capsys,
):
    """Streambox doctor must not build full voice Config before filtering."""
    monkeypatch.setattr(_cli, "_load_env_files", lambda: None)
    monkeypatch.setattr(_cli, "read_install_profile", lambda: "streambox")
    monkeypatch.setattr(
        Config,
        "from_env",
        staticmethod(
            lambda: (_ for _ in ()).throw(
                AssertionError("streambox doctor must not construct full Config")
            )
        ),
    )
    monkeypatch.setenv("JASPER_USAGE_DB", "/tmp/jasper-streambox-usage.db")

    async def fake_run_async(cfg, **_scope):
        assert cfg.usage_db == "/tmp/jasper-streambox-usage.db"
        return [doctor.CheckResult("streambox smoke", "ok", "minimal cfg")]

    monkeypatch.setattr(_cli, "run_async", fake_run_async)
    monkeypatch.setattr(sys, "argv", ["jasper-doctor", "--json"])

    try:
        doctor.main()
    except SystemExit as e:
        assert e.code == 0
    else:  # pragma: no cover - defensive, main() should always exit.
        raise AssertionError("main() did not exit")

    payload = json.loads(capsys.readouterr().out)
    assert payload["fails"] == 0
    assert payload["speaker_silent"] is False
    assert [(r["name"], r["status"]) for r in payload["results"]] == [
        ("streambox smoke", "ok")
    ]


def _run_one(monkeypatch, entry: RegisteredCheck) -> CheckResult:
    monkeypatch.setattr(_harness, "read_install_profile", lambda: "full")
    monkeypatch.setattr(_harness, "registered_checks", lambda **_scope: [entry])
    [result] = asyncio.run(doctor.run_async(SimpleNamespace()))
    return result


@pytest.mark.parametrize("is_async", [False, True])
def test_doctor_check_exception_becomes_fail_result(monkeypatch, is_async):
    def explode():
        raise RuntimeError("synthetic check failure")

    async def explode_async():
        explode()

    result = _run_one(monkeypatch, _reg(
        explode_async if is_async else explode,
        is_async=is_async,
        label="explosive check",
    ))

    assert (result.name, result.status, result.reason) == (
        "explosive check", "fail", _shared.REASON_CHECK_CRASHED,
    )


def test_doctor_check_exception_redacts_secret_like_values(monkeypatch):
    def explode():
        raise RuntimeError(
            "refresh_token=super-secret-refresh "
            "Bearer super-secret-access-token "
            "sk-super-secret-openai-key"
        )

    result = _run_one(monkeypatch, _reg(explode, label="sensitive check"))

    assert result.status == "fail"
    assert result.reason == _shared.REASON_CHECK_CRASHED
    assert "super-secret-refresh" not in result.detail
    assert "super-secret-access-token" not in result.detail
    assert "sk-super-secret-openai-key" not in result.detail
    assert "refresh_token=<redacted>" in result.detail
    assert "Bearer <redacted>" in result.detail
    assert result.detail.count("<redacted>") == 3


def test_check_result_redacts_a_credential_left_in_its_own_detail():
    """`CheckResult.__post_init__` is the point every row — a real check's
    own detail, not only a crash's — passes through on its way to
    `jasper-doctor --json` and jasper-control's /system/diagnostics; a check
    that forgot to redact its own detail must not leak past it."""
    result = CheckResult(
        "some check", "warn",
        "found OPENAI_API_KEY=sk-live-abc123 in environment",
        reason="some_reason",
        evidence={"env_line": "OPENAI_API_KEY=sk-live-abc123", "age_ms": 5},
    )

    assert result.status == "warn"
    assert result.reason == "some_reason"
    assert "sk-live-abc123" not in result.detail
    assert "<redacted>" in result.detail
    assert "sk-live-abc123" not in result.evidence["env_line"]
    assert result.evidence["age_ms"] == 5


def test_streambox_doctor_skips_the_wake_module_and_keeps_web(monkeypatch):
    """The streambox skip behaviour: wake/brain groups skipped, the
    management surface and unmoduled checks kept."""
    ran: list[str] = []

    def env_check():
        ran.append("env")
        return doctor.CheckResult("env file", "ok", "ran")

    def wake_check(_cfg):
        ran.append("wake")
        return doctor.CheckResult("wake model", "fail", "should not run")

    def web_check():
        ran.append("web")
        return doctor.CheckResult("management surface", "ok", "ran")

    monkeypatch.setattr(_harness, "read_install_profile", lambda: "streambox")
    monkeypatch.setattr(
        _harness,
        "registered_checks",
        lambda **_scope: [
            _reg(env_check),
            _reg(wake_check, module="wake", needs_cfg=True, label="wake model"),
            _reg(web_check, module="web"),
        ],
    )

    results = asyncio.run(doctor.run_async(object()))

    assert ran == ["env", "web"]
    assert [(r.name, r.status, r.reason) for r in results] == [
        ("env file", "ok", ""),
        ("wake model", "skipped", _harness.REASON_NOT_INSTALLED),
        ("management surface", "ok", ""),
    ]


def test_streambox_doctor_config_does_not_require_voice_provider(monkeypatch):
    monkeypatch.delenv("JASPER_VOICE_PROVIDER", raising=False)
    monkeypatch.delenv("SPOTIFY_CLIENT_ID", raising=False)
    monkeypatch.setenv("JASPER_HOSTNAME", "jts4.local")
    monkeypatch.setenv("JASPER_SPEAKER_NAME", "JTS4")

    cfg = _cli._doctor_config_from_env("streambox")

    assert cfg.usage_db
    assert cfg.camilla_host == "127.0.0.1"
    assert cfg.camilla_port == 1234
    assert cfg.spotify_enabled is False
    assert cfg.spotify_device_name == "JTS4"
    assert cfg.spotify_setup_url == "http://jts4.local/spotify"


def test_streambox_doctor_skips_voice_brain_but_keeps_local_audio_checks():
    by_name = {entry.func.__name__: entry for entry in doctor.registered_checks()}

    assert (
        _harness._doctor_skip_detail(by_name["check_provider_key"], "streambox")
        == "not installed (streambox profile)"
    )
    assert (
        _harness._doctor_skip_detail(by_name["check_spend_cap"], "streambox")
        == "not installed (streambox profile)"
    )
    # The other 4 voice checks self-gate instead — see test_doctor_voice.py.
    for name in (
        "check_provider_importable", "check_voice_provider_ids_manifest",
        "check_tool_packs", "check_pricing",
    ):
        assert not _harness._doctor_skip_detail(by_name[name], "streambox"), name
    assert _harness._doctor_skip_detail(
        by_name["check_openwakeword_model"],
        "streambox",
    )
    assert _harness._doctor_skip_detail(
        by_name["check_aec_bridge_running"],
        "streambox",
    )
    assert _harness._doctor_skip_detail(by_name["check_mic_capture"], "streambox")
    assert _harness._doctor_skip_detail(by_name["check_tts_open"], "streambox")
    # Cloud-integration rows the voice module also owns: a streambox has no
    # assistant, so these never register a tool either.
    for name in (
        "check_google_tokens", "check_google_routes",
        "check_home_assistant", "check_citibike",
        "check_subway", "check_bus",
    ):
        assert _harness._doctor_skip_detail(by_name[name], "streambox"), name
    assert not _harness._doctor_skip_detail(
        by_name["check_camilla_websocket"],
        "streambox",
    )
    assert not _harness._doctor_skip_detail(
        by_name["check_librespot"],
        "streambox",
    )
    assert not _harness._doctor_skip_detail(
        by_name["check_correction_web_service"],
        "streambox",
    )


def test_streambox_profile_doctor_keeps_local_audio_groups(monkeypatch):
    """`check_provider_key` is named individually in
    STREAMBOX_OMITTED_DOCTOR_CHECKS, not by its module — see that set's
    comment in _registry.py."""
    ran: list[str] = []

    def check_provider_key(_cfg):
        ran.append("voice")
        return doctor.CheckResult("provider key", "fail", "should not run")

    def check_mic_capture(_cfg):
        ran.append("mic")
        return doctor.CheckResult("mic capture", "fail", "should not run")

    def renderer_check(_cfg):
        ran.append("renderers")
        return doctor.CheckResult("librespot.service", "ok", "ran")

    def correction_check():
        ran.append("correction")
        return doctor.CheckResult("room correction service", "ok", "ran")

    monkeypatch.setattr(_harness, "read_install_profile", lambda: "streambox")
    monkeypatch.setattr(
        _harness,
        "registered_checks",
        lambda **_scope: [
            _reg(check_provider_key, module="voice", needs_cfg=True, label="provider key"),
            _reg(
                check_mic_capture,
                module="audio",
                needs_cfg=True,
                label="mic capture",
            ),
            _reg(
                renderer_check,
                module="renderers",
                needs_cfg=True,
                label="librespot.service",
            ),
            _reg(correction_check, module="correction"),
        ],
    )

    results = asyncio.run(doctor.run_async(SimpleNamespace()))

    assert ran == ["renderers", "correction"]
    assert [(r.name, r.status, r.reason) for r in results] == [
        ("provider key", "skipped", _harness.REASON_NOT_INSTALLED),
        ("mic capture", "skipped", _harness.REASON_NOT_INSTALLED),
        ("librespot.service", "ok", ""),
        ("room correction service", "ok", ""),
    ]


def test_run_async_parallelizes_blocking_checks_but_preserves_order(
    monkeypatch,
):
    active = 0
    max_active = 0
    lock = threading.Lock()

    def make_check(name: str, delay: float):
        def check():
            nonlocal active, max_active
            with lock:
                active += 1
                max_active = max(max_active, active)
            time.sleep(delay)
            with lock:
                active -= 1
            return doctor.CheckResult(name, "ok", "ran")

        return check

    monkeypatch.setattr(_harness, "read_install_profile", lambda: "full")
    monkeypatch.setattr(
        _harness,
        "registered_checks",
        lambda **_scope: [
            _reg(make_check(name, 0.15)) for name in "abcdef"
        ],
    )

    results = asyncio.run(doctor.run_async(SimpleNamespace(), max_concurrency=3))

    assert [r.name for r in results] == ["a", "b", "c", "d", "e", "f"]
    assert max_active == 3


_SCHEMA_TYPES = {
    "object": dict, "array": list, "string": str, "boolean": bool,
    "null": type(None),
}


def _is_type(value, name: str) -> bool:
    if name in ("integer", "number"):
        kinds = int if name == "integer" else (int, float)
        return isinstance(value, kinds) and not isinstance(value, bool)
    return isinstance(value, _SCHEMA_TYPES[name])


def _schema_errors(value, schema: dict, root: dict, path: str = "$"):
    """The JSON Schema keywords report.schema.json uses. Any other keyword
    fails, so the schema cannot outgrow what this checks."""
    if "$ref" in schema:
        schema = root["$defs"][schema["$ref"].rsplit("/", 1)[-1]]
    assert set(schema) <= {
        "$schema", "$defs", "title", "type", "required", "properties",
        "additionalProperties", "items", "enum",
    }, schema
    types = schema.get("type")
    if types is not None:
        names = types if isinstance(types, list) else [types]
        if not any(_is_type(value, t) for t in names):
            yield f"{path}: {value!r} is not {types}"
            return
    if "enum" in schema and value not in schema["enum"]:
        yield f"{path}: {value!r} not in {schema['enum']}"
    if isinstance(value, dict):
        for key in schema.get("required", ()):
            if key not in value:
                yield f"{path}: missing {key}"
        props = schema.get("properties", {})
        extra = schema.get("additionalProperties", True)
        for key, item in value.items():
            if key in props:
                yield from _schema_errors(item, props[key], root, f"{path}.{key}")
            elif extra is False:
                yield f"{path}: unexpected {key}"
            elif isinstance(extra, dict):
                yield from _schema_errors(item, extra, root, f"{path}.{key}")
    if isinstance(value, list) and "items" in schema:
        for i, item in enumerate(value):
            yield from _schema_errors(item, schema["items"], root, f"{path}[{i}]")


def test_the_report_follows_its_schema_and_a_failed_root_blocks_its_dependent(
    monkeypatch,
):
    """See ADR-0488: a row whose `needs=` row failed is skipped unrun, names
    its cause, and the cause sorts ahead of the other fails."""
    def check_other():
        return CheckResult("other", "fail", "broke", reason="other_broke")

    def check_root():
        return CheckResult("root", "fail", "down", reason="root_down")

    def check_dependent():
        raise AssertionError("a blocked row must not run")

    def check_fine():
        return CheckResult(
            "fine", "ok", "up", evidence={"age_ms": 12}, unit="x.service",
        )

    monkeypatch.setattr(_harness, "read_install_profile", lambda: "full")
    monkeypatch.setattr(_harness, "registered_checks", lambda **_scope: [
        _reg(check_other, module="voice"),
        _reg(check_root, module="audio"),
        _reg(check_dependent, module="audio", needs=("check_root",)),
        _reg(check_fine, module="audio"),
    ])
    results = asyncio.run(doctor.run_async(SimpleNamespace()))
    _evidence.evidence.seed("units", {"jasper-fanin.service": {
        "n_restarts": 2, "active_enter_timestamp_monotonic": 5_000_000,
    }})

    report = _cli._json_payload(results, duration_sec=1.0)

    schema = json.loads(
        (ROOT / "jasper/cli/doctor/report.schema.json").read_text(),
    )
    assert list(_schema_errors(report, schema, schema)) == []
    rows = report["results"]
    assert [(r["id"], r["module"], r["status"]) for r in rows] == [
        ("check_root", "audio", "fail"),
        ("check_other", "voice", "fail"),
        ("check_dependent", "audio", "skipped"),
        ("check_fine", "audio", "ok"),
    ]
    assert rows[2]["reason"] == doctor_contract.REASON_BLOCKED
    assert rows[2]["evidence"] == {"blocked_by": "check_root"}
    assert report["header"]["units"]["jasper-fanin.service"]["n_restarts"] == 2


def test_run_async_serializes_checks_in_same_exclusive_group(monkeypatch):
    active = 0
    max_active = 0
    lock = threading.Lock()

    def exclusive(name: str):
        def check():
            nonlocal active, max_active
            with lock:
                active += 1
                max_active = max(max_active, active)
            time.sleep(0.05)
            with lock:
                active -= 1
            return doctor.CheckResult(name, "ok", "ran")

        return check

    def ordinary():
        time.sleep(0.05)
        return doctor.CheckResult("c", "ok", "ran")

    monkeypatch.setattr(_harness, "read_install_profile", lambda: "full")
    monkeypatch.setattr(
        _harness,
        "registered_checks",
        lambda **_scope: [
            _reg(exclusive("a"), exclusive_group="audio-probe"),
            _reg(exclusive("b"), exclusive_group="audio-probe"),
            _reg(ordinary),
        ],
    )

    results = asyncio.run(doctor.run_async(SimpleNamespace(), max_concurrency=3))

    assert [r.name for r in results] == ["a", "b", "c"]
    assert max_active == 1


@pytest.mark.parametrize(
    "run_guard, slow_row_guard",
    [(1.0, 30.0), (15.0, 30.0), (60.0, 60.0)],
    ids=["shorter-run-guard", "default-run-guard", "longer-run-guard"],
)
def test_a_rows_own_guard_is_a_floor_under_the_run_guard(
    monkeypatch, run_guard, slow_row_guard,
):
    """A row registered with ``timeout_s`` never runs under less than it and
    still takes a longer run guard; a row without one runs under the run's."""
    guards: dict[str, float] = {}

    async def record(runnable, timeout):
        guards[runnable.name] = timeout
        return doctor.CheckResult(runnable.name, "ok")

    def plain():
        raise AssertionError("the guard is read, not the check")

    def slow():
        raise AssertionError("the guard is read, not the check")

    monkeypatch.setattr(_harness, "_run_runnable_with_timeout", record)
    monkeypatch.setattr(_harness, "read_install_profile", lambda: "full")
    monkeypatch.setattr(
        _harness,
        "registered_checks",
        lambda **_scope: [_reg(plain), _reg(slow, timeout_s=30.0)],
    )

    asyncio.run(doctor.run_async(SimpleNamespace(), check_timeout=run_guard))

    assert guards == {"plain": run_guard, "slow": slow_row_guard}


def _summary_line(results, capsys) -> tuple[int, str]:
    exit_code = doctor.render(results)
    lines = [ln for ln in capsys.readouterr().out.splitlines() if ln.strip()]
    # render() prints the summary directly under the "jasper-doctor" header,
    # above the table (SYS-2) — it is the second non-blank line.
    return exit_code, lines[1]


def test_summary_never_calls_a_silent_speaker_non_critical(capsys):
    """#2471: the household hears nothing — that is not "non-critical"."""

    exit_code, line = _summary_line(
        [
            doctor.CheckResult("transit", "warn", "no MTA key", reason="mta_key_missing"),
            doctor.CheckResult(
                "active speaker runtime graph",
                "warn",
                "parked silent",
                speaker_silent=True,
                reason="graph_parked",
            ),
        ],
        capsys,
    )

    assert exit_code == 0
    assert "the speaker is silent" in line
    assert "non-critical" not in line
    assert "2 warning(s)" in line


def test_summary_still_calls_cosmetic_warnings_non_critical(capsys):
    """The inverse half: with nothing silent, the old wording is correct."""

    exit_code, line = _summary_line(
        [doctor.CheckResult("transit", "warn", "no MTA key", reason="mta_key_missing")],
        capsys,
    )

    assert exit_code == 0
    assert line.endswith("1 warning(s) — non-critical.\x1b[0m")
    assert "silent" not in line


def test_summary_names_the_silence_alongside_a_failure(capsys):
    """A fail does not excuse burying it: "1 failed" says nothing about sound."""

    exit_code, line = _summary_line(
        [
            doctor.CheckResult("nginx", "fail", "down", reason="nginx_down"),
            doctor.CheckResult(
                "blockers", "warn", "parked",
                speaker_silent=True, reason="blockers_parked",
            ),
        ],
        capsys,
    )

    assert exit_code == 1
    assert "1 failed" in line
    assert "the speaker is silent" in line


def test_summary_stays_green_when_nothing_is_wrong(capsys):
    exit_code, line = _summary_line(
        [doctor.CheckResult("nginx", "ok", "up")], capsys
    )

    assert exit_code == 0
    assert "all checks passed." in line
    assert "silent" not in line


def test_a_silent_failure_alone_does_not_count_itself_among_the_warnings(capsys):
    """The `fail` half of the contract, which was unpinned and wrong."""

    exit_code, line = _summary_line(
        [
            doctor.CheckResult(
                "graph", "fail", "unsafe",
                speaker_silent=True, reason="graph_unsafe",
            )
        ],
        capsys,
    )

    assert exit_code == 1
    assert "the speaker is silent" in line
    assert "of them" not in line
    # The counts stay behind the fact, and stay literal.
    assert "1 failed, 0 warning(s)" in line


def test_a_silent_failure_does_not_pin_its_silence_on_a_cosmetic_warning(capsys):
    """The misattribution cell: the silence belongs to the FAIL, not the warn."""

    exit_code, line = _summary_line(
        [
            doctor.CheckResult(
                "graph", "fail", "unsafe",
                speaker_silent=True, reason="graph_unsafe",
            ),
            doctor.CheckResult("transit", "warn", "no MTA key", reason="mta_key_missing"),
        ],
        capsys,
    )

    assert exit_code == 1
    assert line.endswith(
        "the speaker is silent — 1 failed, 1 warning(s).\x1b[0m"
    )
    assert "of them" not in line


def test_render_puts_the_verdict_above_the_table_sorted_worst_first(capsys):
    """SYS-2: the verdict leads the report, and rows sort fail, warn, ok."""
    results = [
        CheckResult("alpha", "ok", "up"),
        CheckResult("bravo", "fail", "down", reason="bravo_down"),
        CheckResult("charlie", "warn", "flaky", reason="charlie_flaky"),
    ]

    doctor.render(list(results), all_rows=True)
    lines = [ln for ln in capsys.readouterr().out.splitlines() if ln.strip()]

    row_index = {
        name: next(i for i, ln in enumerate(lines) if name in ln)
        for name in ("alpha", "bravo", "charlie")
    }
    summary_index = next(
        i for i, ln in enumerate(lines) if "1 failed" in ln
    )
    assert summary_index < min(row_index.values())
    assert row_index["bravo"] < row_index["charlie"] < row_index["alpha"]


def test_an_ok_result_cannot_claim_the_speaker_is_silent():
    """`speaker_silent` is warn/fail-only, enforced at construction.
    See ADR-0233."""
    with pytest.raises(ValueError):
        CheckResult("graph", "ok", "legal", speaker_silent=True)
    with pytest.raises(ValueError):
        CheckResult("graph", "skipped", "not applicable", speaker_silent=True)


def test_a_warn_or_fail_without_a_reason_is_rejected():
    """Every warn/fail carries a machine-stable reason (ADR-0233 rule 3)."""
    with pytest.raises(ValueError):
        CheckResult("graph", "warn", "something")
    with pytest.raises(ValueError):
        CheckResult("graph", "fail", "something")
    # ok/skipped rows may omit it.
    assert CheckResult("graph", "ok", "fine").reason == ""
    assert CheckResult("graph", "skipped", "n/a").reason == ""


def test_an_unknown_status_is_rejected():
    with pytest.raises(ValueError):
        CheckResult("graph", "green", "fine")


# ================== the root-fidelity /system/diagnostics capture path ========
#
# jasper-doctor is a root tool and jasper-control is non-root, so running the
# doctor in-process from jasper-control makes ~7 hardware checks fail on
# permissions (false red on the dashboard). The report is produced by the root
# jasper-doctor-json.service oneshot (started via jasper-control's polkit
# manage-units grant), which writes JSON to a group-readable file
# jasper-control serves.

ROOT = Path(__file__).resolve().parents[1]
UNIT = ROOT / "deploy/systemd/jasper-doctor-json.service"


def test_render_json_out_writes_0640_and_returns_zero(tmp_path):
    """`--out` writes the report atomically at 0640 (group-readable, not world)
    and returns 0 — a "report with failures" must not flip the oneshot to
    `failed`, since the failures are inside the JSON."""
    results = [
        CheckResult("ok-check", "ok", "fine"),
        CheckResult("bad-check", "fail", "broken", reason="thing_broken"),
    ]
    out = tmp_path / "result.json"
    rc = render_json(results, out_path=str(out))

    assert rc == 0, "out-path render must return 0 even with failing checks"
    mode = stat.S_IMODE(os.stat(out).st_mode)
    assert mode == 0o640, f"expected 0640 group-readable, got {oct(mode)}"
    import json
    payload = json.loads(out.read_text())
    assert payload["fails"] == 1
    assert {r["name"] for r in payload["results"]} == {"ok-check", "bad-check"}


def test_render_json_stdout_keeps_exit_semantics(capsys):
    """Without --out, the operator CLI contract is unchanged: exit 1 on a fail."""
    assert render_json([CheckResult("x", "fail", "", reason="broke")]) == 1
    assert render_json([CheckResult("x", "warn", "", reason="iffy")]) == 0
    assert render_json([CheckResult("x", "ok", "")]) == 0


def test_oneshot_unit_runs_doctor_with_out():
    assert UNIT.is_file(), f"missing {UNIT}"
    lines = [ln.strip() for ln in UNIT.read_text(encoding="utf-8").splitlines()]
    settings: dict[str, str] = {}
    for line in lines:
        if line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        settings[key] = value
    assert settings["Type"] == "oneshot"
    # root (no User=) for full fidelity; Group=jasper so the result is readable.
    assert "User" not in settings, (
        "the doctor oneshot must run as root (no User=) for full-fidelity checks"
    )
    assert settings["Group"] == "jasper"
    # The writer's --out and the reader's default are one path: rename one
    # only and /system/diagnostics stats a file nothing writes.
    from jasper.platform.doctor_contract import DOCTOR_RESULT_PATH

    # --probe: the System page's report runs every check (ADR-0488).
    assert settings["ExecStart"].endswith(
        f"jasper-doctor --probe --json --out {DOCTOR_RESULT_PATH}"
    )
    # Bounded so a wedged probe cannot leave the oneshot activating forever,
    # and capped so a runaway one cannot join a global OOM cascade.
    assert int(settings["TimeoutStartSec"]) > 0
    assert settings["MemoryMax"].endswith("M")
    # On-demand only — never enabled (no [Install] section header).
    assert "[Install]" not in lines


def test_oneshot_in_managed_units_and_polkit_allowlist():
    """The non-root jasper-control `systemctl start`s the oneshot — so it must be
    in MANAGED_UNITS (and therefore the polkit allowlist, pinned set-equal by
    test_polkit_jasper_control)."""
    assert "jasper-doctor-json.service" in MANAGED_UNITS



def _main_json(monkeypatch, capsys, argv, *, from_env, run_async):
    """Drive `main()` down the full-profile JSON path; `(exit code, payload)`."""
    monkeypatch.setattr(_cli, "_load_env_files", lambda: None)
    monkeypatch.setattr(_cli, "read_install_profile", lambda: "full")
    monkeypatch.setattr(Config, "from_env", staticmethod(from_env))
    monkeypatch.setattr(_cli, "run_async", run_async)
    monkeypatch.setattr(sys, "argv", ["jasper-doctor", *argv, "--json"])

    with pytest.raises(SystemExit) as exit_info:
        doctor.main()

    return exit_info.value.code, json.loads(capsys.readouterr().out)


async def _one_core_row(_cfg, **_scope):
    return [doctor.CheckResult("required units active", "ok", "ran")]


@pytest.mark.parametrize("argv, core_only", [([], False), (["--core"], True)])
def test_core_flag_reaches_the_harness_and_keeps_json(
    monkeypatch, capsys, argv, core_only,
):
    """`--core` is a scope, not a second code path: the same harness call, the
    same JSON report, one flag through."""
    seen: dict[str, object] = {}

    async def fake_run_async(cfg, **scope):
        seen.update(scope)
        return await _one_core_row(cfg, **scope)

    code, payload = _main_json(
        monkeypatch, capsys, argv,
        from_env=lambda: SimpleNamespace(), run_async=fake_run_async,
    )

    assert code == 0
    assert seen["core_only"] is core_only
    assert payload["fails"] == 0
    assert [row["name"] for row in payload["results"]] == ["required units active"]


def test_core_scope_does_not_build_the_voice_config(monkeypatch, capsys):
    """A full box that has not been through /assistant/voice/ has no provider, so
    `Config.from_env()` raises — and every --core check is `needs_cfg=False`,
    so the deploy subset must never build it (ADR-0233 rule 5)."""

    def unconfigured():
        raise VoiceProviderNotConfigured("no provider")

    code, payload = _main_json(
        monkeypatch, capsys, ["--core"],
        from_env=unconfigured, run_async=_one_core_row,
    )

    assert code == 0
    assert [row["name"] for row in payload["results"]] == [
        "required units active"
    ]
    assert _shared.REASON_CONFIG_ERROR not in {
        row["reason"] for row in payload["results"]
    }


def test_a_box_with_no_voice_provider_still_reports_its_audio_path(
    monkeypatch, capsys,
):
    def unconfigured():
        raise VoiceProviderNotConfigured("no provider")

    def check_disk():
        return CheckResult("disk", "ok")

    def check_camilla(cfg):
        return CheckResult("camilla", "ok", evidence={"port": cfg.camilla_port})

    def check_provider_key(cfg):
        raise AssertionError(cfg)

    monkeypatch.delenv("JASPER_CAMILLA_PORT", raising=False)
    monkeypatch.setattr(_harness, "read_install_profile", lambda: "full")
    monkeypatch.setattr(_harness, "registered_checks", lambda **_scope: [
        _reg(check_provider_key, module="voice", needs_cfg=True, label="provider key"),
        _reg(check_disk),
        _reg(check_camilla, module="audio_runtime_camilla", needs_cfg=True),
    ])
    code, payload = _main_json(
        monkeypatch, capsys, [],
        from_env=unconfigured, run_async=_harness.run_async,
    )

    assert code == 1
    config_row, *rows = payload["results"]
    assert (config_row["status"], config_row["reason"]) == (
        "fail", _shared.REASON_CONFIG_ERROR,
    )
    assert {row["name"]: (row["status"], row["evidence"]) for row in rows} == {
        "provider key": ("skipped", {"blocked_by": config_row["id"]}),
        "disk": ("ok", {}),
        "camilla": ("ok", {"port": 1234}),
    }


def test_only_flag_reaches_the_harness(monkeypatch, capsys):
    """`--only` threads the module name into the harness the same way
    `--core` threads a bool, and the run it produces is exactly the
    registry's own filtered slice — not a display-side narrowing."""

    async def fake_run_async(cfg, **scope):
        return [
            CheckResult(_harness._registered_check_name(entry), "ok", "ran")
            for entry in doctor.registered_checks(only=scope.get("only"))
        ]

    code, payload = _main_json(
        monkeypatch, capsys, ["--only", "renderers"],
        from_env=lambda: SimpleNamespace(), run_async=fake_run_async,
    )

    assert code == 0
    expected = {
        _harness._registered_check_name(entry)
        for entry in doctor.registered_checks(only="renderers")
    }
    assert expected and {row["name"] for row in payload["results"]} == expected


def test_only_rejects_a_module_the_roster_does_not_name(monkeypatch):
    monkeypatch.setattr(sys, "argv", ["jasper-doctor", "--only", "bogus"])

    with pytest.raises(SystemExit) as exit_info:
        doctor.main()

    assert exit_info.value.code != 0


def test_only_outside_core_is_rejected_before_running(monkeypatch):
    """`network` is a real module but not in CORE_MODULES: --only network
    --core must not silently run zero checks and report success (#4253)."""
    monkeypatch.setattr(
        sys, "argv", ["jasper-doctor", "--only", "network", "--core"],
    )

    with pytest.raises(SystemExit) as exit_info:
        doctor.main()

    assert exit_info.value.code != 0


def test_only_voice_on_streambox_yields_skipped_rows_not_an_empty_run(
    monkeypatch,
):
    """voice is a real, valid module — --only voice must still produce
    voice's rows on a streambox with no accessory paired, every one
    `skipped`, never a silent zero-row run."""
    # run_async() itself calls evidence.reset(), so a pre-seeded memo will
    # not survive to when the checks run — patch the underlying readers.
    monkeypatch.setattr(_harness, "read_install_profile", lambda: "streambox")
    monkeypatch.setattr(_shared, "read_install_profile", lambda: "streambox")
    monkeypatch.setattr(
        mic_presence_module, "read_mic_presence",
        lambda *a, **kw: MicPresence(present=False),
    )
    cfg = _cli._doctor_config_from_env("streambox")

    results = asyncio.run(doctor.run_async(cfg, only="voice"))

    assert results
    assert all(r.status == "skipped" for r in results)
    assert {r.reason for r in results} == {
        _harness.REASON_NOT_INSTALLED,
        doctor_voice.REASON_VOICE_UNIT_NOT_FULL_PROFILE,
        doctor_voice.REASON_MANIFEST_NOT_RENDERED,
    }


def test_the_default_view_keeps_the_full_run_summary(capsys):
    """The default view narrows only the printed rows: the summary counts
    (here, the deploy.health event's) still reflect every row."""
    results = [
        CheckResult("a", "ok", "up"),
        CheckResult("b", "warn", "flaky", reason="b_flaky"),
        CheckResult("c", "fail", "down", reason="c_down"),
    ]

    code = doctor.render(list(results), core=True)
    [health_line] = [
        line for line in capsys.readouterr().out.splitlines()
        if line.startswith("event=deploy.health ")
    ]

    assert code == 1
    assert dict(kv.split("=", 1) for kv in health_line.split()[1:]) == {
        "status": "fail", "fail": "1", "warn": "1", "rows": "3",
        "speaker_silent": "false",
    }


def test_a_header_source_that_raises_keeps_the_deploy_verdict(
    monkeypatch, capsys,
):
    """The deploy reads `event=deploy.health` as its verdict (ADR-0248); a
    broken header source must not take that line or the exit code with it."""
    def broken(_path):
        raise UnicodeDecodeError("utf-8", b"\xff", 0, 1, "bad")

    monkeypatch.setattr(_cli, "read_env_file", broken)
    results = [CheckResult("c", "fail", "down", reason="c_down")]

    code = doctor.render(list(results), core=True)

    assert code == 1
    assert any(
        line.startswith("event=deploy.health status=fail ")
        for line in capsys.readouterr().out.splitlines()
    )
    assert _cli._header(results)["sha"] is None


@pytest.mark.parametrize(
    "all_rows, shown",
    [(False, {"charlie", "delta"}), (True, {"alpha", "bravo", "charlie", "delta"})],
    ids=["default-failing-rows", "all"],
)
def test_the_human_view_prints_failing_rows_unless_all(capsys, all_rows, shown):
    """See ADR-0488 decision 6: ok and skipped rows print only with --all."""
    results = [
        CheckResult("alpha", "ok", "up"),
        CheckResult("bravo", "skipped", "not installed", reason="not_installed"),
        CheckResult("charlie", "fail", "down", reason="c_down"),
        CheckResult("delta", "warn", "flaky", reason="d_flaky"),
    ]

    doctor.render(list(results), all_rows=all_rows)
    out = capsys.readouterr().out

    assert {r.name for r in results if r.name in out} == shown


@pytest.mark.parametrize(
    "scope, ran, not_run",
    [
        ({}, {"check_cheap", "check_core_cheap", "check_needs_probe"}, 2),
        ({"probe": True}, {
            "check_cheap", "check_probe", "check_core_cheap", "check_core_probe",
            "check_needs_probe",
        }, 0),
        ({"core_only": True}, {"check_core_cheap", "check_core_probe"}, 0),
        ({"only": "env"}, {
            "check_cheap", "check_probe", "check_core_cheap", "check_core_probe",
            "check_needs_probe",
        }, 0),
    ],
    ids=["default", "probe", "core", "only-a-module"],
)
def test_the_default_run_leaves_probes_out_and_counts_them(
    monkeypatch, scope, ran, not_run,
):
    """See ADR-0488 decisions 6 and 7: the default run skips probe checks and
    the header counts them; `--probe` runs them; `--core` runs its probes
    without it; `--only` runs every row of its module. A row that `needs=`
    an unrun probe still runs."""
    def row(name):
        def check():
            return CheckResult(name, "ok")
        check.__name__ = name
        return check

    entries = [
        _reg(row("check_cheap")),
        _reg(row("check_probe"), probe=True),
        _reg(row("check_core_cheap"), core=True),
        _reg(row("check_core_probe"), core=True, probe=True),
        _reg(row("check_needs_probe"), needs=("check_probe",)),
    ]
    monkeypatch.setattr(_harness, "read_install_profile", lambda: "full")
    monkeypatch.setattr(
        _harness, "registered_checks",
        lambda *, core_only=False, only=None: [
            e for e in entries if e.core or not core_only
        ],
    )

    results = asyncio.run(doctor.run_async(SimpleNamespace(), **scope))

    assert {r.id for r in results} == ran
    assert _cli._header(results)["probes_not_run"] == not_run


@pytest.mark.parametrize(
    "results, core, fields",
    [
        (
            [CheckResult("a", "ok", "up")],
            True,
            {
                "status": "ok", "fail": "0", "warn": "0", "rows": "1",
                "speaker_silent": "false",
            },
        ),
        (
            [
                CheckResult("a", "fail", "down", reason="a_down"),
                CheckResult(
                    "b", "warn", "parked",
                    speaker_silent=True, reason="b_parked",
                ),
            ],
            True,
            {
                "status": "fail", "fail": "1", "warn": "1", "rows": "2",
                "speaker_silent": "true",
            },
        ),
        ([CheckResult("a", "ok", "up")], False, None),
    ],
    ids=["core-green", "core-one-fail", "full-doctor-stays-quiet"],
)
def test_core_text_mode_emits_one_deploy_health_event(
    capsys, results, core, fields,
):
    """The deploy reads this line as its verdict (ADR-0248). Only --core
    emits it, so the dashboard's full report is unchanged."""
    doctor.render(results, core=core)

    lines = [
        line for line in capsys.readouterr().out.splitlines()
        if line.startswith("event=deploy.health ")
    ]
    if fields is None:
        assert lines == []
        return
    assert len(lines) == 1
    assert dict(kv.split("=", 1) for kv in lines[0].split()[1:]) == fields


def test_a_hung_blocking_check_does_not_hold_the_run(monkeypatch):
    """A row past its guard reports timed out, and the run returns without
    waiting for the stuck thread (asyncio.run joins executor threads for up
    to 300 s at shutdown)."""
    release = threading.Event()

    def hung():
        release.wait(10)
        return doctor.CheckResult("hung", "ok")

    monkeypatch.setattr(_harness, "read_install_profile", lambda: "full")
    monkeypatch.setattr(_harness, "registered_checks", lambda **_scope: [_reg(hung)])

    started = time.monotonic()
    try:
        results = asyncio.run(
            doctor.run_async(SimpleNamespace(), check_timeout=0.1)
        )
        elapsed = time.monotonic() - started
    finally:
        release.set()

    assert [(r.status, r.reason) for r in results] == [
        ("fail", _shared.REASON_CHECK_TIMED_OUT),
    ]
    assert elapsed < 5
