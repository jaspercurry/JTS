#!/usr/bin/env python3

# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Count the tokens a tuning agent reads from a fresh start to its first judged document.

Tokens are bytes / 4: no tokenizer dependency, so the number is the same on any
machine. Before a step is counted, the state root reads as /var/lib/jasper, the
docs as /opt/jasper/docs and the hostname as jts.local, so path length and
machine name do not move the number.

Default: a fixture banked speaker round in a temp dir (no speaker, nothing paid).
--live: the newest banked speaker round of the machine it runs on, read-only.

    PYTHONPATH=. .venv/bin/python scripts/tuning-token-count.py [--json] [--live]
"""
from __future__ import annotations

import argparse
import contextlib
import importlib
import io
import json
import os
import sys
import tempfile
from dataclasses import replace
from pathlib import Path
from typing import Any

#: The agent's entry path, in reading order. Edit this when that path changes.
#: A source is ("prompt",), ("documents",), ("file", <path>) or ("cli", <module>, *argv);
#: {round}, {round_id} and {document} are filled in per run.
STEPS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("copied prompt", ("prompt",)),
    ("reading-order documents", ("documents",)),
    ("prescriber status", ("cli", "jasper.cli.crossover_prescriber", "status")),
    ("round-views catalog", ("cli", "jasper.cli.round_views", "catalog", "--program", "speaker")),
    ("round index.md", ("file", "{round}/index.md")),
    ("round show", ("cli", "jasper.cli.round", "show", "{round_id}")),
    ("prescriber contract", ("cli", "jasper.cli.crossover_prescriber", "contract", "--round", "{round}",
                             "--section", "speaker")),
    ("prescriber judge", ("cli", "jasper.cli.crossover_prescriber", "judge", "{document}", "--round", "{round}")),
)

STATE_ROOT = "/var/lib/jasper"
DOCS_ROOT = "/opt/jasper/docs"
HOSTNAME = "jts.local"
REPO_DOCS = str(Path(__file__).resolve().parents[1] / "docs")

#: The state files a CLI reads, redirected under the fixture root.
_FIXTURE_ENV = {
    "JASPER_ACTIVE_SPEAKER_SESSIONS_DIR": "active_speaker/sessions",
    "JASPER_ACTIVE_SPEAKER_BASELINE_PROFILE_STATE": "active_speaker_baseline_profile.json",
    "JASPER_ACTIVE_SPEAKER_DESIGN_DRAFT_STATE": "active_speaker_design_draft.json",
    "JASPER_OUTPUT_TOPOLOGY_PATH": "output_topology.json",
    "JASPER_CAMILLA_STATEFILE": "camilla-statefile.yml",
    "JASPER_CORRECTION_HOUSEHOLD_MIC_PATH": "household_mic.json",
    "JASPER_IDENTITY_FILE": "identity.env",
}


def _document(base: str) -> dict[str, Any]:
    """The minimal valid document every run judges."""
    return {"kind": "jts_prescription", "schema": 1, "base": base, "rationale": "none", "sections": {}}


def build_fixture(root: Path) -> tuple[Path, str]:
    """Bank one speaker round under ``root``; answer its directory and a judgeable base fingerprint."""
    from jasper.active_speaker.bundles import mark_state  # lazy: no jasper import before the fixture env is set
    from jasper.active_speaker.candidate_bank import publish_authored_candidate
    from jasper.active_speaker.crossover_v2.round_inputs import round_inputs
    from jasper.active_speaker.round_bank import bank_round
    from jasper.active_speaker.round_bookkeeping import run_bookkeeping
    from tests.test_active_speaker_measured_crossover_candidate import _candidate
    from tests.active_speaker_fixtures import mono_output_topology
    from tests.crossover_v2_banked_round import bank_measure_round
    from tests.test_crossover_v2_driver_prescription import _draft

    draft = _draft()
    draft_path = root / _FIXTURE_ENV["JASPER_ACTIVE_SPEAKER_DESIGN_DRAFT_STATE"]
    draft_path.write_text(json.dumps(draft))
    (root / _FIXTURE_ENV["JASPER_OUTPUT_TOPOLOGY_PATH"]).write_text(json.dumps(mono_output_topology().to_dict()))
    inputs = round_inputs(bank_measure_round(root / "live"))
    mark_state(inputs.session_dir, "applied")
    absent = root / "absent"
    # campaign_root is explicit: bank_round's default ignores the sessions env.
    banked = bank_round(inputs.session_dir, campaign_root=root / "active_speaker/campaigns",
                        state_path=inputs.state_path, design_draft_path=draft_path, view_runner=run_bookkeeping,
                        applied_profile_path=absent, repeat_floor_path=absent, declared_geometry_path=absent,
                        statefile_path=absent)
    base = publish_authored_candidate(replace(_candidate(), analysis={"measurement_status": "unmeasured"}),
                                      root=root / "active_speaker/sessions")
    return banked.path, base.fingerprint


def newest_speaker_round() -> Path:
    from jasper.active_speaker.crossover_v2.round_inputs import banked_rounds, packet_purposes  # lazy: no jasper import before the fixture env is set
    from jasper.active_speaker.measurement_programs import PURPOSE_SPEAKER

    rows = [(at, d) for d, packet, at in banked_rounds() if PURPOSE_SPEAKER in packet_purposes(packet)]
    if not rows:
        raise SystemExit("no banked speaker round on this machine")
    return max(rows)[1]


def prompt_text() -> str:
    from jasper.active_speaker.commissioning_coordinator import load_commissioning_view  # lazy: no jasper import before the fixture env is set
    from jasper.active_speaker.design_draft import load_design_draft
    from jasper.active_speaker.tuning_handoff import build_tuning_handoff_binding, build_tuning_handoff_prompt

    binding = build_tuning_handoff_binding(load_design_draft(), load_commissioning_view())
    return build_tuning_handoff_prompt(binding, "speaker")


def documents_text() -> str:
    from jasper.active_speaker.tuning_docs import READING_ORDER, doc_path  # lazy: no jasper import before the fixture env is set

    return "".join(Path(doc_path(name)).read_text() for _label, name, _gives in READING_ORDER)


def run_cli(module: str, argv: list[str]) -> str:
    out = io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
        try:
            importlib.import_module(module).main(argv)
        except SystemExit:
            pass
    return out.getvalue()


def count(fields: dict[str, str], replacements: dict[str, str]) -> list[dict[str, Any]]:
    rows, total = [], 0
    for label, (kind, *args) in STEPS:
        args = [arg.format(**fields) for arg in args]
        text = (prompt_text() if kind == "prompt" else documents_text() if kind == "documents"
                else Path(args[0]).read_text() if kind == "file" else run_cli(args[0], args[1:]))
        for old, new in replacements.items():
            text = text.replace(old, new)
        size = len(text.encode())
        total += size // 4
        rows.append({"step": label, "bytes": size, "tokens": size // 4, "running_total": total})
    return rows


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--json", action="store_true", help="answer as JSON")
    parser.add_argument("--live", action="store_true", help="read this machine's real state, read-only")
    args = parser.parse_args(argv)
    with tempfile.TemporaryDirectory() as scratch:
        root = Path(scratch).resolve()
        if args.live:
            from jasper.identity.reader import resolve_hostname  # lazy: no jasper import before the fixture env is set

            round_dir, base = newest_speaker_round(), "saved"
            replacements = {str(root): STATE_ROOT, resolve_hostname(): HOSTNAME}
        else:
            os.environ.update({key: str(root / rel) for key, rel in _FIXTURE_ENV.items()}, JASPER_HOSTNAME=HOSTNAME)
            round_dir, base = build_fixture(root)
            replacements = {str(root): STATE_ROOT}
        document = root / "document.json"
        document.write_text(json.dumps(_document(base)))
        replacements[REPO_DOCS] = DOCS_ROOT
        rows = count({"round": str(round_dir), "round_id": round_dir.name, "document": str(document)}, replacements)
    total = rows[-1]["running_total"]
    if args.json:
        print(json.dumps({"steps": rows, "total_tokens": total}, indent=2))
        return 0
    print(f"{'step':<26}{'bytes':>9}{'tokens':>9}{'running':>9}")
    for row in rows:
        print(f"{row['step']:<26}{row['bytes']:>9}{row['tokens']:>9}{row['running_total']:>9}")
    print(f"{'total':<26}{'':>9}{total:>9}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
