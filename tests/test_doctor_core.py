# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Unit tests for the jasper-doctor core domain."""

import asyncio
import json
import re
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

ROOT = Path(__file__).resolve().parents[1]


def _entry(name: str, result: object = None, *, module: str = "env", **registration) -> RegisteredCheck:
    """One registry entry whose check returns, raises or calls ``result``; None is an ok row."""
    def check(*cfg):
        if isinstance(result, Exception):
            raise result
        if callable(result):
            return result(*cfg)
        return result or CheckResult(name, "ok", "ran")

    async def check_async(*cfg):
        return check(*cfg)

    func = check_async if registration.get("is_async") else check
    func.__name__ = name
    return RegisteredCheck(module=module, func=func, **registration)


@pytest.fixture
def run(monkeypatch):
    """Run stub registry entries through the real harness."""
    def go(*entries: RegisteredCheck, cfg=None, profile: str = "full", **scope) -> list[CheckResult]:
        monkeypatch.setattr(_harness, "read_install_profile", lambda: profile)
        monkeypatch.setattr(
            _harness, "registered_checks",
            lambda *, core_only=False, only=None: [e for e in entries if e.core or not core_only])
        return asyncio.run(doctor.run_async(cfg or SimpleNamespace(), **scope))
    return go


def _rows(results: list[CheckResult]) -> list[tuple]:
    return [(r.name, r.status, r.reason) for r in results]


# --- the harness ---------------------------------------------------------------------------


@pytest.mark.parametrize("is_async", [False, True])
def test_a_check_that_raises_is_a_failed_row_without_its_secrets(run, is_async):
    error = RuntimeError(
        "refresh_token=super-secret-refresh Bearer super-secret-access-token sk-super-secret-openai-key")
    labelled, unlabelled = run(
        _entry("check_a", error, is_async=is_async, label="a label"), _entry("check_its_own_name", error))

    assert _rows([labelled, unlabelled]) == [
        ("a label", "fail", _shared.REASON_CHECK_CRASHED), ("its own name", "fail", _shared.REASON_CHECK_CRASHED)]
    assert "super-secret" not in labelled.detail
    assert "refresh_token=<redacted>" in labelled.detail
    assert labelled.detail.count("<redacted>") == 3


def test_a_row_redacts_a_credential_a_check_left_in_it():
    """Every row passes here on its way to --json and /system/diagnostics."""
    result = CheckResult(
        "some check", "warn", "found OPENAI_API_KEY=sk-live-abc123 in environment", reason="some_reason",
        evidence={"env_line": "OPENAI_API_KEY=sk-live-abc123", "age_ms": 5})

    assert (result.status, result.reason, result.evidence["age_ms"]) == ("warn", "some_reason", 5)
    assert "<redacted>" in result.detail
    assert "sk-live-abc123" not in result.detail + result.evidence["env_line"]


def test_a_streambox_runs_only_the_rows_of_parts_it_has(run):
    must_not_run = AssertionError("a row of a part that is not installed ran")
    results = run(
        _entry("check_env_file"),
        _entry("check_wake", must_not_run, module="wake", needs_cfg=True, label="wake model"),
        # Omitted by name, because its module is not.
        _entry("check_provider_key", must_not_run, module="voice", needs_cfg=True, label="provider key"),
        _entry("check_mic_capture", must_not_run, module="audio", needs_cfg=True, label="mic capture"),
        _entry("check_renderer", module="renderers", needs_cfg=True, label="librespot.service"),
        _entry("check_web", module="web"),
        profile="streambox",
    )
    skipped = ("skipped", _harness.REASON_NOT_INSTALLED)
    assert _rows(results) == [
        ("check_env_file", "ok", ""), ("wake model", *skipped), ("provider key", *skipped),
        ("mic capture", *skipped), ("check_renderer", "ok", ""), ("check_web", "ok", "")]


def test_the_rows_a_streambox_omits():
    """The other voice checks gate themselves: see test_doctor_voice.py."""
    entries = doctor.registered_checks()
    assert [e.id for e in entries if e.id.endswith("_module_import")] == []
    omitted = {e.id: e.module for e in entries if _harness._doctor_skip_detail(e, "streambox")}
    assert not any(_harness._doctor_skip_detail(e, "full") for e in entries)

    whole = {"cues", "wake", "aec"}
    assert {e.id for e in entries if e.module in whole} <= set(omitted)
    assert {check for check, module in omitted.items() if module not in whole} == {
        "check_mic_card_matches_config", "check_mic_capture", "check_tts_open",
        "check_provider_key", "check_spend_cap", "check_google_tokens", "check_google_routes",
        "check_home_assistant", "check_citibike", "check_subway", "check_bus"}


