# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""``jasper-doctor``'s operator surface: argument parsing, the cfg the checks
run against, the ANSI report and the JSON report the /system dashboard reads.

Usage:
    sudo /opt/jasper/.venv/bin/jasper-doctor             # cheap: published state
    sudo /opt/jasper/.venv/bin/jasper-doctor --probe     # + ALSA/journal/import probes
    sudo /opt/jasper/.venv/bin/jasper-doctor --core      # post-deploy subset
    sudo /opt/jasper/.venv/bin/jasper-doctor --only network  # one module
    sudo /opt/jasper/.venv/bin/jasper-doctor --all       # ok/skipped rows too

The doctor reads ``/etc/jasper/jasper.env`` and (if present)
``/var/lib/jasper/voice_provider.env`` itself. Exit 0 if all critical
checks pass, 1 otherwise."""
from __future__ import annotations

import argparse
import asyncio
import os
import sys
import time
from types import SimpleNamespace

from jasper.control.system_metrics import read_build_info
from jasper.service_state.accounts import legacy_cache_path, registry_path
from jasper.dsp_control.camilla_config_contract import DEFAULT_CAMILLA_PORT
from jasper.playback_state.librespot_state import DEFAULT_PATH as DEFAULT_LIBRESPOT_STATE
from jasper.service_state.volume_persistence import configured_path as volume_state_path
from ...voice.config import Config
from jasper.platform.env_load import (
    bounded_env_int,
    load_env_files as _load_env_files,
)
from ...identity.reader import resolve_hostname
from jasper.playback_state.install_profile import (
    is_streambox_install_profile,
    read_install_profile,
)
from jasper.platform.log_event import render_logfmt
from jasper.platform.secret_redaction import redact_secrets
from ...identity.speaker_name import runtime_name as _speaker_runtime_name
from jasper.service_state.spotify_oauth import resolved_spotify_redirect_uri
from jasper.service_state.usage import DEFAULT_USAGE_DB

from ._evidence import PROBES_NOT_RUN, evidence
from ._harness import run_async
from ._registry import CORE_MODULES, MODULE_ROSTER
from ._shared import (
    BOLD,
    CheckResult,
    DIM,
    GREEN,
    REASON_CONFIG_ERROR,
    REASON_DOCTOR_CRASHED,
    RED,
    RESET,
    YELLOW,
    exception_detail,
    check_row,
    summarize,
)


# Verdict order for the table: worst first, and within the fails a row that
# blocked another (a cause, ADR-0488) before the rest. Module grouping (roster
# order) is kept within a band via Python's stable sort. The one sort both the
# ANSI report and the /system dashboard's JSON payload use, so the dashboard
# (fed entirely by _json_payload()) never needs its own copy.
_STATUS_BAND = {"fail": 0, "warn": 1, "skipped": 2, "ok": 3}


def _worst_first(results: list[CheckResult]) -> list[CheckResult]:
    causes = {r.evidence.get("blocked_by") for r in results}
    return sorted(results, key=lambda r: (
        _STATUS_BAND.get(r.status, 4), r.id not in causes,
    ))


def _verdict(counts: dict) -> tuple[int, str, str]:
    """Exit code, colour and the one verdict sentence.

    Silence leads, in the same phrase for a warn and a fail: the household
    outcome is the same either way. Severity rides the WORDS — colour and
    exit code keep their single meaning (red / 1 = something is broken), so
    a parked box stays deployable (#2145)."""
    fails, warns = counts["fails"], counts["warns"]
    lead = "the speaker is silent — " if counts["speaker_silent"] else ""
    if fails:
        return 1, RED, f"{lead}{fails} failed, {warns} warning(s)."
    if warns:
        tail = "" if lead else " — non-critical"
        return 0, YELLOW, f"{lead}{warns} warning(s){tail}."
    return 0, GREEN, "all checks passed."


def _header(results: list[CheckResult]) -> dict:
    """What is deployed and what (re)started when. Reads the run's memo, so
    it costs no probe a check already made. Never raises: a source that
    fails leaves its value null. See ADR-0488."""
    header: dict = {
        "sha": None, "boot_at_epoch": None, "units": {},
        "verdict": _verdict(summarize(results))[2],
        "probes_not_run": evidence.get(PROBES_NOT_RUN, lambda: 0),
    }
    try:
        # systemd's *Monotonic stamps are CLOCK_MONOTONIC usec, time.monotonic()'s clock.
        boot_at = time.time() - time.monotonic()
        header["boot_at_epoch"] = round(boot_at, 3)
        header["units"] = {
            name: {
                "active_since_epoch": (
                    round(boot_at + mono / 1e6, 3)
                    if (mono := rec.get("active_enter_timestamp_monotonic")) else None
                ),
                "n_restarts": rec.get("n_restarts") or 0,
            }
            for name, rec in (evidence.unit_states() or {}).items()
        }
        header["sha"] = read_build_info().get("JASPER_GIT_SHA") or None
    except Exception:  # noqa: BLE001 — the header must not cost the report its verdict
        pass
    return header


def _clock(epoch: float | None) -> str:
    if epoch is None:
        return "?"
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(epoch))


