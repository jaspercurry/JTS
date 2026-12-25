# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Lock down the jasper-control.service systemd unit shape."""
from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path

from tests.systemd_unit_helpers import (
    value_for as _value_for,
    values_for as _values_for,
)


REPO = Path(__file__).resolve().parents[1]
UNIT_PATH = REPO / "deploy" / "systemd" / "jasper-control.service"
GROUPING_KICK_HELPER_PATH = (
    REPO / "deploy" / "bin" / "jasper-grouping-reconcile-kick"
)
GROUPING_RECONCILE_SERVICE_PATH = (
    REPO / "deploy" / "systemd" / "jasper-grouping-reconcile.service"
)


def _read_unit() -> str:
    return UNIT_PATH.read_text()


def test_unit_file_exists():
    assert UNIT_PATH.exists(), (
        f"jasper-control.service missing at {UNIT_PATH}."
    )


def test_grouping_reconcile_kick_joins_then_queues_fresh_pass(tmp_path):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    systemctl_log = tmp_path / "systemctl.log"
    systemctl = bin_dir / "systemctl"
    systemctl.write_text(
        f"#!/bin/sh\nprintf '%s\\n' \"$*\" >> {systemctl_log}\n",
    )
    systemctl.chmod(0o755)
    timeout = bin_dir / "timeout"
    timeout.write_text("#!/bin/sh\nshift\nexec \"$@\"\n")
    timeout.chmod(0o755)

    subprocess.run(
        [str(GROUPING_KICK_HELPER_PATH)],
        env={**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}"},
        check=True,
    )

    assert systemctl_log.read_text().splitlines() == [
        "reset-failed jasper-grouping-reconcile.service",
        "start jasper-grouping-reconcile.service",
        "--no-block start jasper-grouping-reconcile.service",
    ]


def test_grouping_kick_drain_outlasts_legal_reconcile_activation():
    helper = GROUPING_KICK_HELPER_PATH.read_text()
    unit = GROUPING_RECONCILE_SERVICE_PATH.read_text()
    drain_match = re.search(r'^drain_timeout="(\d+)s"$', helper, re.MULTILINE)
    unit_timeout = _value_for(unit, "TimeoutStartSec")

    assert drain_match is not None
    assert unit_timeout is not None
    assert int(drain_match.group(1)) > int(unit_timeout.rstrip("s"))


def test_readwritepaths_pins_control_write_contracts():
    """The state-write contract must be explicit, not incidental."""
    unit = _read_unit()
    paths = _values_for(unit, "ReadWritePaths")
    assert paths, (
        "jasper-control.service must declare ReadWritePaths to pin its "
        "state and peering advert write contracts."
    )
    assert "/var/lib/jasper" in paths, (
        "ReadWritePaths must include /var/lib/jasper; the T5.2 reboot "
        "rate-limit at /var/lib/jasper/system_supervisor_reboot.json depends "
        f"on it. Got {paths!r}"
    )
    assert "-/var/lib/jasper-asound" in paths, (
        "ReadWritePaths must include /var/lib/jasper-asound; the /system "
        "audio-quality control renders asound.conf there from inside "
        "jasper-control's sandbox. The `-` is required: a box without the "
        "directory must lose the render, not the whole control plane. "
        f"Got {paths!r}"
    )
    assert "-/var/lib/camilladsp/configs" in paths, (
        "ReadWritePaths must include /var/lib/camilladsp/configs; the /system "
        "usb-latency control runs the coupling reconcile in-process, which "
        "takes the shared DSP-writer lock at .dsp_apply.lock there. The `-` "
        "is required: a box without the directory must lose the reconcile, "
        f"not the whole control plane. Got {paths!r}"
    )
    assert "/etc/avahi/services" in paths, (
        "ReadWritePaths must include /etc/avahi/services; wake-response "
        "peering renders /etc/avahi/services/jasper-peer.service from inside "
        f"jasper-control under ProtectSystem=strict. Got {paths!r}"
    )


def test_unit_caps_tasks_without_memorymax_kill_boundary():
    """Control sheds overload in-process; systemd caps runaway task growth."""
    unit = _read_unit()
    assert _value_for(unit, "TasksMax") == "256"
    assert _value_for(unit, "MemoryMax") is None