def test_blocking_checks_run_side_by_side_up_to_the_limit_and_keep_their_order(run):
    together = threading.Barrier(3)
    lock = threading.Lock()
    active, most = 0, 0

    def check():
        nonlocal active, most
        with lock:
            active += 1
            most = max(most, active)
        time.sleep(0.05)  # else a check over the limit starts too late to be counted
        together.wait(10)
        with lock:
            active -= 1
        together.wait(10)
        return CheckResult("row", "ok")

    results = run(*(_entry(name, check) for name in "abcdef"), max_concurrency=3)

    assert [r.id for r in results] == list("abcdef")
    assert {r.status for r in results} == {"ok"}
    assert most == 3


def test_checks_of_one_exclusive_group_never_overlap(run):
    lock = threading.Lock()

    def check():
        assert lock.acquire(blocking=False)
        time.sleep(0.05)
        lock.release()
        return CheckResult("probe", "ok")

    results = run(
        _entry("a", check, exclusive_group="audio-probe"), _entry("b", check, exclusive_group="audio-probe"),
        _entry("c"), max_concurrency=3)

    assert [(r.id, r.status) for r in results] == [("a", "ok"), ("b", "ok"), ("c", "ok")]


@pytest.mark.parametrize(("run_guard", "slow_row_guard"), [(1.0, 30.0), (15.0, 30.0), (60.0, 60.0)])
def test_a_rows_own_guard_is_a_floor_under_the_run_guard(run, monkeypatch, run_guard, slow_row_guard):
    guards: dict[str, float] = {}

    async def record(runnable, timeout):
        guards[runnable.name] = timeout
        return CheckResult(runnable.name, "ok")

    monkeypatch.setattr(_harness, "_run_runnable_with_timeout", record)
    run(_entry("plain"), _entry("slow", timeout_s=30.0), check_timeout=run_guard)

    assert guards == {"plain": run_guard, "slow": slow_row_guard}


def test_a_hung_blocking_check_does_not_hold_the_run(run):
    """``asyncio.run`` joins executor threads for up to 300 s at shutdown."""
    release = threading.Event()
    started = time.monotonic()
    try:
        [result] = run(_entry("hung", lambda: release.wait(10)), check_timeout=0.1)
        elapsed = time.monotonic() - started
    finally:
        release.set()

    assert (result.status, result.reason) == ("fail", _shared.REASON_CHECK_TIMED_OUT)
    assert elapsed < 5


@pytest.mark.parametrize(("scope", "ran", "not_run"), [
    ({}, "cheap core_cheap needs_probe", 2),
    ({"probe": True}, "cheap probe core_cheap core_probe needs_probe", 0),
    ({"core_only": True}, "core_cheap core_probe", 0),
    ({"only": "env"}, "cheap probe core_cheap core_probe needs_probe", 0),
], ids=["default", "probe", "core", "only-a-module"])
def test_the_default_run_leaves_probes_out_and_counts_them(run, scope, ran, not_run):
    """See ADR-0488 decisions 6 and 7. A row that needs a probe which did not run still runs."""
    results = run(
        _entry("cheap"), _entry("probe", probe=True), _entry("core_cheap", core=True),
        _entry("core_probe", core=True, probe=True), _entry("needs_probe", needs=("probe",)), **scope)

    assert " ".join(r.id for r in results) == ran
    assert _cli._header(results)["probes_not_run"] == not_run


def test_only_voice_on_a_streambox_gives_skipped_rows_not_an_empty_run(monkeypatch):
    # run_async() resets the evidence memo, so a seeded value would not last.
    monkeypatch.setattr(_harness, "read_install_profile", lambda: "streambox")
    monkeypatch.setattr(_shared, "read_install_profile", lambda: "streambox")
    monkeypatch.setattr(mic_presence_module, "read_mic_presence", lambda *a, **kw: MicPresence(present=False))

    results = asyncio.run(doctor.run_async(_cli._doctor_config_from_env("streambox"), only="voice"))

    assert {(r.status, r.reason) for r in results} == {("skipped", reason) for reason in (
        _harness.REASON_NOT_INSTALLED, doctor_voice.REASON_VOICE_UNIT_NOT_FULL_PROFILE,
        doctor_voice.REASON_MANIFEST_NOT_RENDERED)}