def render(
    results: list[CheckResult], *, core: bool = False, all_rows: bool = False,
) -> int:
    print()
    print(f"{BOLD}jasper-doctor{RESET}\n")
    counts = summarize(results)
    fails, warns, silent = (
        counts["fails"], counts["warns"], counts["speaker_silent"],
    )
    if core:
        # The deploy reads this line as its verdict. See ADR-0248.
        print(render_logfmt("deploy.health", {
            "status": "fail" if fails else "ok",
            "fail": fails,
            "warn": warns,
            "rows": len(results),
            "speaker_silent": silent,
        }))
    exit_code, color, verdict = _verdict(counts)
    print(f"{color}{verdict}{RESET}")
    header = _header(results)
    print(
        f"{DIM}sha={header['sha'] or '?'} "
        f"booted={_clock(header['boot_at_epoch'])}{RESET}"
    )
    started = sorted(
        ((u["active_since_epoch"], name, u["n_restarts"])
         for name, u in header["units"].items() if u["active_since_epoch"]),
        reverse=True,
    )[:5]
    if started:
        print(f"{DIM}last started: " + ", ".join(
            f"{name} {_clock(at)}" + (f" ({n} restarts)" if n else "")
            for at, name, n in started
        ) + RESET)
    if header["probes_not_run"]:
        print(f"{DIM}{header['probes_not_run']} probe checks not run (--probe runs them){RESET}")
    print()
    hidden = 0
    for r in _worst_first(results):
        if not all_rows and r.status not in ("fail", "warn"):
            hidden += 1
            continue
        if r.status == "ok":
            color, mark = GREEN, "✓"
        elif r.status == "skipped":
            color, mark = DIM, "-"
        elif r.status == "warn":
            color, mark = YELLOW, "!"
        else:
            color, mark = RED, "✗"
        print(f"  {color}{mark}{RESET} {r.name:24s} {r.detail}")
    if hidden:
        print(f"  {DIM}{hidden} ok or skipped rows not shown (--all shows them){RESET}")
    print()
    return exit_code

def _json_payload(
    results: list[CheckResult],
    *,
    duration_sec: float | None = None,
) -> dict:
    """The report (``report.schema.json``): a header, the counts, one row per
    check, worst first."""
    payload = {
        "header": _header(results),
        **summarize(results),
        "generated_at_epoch": time.time(),
        "results": [check_row(r) for r in _worst_first(results)],
    }
    if duration_sec is not None:
        payload["duration_sec"] = round(duration_sec, 3)
    return payload


def _error_payload(error: str, *, detail: str, reason: str) -> dict:
    """One row, shaped like every row `_json_payload` emits, for a run that
    produced no results at all (config error, doctor crash)."""
    return {
        "error": redact_secrets(error),
        **_json_payload([CheckResult("jasper-doctor", "fail", detail, reason=reason)]),
    }


def _emit_json(payload: dict, out_path: str | None) -> None:
    """Emit the JSON report to stdout, or atomically to ``out_path``.

    Mode 0640 so the `jasper` group (jasper-control's primary group; the
    root ``jasper-doctor-json.service`` oneshot that writes here runs
    root:jasper) can read the report without it being world-readable."""
    import json as _json
    text = _json.dumps(payload)
    if out_path is None:
        print(text)
        return
    from jasper.platform.atomic_io import atomic_write_text
    atomic_write_text(out_path, text + "\n", mode=0o640)


def render_json(
    results: list[CheckResult],
    out_path: str | None = None,
    *,
    duration_sec: float | None = None,
) -> int:
    """Machine-readable output for the /system dashboard, fetched via
    /system/diagnostics → jasper-control.

    Returns text-render exit semantics (0 = ok/warn only; 1 = a fail) on the
    stdout path. With ``out_path`` the report lands in the file and this
    returns 0 — the file carries the pass/fail, and a non-zero exit would
    needlessly flip the writing oneshot to ``failed``."""
    payload = _json_payload(results, duration_sec=duration_sec)
    _emit_json(payload, out_path)
    if out_path is not None:
        return 0
    return 1 if payload["fails"] else 0

