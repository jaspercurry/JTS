# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

from pathlib import Path
import re

from jasper.active_speaker import tuning_docs


def test_installed_docs_match_the_reading_order():
    script = Path(__file__).resolve().parents[1] / "deploy/lib/install/python-runtime.sh"
    installed = set(re.findall(r'\$\{REPO_DIR\}/docs/([^"\s]+\.md)', script.read_text()))
    assert installed == {name for _label, name, _gives in tuning_docs.READING_ORDER}
