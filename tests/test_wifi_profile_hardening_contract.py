# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Drift guard for the NetworkManager profile-hardening contract."""
from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

# The canonical contract. `connection.autoconnect-retries 0` is NM's
# retry-forever value (see NetworkManager docs: 0 = forever, -1 = global
# default of 4). `ipv6.method link-local` keeps `.local` mDNS hostname
# resolution fast on Apple clients without requiring routed IPv6.
REQUIRED_PAIRS = [
    ("connection.autoconnect", "yes"),
    ("connection.autoconnect-retries", "0"),
    ("802-11-wireless.powersave", "2"),
    ("ipv6.method", "link-local"),
]


def _bash_func_body(path: Path, name: str) -> str:
    """Return a bash function's body with comment lines stripped, so prose
    that names the keys can't false-pass the value assertions."""
    text = path.read_text(encoding="utf-8")
    m = re.search(rf"{name}\(\) \{{(?P<body>.*?)\n\}}", text, flags=re.S)
    assert m is not None, f"could not find bash function {name}() in {path}"
    body = "\n".join(
        line for line in m.group("body").splitlines()
        if not line.lstrip().startswith("#")
    )
    # Collapse line-continuations + whitespace so `a \<nl>  b` reads as `a b`.
    return re.sub(r"\s+", " ", body.replace("\\\n", " "))


def test_guardian_harden_profile_matches_contract():
    body = _bash_func_body(ROOT / "deploy/bin/jasper-wifi-guardian", "harden_profile")
    for key, value in REQUIRED_PAIRS:
        assert f"{key} {value}" in body, (
            f"jasper-wifi-guardian harden_profile is missing `{key} {value}`"
        )


def test_install_tune_wifi_matches_contract():
    body = _bash_func_body(
        ROOT / "deploy/lib/install/renderers.sh", "tune_wifi_for_airplay"
    )
    for key, value in REQUIRED_PAIRS:
        assert f"{key} {value}" in body, (
            f"tune_wifi_for_airplay is missing `{key} {value}`"
        )