def _local_audio_config_from_env() -> SimpleNamespace:
    """Cfg surface for profiles that run local audio without a voice brain.

    Streambox installs deliberately require no voice provider, so this
    namespace carries only the attributes the retained checks read rather
    than the full voice ``Config``.
    """
    hostname = resolve_hostname()
    spotify_client_id = os.environ.get("SPOTIFY_CLIENT_ID", "")
    return SimpleNamespace(
        usage_db=os.environ.get("JASPER_USAGE_DB", DEFAULT_USAGE_DB),
        camilla_host=os.environ.get("JASPER_CAMILLA_HOST", "127.0.0.1"),
        camilla_port=bounded_env_int(
            "JASPER_CAMILLA_PORT", DEFAULT_CAMILLA_PORT, lo=1, hi=65535,
        ),
        volume_state_path=volume_state_path(),
        librespot_state_path=os.environ.get(
            "JASPER_LIBRESPOT_STATE", DEFAULT_LIBRESPOT_STATE,
        ),
        spotify_client_id=spotify_client_id,
        spotify_redirect_uri=resolved_spotify_redirect_uri(),
        spotify_cache_path=legacy_cache_path(),
        spotify_device_name=_speaker_runtime_name(),
        spotify_accounts_path=registry_path(),
        spotify_setup_url=os.environ.get(
            "JASPER_SPOTIFY_SETUP_URL",
            f"http://{hostname}/spotify",
        ),
        spotify_enabled=bool(spotify_client_id),
    )

def _doctor_config_from_env(install_profile: str) -> Config | SimpleNamespace:
    if is_streambox_install_profile(install_profile):
        return _local_audio_config_from_env()
    return Config.from_env()

def main() -> None:
    parser = argparse.ArgumentParser(
        prog="jasper-doctor",
        description="JTS preflight diagnostics. Run as root.",
    )
    parser.add_argument(
        "--core", action="store_true",
        help="Run only the post-deploy core subset: required units, the "
             "audio-path daemons and their parks, renderer ALSA devices and "
             "the management surface. Skips the modules the subset does not "
             "need, so it is cheap on a low-memory box. Works with --json.",
    )
    parser.add_argument(
        "--only", choices=MODULE_ROSTER, default=None,
        help="Run only this module's checks; skips importing the rest. "
             "Composes with --core.",
    )
    parser.add_argument(
        "--probe", action="store_true",
        help="Also run the probe checks: ALSA opens, journal reads, child "
             "imports and off-box calls. --core runs its own probes anyway.",
    )
    parser.add_argument(
        "--all", action="store_true", dest="all_rows",
        help="Print every row; by default only fail/warn rows print, with a "
             "count of the rest. --json always carries every row.",
    )
    parser.add_argument(
        "--json", action="store_true",
        help="Emit JSON on stdout instead of the ANSI report. Used by "
             "the /system dashboard's diagnostics disclosure.",
    )
    parser.add_argument(
        "--out", metavar="PATH", default=None,
        help="With --json, write the report atomically to PATH (0640) instead "
             "of stdout, then exit 0. The root jasper-doctor-json.service "
             "oneshot uses this so the non-root jasper-control can serve a "
             "root-fidelity report at /system/diagnostics (WS1 Phase 3b-2).",
    )
    args = parser.parse_args()
    if args.only and args.core and args.only not in CORE_MODULES:
        parser.error(
            f"--only {args.only} is not in the --core subset "
            f"({', '.join(sorted(CORE_MODULES))})"
        )
    # --out implies --json so the capture oneshot can pass either
    # `--json --out PATH` or a bare `--out PATH`.
    if args.out:
        args.json = True
    _load_env_files()
    try:
        install_profile = read_install_profile()
        # --core needs no cfg, and Config.from_env() fails a provider-less box.
        cfg: Config | SimpleNamespace = (
            SimpleNamespace() if args.core
            else _doctor_config_from_env(install_profile)
        )
    except (RuntimeError, ValueError) as e:
        if args.json:
            _emit_json(
                _error_payload(
                    f"config: {e}",
                    detail=exception_detail(e),
                    reason=REASON_CONFIG_ERROR,
                ),
                args.out,
            )
            sys.exit(0 if args.out else 1)
        print(f"{RED}config error: {e}{RESET}", file=sys.stderr)
        sys.exit(1)
    started_at = time.monotonic()
    try:
        results = asyncio.run(run_async(
            cfg, core_only=args.core, only=args.only, probe=args.probe,
        ))
    except Exception as e:  # noqa: BLE001
        if args.json:
            detail = exception_detail(e)
            _emit_json(
                _error_payload(
                    f"doctor crashed: {detail}",
                    detail=detail,
                    reason=REASON_DOCTOR_CRASHED,
                ),
                args.out,
            )
            sys.exit(0 if args.out else 1)
        raise
    if args.json:
        sys.exit(render_json(
            results,
            out_path=args.out,
            duration_sec=time.monotonic() - started_at,
        ))
    sys.exit(render(results, core=args.core, all_rows=args.all_rows))