# --- one row -------------------------------------------------------------------------------


@pytest.mark.parametrize(("status", "fields"), [
    # See ADR-0233.
    ("ok", {"speaker_silent": True}),
    ("skipped", {"speaker_silent": True}),
    ("warn", {}),
    ("fail", {}),
    ("green", {}),
])
def test_a_row_that_breaks_its_contract_cannot_be_built(status, fields):
    with pytest.raises(ValueError):
        CheckResult("graph", status, "detail", **fields)
    assert CheckResult("graph", "ok", "fine").reason == CheckResult("graph", "skipped", "n/a").reason == ""


# --- the two reports -----------------------------------------------------------------------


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


def test_the_report_follows_its_schema_and_a_failed_root_blocks_its_dependent(run):
    """See ADR-0488: a row whose `needs=` row failed is skipped unrun, names
    its cause, and the cause sorts ahead of the other fails."""
    results = run(
        _entry("check_other", CheckResult("other", "fail", "broke", reason="other_broke"), module="voice"),
        _entry("check_root", CheckResult("root", "fail", "down", reason="root_down"), module="audio"),
        _entry("check_dependent", AssertionError("a blocked row must not run"), module="audio", needs=("check_root",)),
        _entry("check_fine", CheckResult("fine", "ok", "up", evidence={"age_ms": 12}, unit="x.service"),
               module="audio"),
    )
    _evidence.evidence.seed("units", {"jasper-fanin.service": {
        "n_restarts": 2, "active_enter_timestamp_monotonic": 5_000_000,
    }})

    report = _cli._json_payload(results, duration_sec=1.0)

    schema = json.loads((ROOT / "jasper/cli/doctor/report.schema.json").read_text())
    assert list(_schema_errors(report, schema, schema)) == []
    rows = report["results"]
    assert [(r["id"], r["module"], r["status"]) for r in rows] == [
        ("check_root", "audio", "fail"), ("check_other", "voice", "fail"),
        ("check_dependent", "audio", "skipped"), ("check_fine", "audio", "ok")]
    assert (rows[2]["reason"], rows[2]["evidence"]) == (doctor_contract.REASON_BLOCKED, {"blocked_by": "check_root"})
    assert report["header"]["units"]["jasper-fanin.service"]["n_restarts"] == 2


_OK = CheckResult("alpha", "ok", "up")
_SKIPPED = CheckResult("bravo", "skipped", "not installed", reason="not_installed")
_FAIL = CheckResult("charlie", "fail", "down", reason="c_down", remedy="restart charlie")
_WARN = CheckResult("delta", "warn", "flaky", reason="d_flaky")
_SILENT_FAIL = CheckResult("echo", "fail", "unsafe", speaker_silent=True, reason="graph_unsafe")
_SILENT_WARN = CheckResult("foxtrot", "warn", "parked", speaker_silent=True, reason="graph_parked")


