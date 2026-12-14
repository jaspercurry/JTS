# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "tuning-token-count.py"


def test_fixture_mode_counts_every_step():
    spec = importlib.util.spec_from_file_location("tuning_token_count", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    # A subprocess: the script points the state env at its fixture before it imports jasper.
    done = subprocess.run([sys.executable, str(SCRIPT), "--json"], capture_output=True, text=True, check=True,
                          env={**os.environ, "PYTHONPATH": str(SCRIPT.parents[1])}, timeout=120)
    answer = json.loads(done.stdout)
    steps = answer["steps"]
    assert [row["step"] for row in steps] == [label for label, _source in module.STEPS]
    assert all(row["bytes"] > 0 for row in steps)
    assert answer["total_tokens"] == sum(row["tokens"] for row in steps) == steps[-1]["running_total"]
