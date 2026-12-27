# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""The two polkit rules, run as polkitd runs them. Without node this fails; it never skips."""
from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path

import pytest

from jasper.platform.restart_broker import MANAGED_UNITS, START_ONLY_UNITS

RULES = Path(__file__).resolve().parents[2] / "deploy/polkit"
MANAGE = "org.freedesktop.systemd1.manage-units"
LOGIND = [f"org.freedesktop.login1.{verb}{variant}" for verb in ("reboot", "power-off")
          for variant in ("", "-multiple-sessions", "-ignore-inhibit")]
# What jasper/net/wifi.py uses.
WIFI = [f"org.freedesktop.NetworkManager.{name}" for name in (
    "settings.modify.system", "settings.modify.own", "network-control", "enable-disable-wifi", "wifi.scan")]
# systemd sends manage-unit-files with no unit, so a grant would cover every unit.
OTHERS = ["org.freedesktop.systemd1.manage-unit-files", "org.freedesktop.NetworkManager.sleep-wake",
          "org.freedesktop.NetworkManager.enable-disable-network", "org.freedesktop.NetworkManager.checkpoint-rollback"]
# Each name in a rule is asked too, so an extra grant shows.
NAMED = [name for path in RULES.glob("*.rules") for name in re.findall(r'"([^"]+)"', path.read_text(encoding="utf-8"))]
UNITS = {"ssh.service", "jasper-unknown.service", *NAMED, *MANAGED_UNITS, *START_ONLY_UNITS}
ASKS = [(MANAGE, unit) for unit in UNITS] + [(action, None) for action in {MANAGE, *NAMED, *LOGIND, *WIFI, *OTHERS}]
DRIVER = """
const [path, user, asks] = process.argv.slice(1); let rule;
const polkit = { Result: { YES: "yes", NO: "no", NOT_HANDLED: "not_handled" }, addRule: (f) => { rule = f; } };
new Function("polkit", require("fs").readFileSync(path, "utf8"))(polkit);
// A daemon has no session; an SSH login is active and not local. The answer must not depend on it.
const sessions = [[false, false], [false, true], [true, false], [true, true]];
// polkit gives undefined for a detail that is not there.
const ask = ([id, unit]) => [...new Set(sessions.map(([active, local]) =>
  rule({ id, lookup: (key) => (key === "unit" && unit) || undefined }, { user, active, local })))].join(" or ");
console.log(JSON.stringify(JSON.parse(asks).map(ask)));
"""


@pytest.mark.parametrize(("rule", "user", "granted"), [
    ("control", "jasper-control",
     {*((MANAGE, unit) for unit in (*MANAGED_UNITS, *START_ONLY_UNITS)), *((action, None) for action in LOGIND)}),
    ("web", "jasper-web", {(action, None) for action in WIFI}),
    ("control", "jasper-web", set()),
    ("web", "jasper-control", set()),
])
def test_a_rule_grants_its_own_user_exactly_these_actions(rule, user, granted):
    result = subprocess.run(
        ["node", "-e", DRIVER, str(RULES / f"49-jasper-{rule}.rules"), user, json.dumps(ASKS)],
        capture_output=True, text=True, timeout=30, check=True,
    )
    answers = dict(zip(ASKS, json.loads(result.stdout), strict=True))
    assert answers == {ask: "yes" if ask in granted else "not_handled" for ask in ASKS}