@pytest.mark.parametrize(("results", "code", "verdict", "shown"), [
    ([_OK], 0, "all checks passed.", []),
    ([_OK, _WARN], 0, "1 warning(s) — non-critical.", ["delta"]),
    # A household that hears nothing does not have a non-critical warning.
    ([_WARN, _SILENT_WARN], 0, "the speaker is silent — 2 warning(s).", ["delta", "foxtrot"]),
    ([_SILENT_WARN, _FAIL], 1, "the speaker is silent — 1 failed, 1 warning(s).", ["charlie", "foxtrot"]),
    ([_SILENT_FAIL], 1, "the speaker is silent — 1 failed, 0 warning(s).", ["echo"]),
    ([_WARN, _SILENT_FAIL], 1, "the speaker is silent — 1 failed, 1 warning(s).", ["echo", "delta"]),
    ([_OK, _SKIPPED, _WARN, _FAIL], 1, "1 failed, 1 warning(s).", ["charlie", "delta"]),
])
def test_the_printed_report_leads_with_its_verdict_and_sorts_worst_first(capsys, results, code, verdict, shown):
    """Only --core prints ``event=deploy.health``: the deploy reads it as its verdict (ADR-0248)."""
    def render(**flags) -> tuple[list[str], list[str]]:
        assert doctor.render(list(results), **flags) == code
        out = re.sub(r"\x1b\[\d+m", "", capsys.readouterr().out)
        return [line for line in out.split("\n") if line], re.findall(r"^  [✓!✗-] (\w+)", out, re.M)

    lines, named = render()
    assert (lines[:2], named) == (["jasper-doctor", verdict], shown)
    assert any("restart charlie" in line for line in lines) == (_FAIL in results)
    _, named = render(all_rows=True)
    assert named == [*shown, *(r.name for r in (_SKIPPED, _OK) if r in results)]
    lines, _ = render(core=True)
    count = [sum(r.status == status for r in results) for status in ("fail", "warn")]
    assert lines[1:3] == [
        f"event=deploy.health status={'fail' if code else 'ok'} fail={count[0]} warn={count[1]} "
        f"rows={len(results)} speaker_silent={'true' if 'silent' in verdict else 'false'}", verdict]


def test_a_header_source_that_raises_keeps_the_deploy_verdict(monkeypatch, capsys):
    monkeypatch.setattr(_cli, "read_env_file", lambda _path: bytes([255]).decode())

    assert doctor.render([_FAIL], core=True) == 1
    assert "event=deploy.health status=fail " in capsys.readouterr().out
    assert _cli._header([_FAIL])["sha"] is None


@pytest.mark.parametrize(("result", "code"), [(_FAIL, 1), (_WARN, 0), (_OK, 0)])
def test_the_json_report_keeps_its_exit_code_on_stdout_and_gives_0_for_a_file(tmp_path, capsys, result, code):
    """A failing row inside the file must not flip the unit that writes it to failed."""
    out = tmp_path / "result.json"
    assert render_json([result]) == code
    assert render_json([result], out_path=str(out)) == 0
    assert stat.S_IMODE(out.stat().st_mode) == 0o640
    for report in (json.loads(capsys.readouterr().out), json.loads(out.read_text())):
        assert (report["fails"], [row["name"] for row in report["results"]]) == (code, [result.name])


def test_oneshot_unit_runs_doctor_with_out():
    """jasper-control is not root, so this oneshot runs the checks for /system/diagnostics.
    Its start needs the managed-unit list, which the polkit allowlist follows."""
    assert "jasper-doctor-json.service" in MANAGED_UNITS
    unit = ROOT / "deploy/systemd/jasper-doctor-json.service"
    lines = [ln.strip() for ln in unit.read_text(encoding="utf-8").splitlines()]
    settings: dict[str, str] = {}
    for line in lines:
        if line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        settings[key] = value
    assert settings["Type"] == "oneshot"
    # root (no User=) for full fidelity; Group=jasper so the result is readable.
    assert "User" not in settings
    assert settings["Group"] == "jasper"
    # The writer's --out and the reader's default are one path: rename one
    # only and /system/diagnostics stats a file nothing writes.
    # --probe: the System page's report runs every check (ADR-0488).
    assert settings["ExecStart"].endswith(
        f"jasper-doctor --probe --json --out {doctor_contract.DOCTOR_RESULT_PATH}"
    )
    # Bounded so a wedged probe cannot leave the oneshot activating forever,
    # and capped so a runaway one cannot join a global OOM cascade.
    assert int(settings["TimeoutStartSec"]) > 0
    assert settings["MemoryMax"].endswith("M")
    # On-demand only — never enabled (no [Install] section header).
    assert "[Install]" not in lines


# --- the command ---------------------------------------------------------------------------


@pytest.fixture
def main(monkeypatch, capsys):
    """Drive ``main()``; gives the exit code, the JSON report and the scope the harness got."""
    def go(*argv: str, from_env=SimpleNamespace, profile: str = "full", rows=None):
        seen: dict = {}

        async def run_async(cfg, **scope):
            seen.update(scope, cfg=cfg)
            if isinstance(rows, Exception):
                raise rows
            return [CheckResult("one row", "ok", "ran")] if rows is None else await rows(cfg, **scope)

        monkeypatch.setattr(_cli, "_load_env_files", lambda: None)
        monkeypatch.setattr(_cli, "read_install_profile", lambda: profile)
        monkeypatch.setattr(Config, "from_env", staticmethod(from_env))
        monkeypatch.setattr(_cli, "run_async", run_async)
        monkeypatch.setattr(sys, "argv", ["jasper-doctor", *argv, "--json"])
        with pytest.raises(SystemExit) as exit_info:
            doctor.main()
        out = capsys.readouterr().out
        return exit_info.value.code, json.loads(out) if out else None, seen
    return go


