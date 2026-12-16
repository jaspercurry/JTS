# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import re
from pathlib import Path

from . import nginx_site
from .test_install_state_group_write import _extract as _extract_bash_function

ROOT = Path(__file__).resolve().parent.parent
UNIT_PATH = ROOT / "deploy" / "systemd" / "jasper-correction-web.service"
DSP_RUNTIME_SH = ROOT / "deploy" / "lib" / "install" / "dsp-runtime.sh"


def test_measurement_view_routes_to_correction_web():
    conf = nginx_site.conf_text("full")

    assert conf.count("location /sound/measurements/ {") == 1
    assert conf.count("proxy_pass http://127.0.0.1:8770/measurements/;") == 1


def test_correction_web_waits_for_time_sync_before_https_lookup():
    body = UNIT_PATH.read_text()
    assert (
        "After=jasper-correction-web.socket network-online.target "
        "time-sync.target"
    ) in body
    assert "Wants=network-online.target time-sync.target" in body


def test_correction_web_explicit_write_paths_cover_state_dirs():
    body = UNIT_PATH.read_text()
    assert "ReadWritePaths=/var/lib/jasper /var/lib/camilladsp" in body
    assert "UMask=0077" in body


def test_install_sh_active_speaker_dirs_match_heal_allowlist():
    """A prose pointer between install_camilladsp and heal_shared_state_modes
    doesn't fail CI: reuses the two existing extraction helpers (this
    module's own install_camilladsp body slice, and
    test_install_state_group_write._extract for the heal's bash source) so a
    path added to one list and not the other reds here instead of silently
    reviving the fresh-install lockout bug."""
    install_body = DSP_RUNTIME_SH.read_text()
    func_start = install_body.index("install_camilladsp()")
    func_end = install_body.index("\n}\n", func_start)
    install_paths = set(re.findall(
        r"/var/lib/jasper/active_speaker\S*", install_body[func_start:func_end]
    ))

    heal_body = _extract_bash_function("heal_shared_state_modes")
    heal_paths = {
        p.replace("${STATE_DIR}", "/var/lib/jasper")
        for p in re.findall(r'"d:2770:(\$\{STATE_DIR\}/active_speaker[^"]*)"', heal_body)
    }

    assert install_paths, "install_camilladsp() must still list active_speaker* paths"
    assert install_paths == heal_paths
