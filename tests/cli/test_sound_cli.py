# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import json
import logging
import os

from jasper.cli import sound as sound_cli
from tests._log_events import event_fields


def test_reconcile_current_dsp_fail_open_returns_json_and_logs_event(
    monkeypatch,
    capsys,
    caplog,
):
    async def _boom(**kwargs):
        raise RuntimeError("camilla unavailable")

    monkeypatch.setattr(sound_cli, "reconcile_current_dsp", _boom)
    caplog.set_level(logging.WARNING, logger="jasper.cli.sound")

    rc = sound_cli.main(["reconcile-current-dsp", "--fail-open", "--json"])

    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["status"] == "failed"
    assert payload["reason"] == "RuntimeError"
    assert payload["message"] == "camilla unavailable"
    fields = event_fields(caplog, "sound.reconcile_current_dsp")
    assert fields["result"] == "failed"
    assert fields["reason"] == "RuntimeError"


def test_render_flat_cutover_writes_only_a_missing_or_damaged_file(monkeypatch, capsys, tmp_path):
    monkeypatch.setenv("JASPER_OUTPUT_TOPOLOGY_PATH", str(tmp_path / "no-topology.json"))
    config = tmp_path / "outputd-cutover.yml"

    def render() -> bool:
        assert sound_cli.main(["render-flat-cutover", "--config-dir", str(tmp_path), "--json"]) == 0
        answer = json.loads(capsys.readouterr().out)
        assert answer == {"path": str(config), "changed": answer["changed"]}
        assert config.stat().st_mode & 0o777 == 0o644
        return answer["changed"]

    assert render() is True
    graph = config.read_bytes()
    config.chmod(0o600)
    os.utime(config, (1, 1))
    assert render() is False
    assert config.stat().st_mtime == 1
    config.write_bytes(b"\xff" + graph)
    assert render() is True
    assert config.read_bytes() == graph