def _no_provider():
    raise VoiceProviderNotConfigured("no provider")


@pytest.mark.parametrize(("argv", "given", "scope"), [
    ([], {}, {}),
    (["--probe"], {}, {"probe": True}),
    (["--only", "renderers"], {}, {"only": "renderers"}),
    # The deploy subset takes no Config, so a box without a provider can run it (ADR-0233 rule 5).
    (["--core"], {"from_env": _no_provider}, {"core_only": True}),
    # Nor does a streambox build the voice Config.
    ([], {"from_env": _no_provider, "profile": "streambox"}, {}),
], ids=["plain", "probe", "only", "core", "streambox"])
def test_the_flags_reach_the_harness(main, argv, given, scope):
    code, report, seen = main(*argv, **given)

    seen.pop("cfg")
    assert seen == {"core_only": False, "only": None, "probe": False, "config_row": None, **scope}
    assert (code, report["fails"], report["speaker_silent"]) == (0, 0, False)
    assert [(row["name"], row["status"]) for row in report["results"]] == [("one row", "ok")]


def test_a_crashed_run_is_still_a_json_report(main):
    code, report, _ = main(rows=RuntimeError("synthetic failure"))

    assert (code, report["fails"]) == (1, 1)
    assert [(row["name"], row["reason"]) for row in report["results"]] == [
        ("jasper-doctor", doctor.REASON_DOCTOR_CRASHED)]
    assert "synthetic failure" in report["error"]


@pytest.mark.parametrize("argv", [
    ["--only", "bogus"],
    # A real module without a core row: it must not run zero checks and report success (#4253).
    ["--only", "network", "--core"],
])
def test_only_refuses_a_module_it_cannot_run(main, argv):
    code, report, seen = main(*argv)
    assert (code, report, seen) == (2, None, {})


def test_a_box_with_no_voice_provider_still_reports_its_audio_path(main, monkeypatch):
    monkeypatch.delenv("JASPER_CAMILLA_PORT", raising=False)
    monkeypatch.setattr(_harness, "read_install_profile", lambda: "full")
    monkeypatch.setattr(_harness, "registered_checks", lambda **_scope: [
        _entry("check_provider_key", AssertionError(), module="voice", needs_cfg=True, label="provider key"),
        _entry("disk"),
        _entry("camilla", lambda cfg: CheckResult("camilla", "ok", evidence={"port": cfg.camilla_port}),
               module="audio_runtime_camilla", needs_cfg=True),
    ])
    code, report, _ = main(from_env=_no_provider, rows=_harness.run_async)

    config_row, *rows = report["results"]
    assert (code, config_row["status"], config_row["reason"]) == (1, "fail", _shared.REASON_CONFIG_ERROR)
    assert {row["name"]: (row["status"], row["evidence"]) for row in rows} == {
        "provider key": ("skipped", {"blocked_by": config_row["id"]}),
        "disk": ("ok", {}),
        "camilla": ("ok", {"port": 1234}),
    }


def test_the_streambox_config_comes_from_the_environment_alone(monkeypatch):
    for name in ("JASPER_VOICE_PROVIDER", "SPOTIFY_CLIENT_ID"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("JASPER_HOSTNAME", "jts4.local")
    monkeypatch.setenv("JASPER_SPEAKER_NAME", "JTS4")
    monkeypatch.setenv("JASPER_USAGE_DB", "/tmp/jasper-streambox-usage.db")

    cfg = _cli._doctor_config_from_env("streambox")

    assert (cfg.usage_db, cfg.camilla_host, cfg.camilla_port) == (
        "/tmp/jasper-streambox-usage.db", "127.0.0.1", 1234)
    assert (cfg.spotify_enabled, cfg.spotify_device_name, cfg.spotify_setup_url) == (
        False, "JTS4", "http://jts4.local/spotify")
