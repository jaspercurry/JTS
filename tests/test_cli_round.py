# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Round CLI responses and requests through the wizard's fake HTTP transport."""
from __future__ import annotations

import io
import json
import subprocess
import sys
import urllib.error

import pytest

from jasper.active_speaker import bundles, round_bank, wizard_client as wc
from jasper.active_speaker.bundles import mark_state
from jasper.active_speaker.crossover_v2.round_inputs import round_inputs
from jasper.cli import round as cli
from tests.active_speaker_fixtures import isolated_candidate_bank as isolated_candidate_bank
from tests.crossover_v2_banked_round import bank_measure_round
from tests.test_crossover_v2_tuning_scope import tuning_profile as tuning_profile
from tests.test_active_speaker_measurement_door import box as box  # noqa: F401

_FINGERPRINT = "a" * 64
_OTHER = "b" * 64
_ENVELOPE = ("view", "schema", "subject", "parameters")


def _unwrapped(answer):
    """An answer's own fields, without the envelope every answer shares."""
    return {key: value for key, value in answer.items() if key not in _ENVELOPE}

@pytest.mark.parametrize("argv,heavy", [(None, "numpy"), (["list"], "scipy")])
def test_round_stays_light_enough_for_a_pi_zero(argv, heavy):
    """The parser loads no NumPy, and the reads load no view stack (ADR-0226)."""
    result = subprocess.run(
        [sys.executable, "-c", (
            "import contextlib, io, json, sys\n"
            "from jasper.cli import round as cli\n"
            f"imported = {heavy!r} in sys.modules\n"
            "with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):\n"
            f"    cli.build_parser() if {argv!r} is None else cli.main({argv!r})\n"
            f"print(json.dumps([imported, {heavy!r} in sys.modules]))\n"
        )], capture_output=True, text=True, check=True, timeout=30,
    )
    assert json.loads(result.stdout) == [False, False]


class _FakeResponse:
    def __init__(self, body: str) -> None:
        self._body = body.encode("utf-8")
        self.status = 200

    def read(self) -> bytes:
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class _FakeOpener:
    """Serves canned bodies by path suffix; records every request it saw."""

    def __init__(
        self,
        pages: dict[str, str],
        envelopes: list[str] | None = None,
        raises: dict[str, Exception] | None = None,
    ):
        self.pages = pages
        self.envelopes = list(envelopes or [])
        self.raises = dict(raises or {})
        self.requests: list = []

    def open(self, request, timeout=None):
        self.requests.append(request)
        for path, error in self.raises.items():
            if request.full_url.endswith(path):
                raise error
        if request.full_url.endswith(wc.STATUS_PATH) and self.envelopes:
            return _FakeResponse(self.envelopes.pop(0))
        for path, page in self.pages.items():
            if request.full_url.endswith(path):
                return _FakeResponse(page)
        return _FakeResponse("")

    def posted_to(self, path: str) -> list:
        return [
            request
            for request in self.requests
            if request.data is not None and request.full_url.endswith(path)
        ]

    def posts(self) -> list:
        return [r for r in self.requests if r.data is not None]


def _envelope(**block) -> str:
    return json.dumps({"crossover_v2": block})


def _opener(*, v2=None, envelopes=None, raises=None, **pages) -> _FakeOpener:
    return _FakeOpener(
        {
            wc.CSRF_PAGE_PATH: '<meta name="jts-csrf" content="tok-abcd1234">',
            wc.STATUS_PATH: _envelope(**(v2 or {})),
            wc.SESSION_PATH: pages.get("session", "{}"),
            wc.APPLY_PATH: pages.get("apply", '{"status": "applied"}'),
        },
        envelopes=envelopes,
        raises=raises,
    )


def _lost(code: int) -> Exception:
    """What a dead daemon (0) and a refusing one (403) raise at the opener."""
    if not code:
        return urllib.error.URLError("[Errno 111] Connection refused")
    return urllib.error.HTTPError(
        "http://127.0.0.1", code, "Forbidden", {}, io.BytesIO(b"nope")
    )


@pytest.mark.parametrize("argv", [["run"], ["trial", _FINGERPRINT], ["placed"], ["stop"], ["status"], ["wait"],
                                  ["presets"], ["open"], ["bank"], ["apply", _FINGERPRINT], ["reset"]])
def test_retired_round_verbs_are_usage_errors(argv):
    """The run verbs moved to ``jts-tune plan|measure|wait``, and apply and reset to ``jts-tune apply``, with no
    alias (ADR-0460 §1)."""
    with pytest.raises(SystemExit) as exc:
        cli.build_parser().parse_args(argv)
    assert exc.value.code == 2


_CATALOG_ROW = {"round_id", "round_dir", "preset", "layout", "purposes", "banked_at", "result", "sets", "applied_identity"}


def test_list_answers_through_the_shared_contract(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(bundles, "sessions_dir", lambda: tmp_path / "sessions")
    source = bank_measure_round(tmp_path / "live")
    session_dir = round_inputs(source).session_dir
    mark_state(session_dir, "applied")
    round_bank.bank_round(session_dir, campaign_root=tmp_path / "campaigns", state_path=source / "state.json")
    bank_measure_round(tmp_path / "campaigns", name="r0")
    capsys.readouterr()

    assert cli.main(["list", "--limit", "1"]) == cli.EXIT_OK
    printed = capsys.readouterr()
    answer = json.loads(printed.out)
    assert printed.err.count("\n") == 1
    assert (set(answer), answer["truncated"]) == ({*_ENVELOPE, "rounds", "truncated"}, True)
    assert [set(row) for row in answer["rounds"]] == [_CATALOG_ROW]