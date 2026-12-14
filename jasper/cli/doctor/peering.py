# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""jasper-doctor checks — peering domain. Off (the default) reports one
``skipped`` row through :func:`peering_gate`."""
from __future__ import annotations

import shutil
from pathlib import Path
from ...identity.reader import PEER_ID_FILE
from jasper.platform.env_load import read_env_file_state
from ...peering.config import PEERING_ENV_FILE, state_enabled
from ._registry import GateVerdict, doctor_check, doctor_module_gate
from ._shared import CheckResult, run

REASON_PEERING_OFF = "peering_off"
REASON_PEERING_STATE_UNREADABLE = "peering_state_unreadable"

REASON_DISCOVERY_TOOL_MISSING = "discovery_tool_missing"
REASON_DISCOVERY_BROWSE_FAILED = "discovery_browse_failed"
REASON_DISCOVERY_NO_SIBLINGS = "discovery_no_siblings"
REASON_DISCOVERY_SIBLINGS_VISIBLE = "discovery_siblings_visible"

@doctor_module_gate()
def peering_gate() -> GateVerdict:
    """Off only when peering.env reads cleanly and the owner parse says off.
    Peering has no unit of its own (it runs inside jasper-control)."""
    state = read_env_file_state(PEERING_ENV_FILE)
    facts: dict[str, str | int | float | bool | None] = {
        "gate": "peering", "file": PEERING_ENV_FILE, "file_status": state.status,
        "JASPER_PEERING": state.values.get("JASPER_PEERING"),
    }
    if state.status == "unreadable":
        return GateVerdict("unknown", REASON_PEERING_STATE_UNREADABLE, facts)
    if state_enabled(state.values):
        return GateVerdict("on")
    return GateVerdict("off", REASON_PEERING_OFF, facts)

@doctor_check(probe=True)
def check_peering_discovery() -> CheckResult:
    """Browse `_jasper-peer._udp` to count sibling JTS speakers visible on the
    LAN.

    The smoke test that mDNS-SD is working while peering is on."""
    label = "peering: discovery"
    bin_path = shutil.which("avahi-browse")
    if bin_path is None:
        return CheckResult(
            label, "warn",
            "avahi-browse missing (apt install avahi-utils) — can't "
            "verify peer discovery.",
            reason=REASON_DISCOVERY_TOOL_MISSING,
        )
    proc = run([bin_path, "-rt", "_jasper-peer._udp"], timeout=4.0)
    if proc.returncode != 0:
        return CheckResult(
            label, "warn",
            f"avahi-browse exited {proc.returncode}. Is avahi-daemon "
            "running? (`systemctl status avahi-daemon`).",
            reason=REASON_DISCOVERY_BROWSE_FAILED,
        )
    # Count distinct peer_id TXT records.
    peer_ids: set[str] = set()
    for line in proc.stdout.splitlines():
        # avahi-browse -r output includes lines like:
        #     txt = ["peer_id=abc-uuid" "room=kitchen" "primary=0" "proto=1"]
        if "peer_id=" in line:
            for token in line.replace('"', " ").split():
                if token.startswith("peer_id="):
                    peer_ids.add(token[len("peer_id="):].strip(",[]"))
    # Drop our own peer_id if we know it (so the count is "siblings").
    local_id = _local_peer_id()
    if local_id:
        peer_ids.discard(local_id)
    if not peer_ids:
        return CheckResult(
            label, "ok",
            "0 sibling peers visible (single-device mode)",
            reason=REASON_DISCOVERY_NO_SIBLINGS,
        )
    sample = ", ".join(sorted(peer_ids)[:3])
    return CheckResult(
        label, "ok",
        f"{len(peer_ids)} sibling peer(s) visible: {sample}",
        reason=REASON_DISCOVERY_SIBLINGS_VISIBLE,
    )

def _local_peer_id() -> str:
    """Read PEER_ID_FILE, or '' when missing.

    Best-effort: check_peering_discovery uses it to drop this speaker from the
    visible-peer count, and a missing file only inflates that count by one."""
    try:
        return Path(PEER_ID_FILE).read_text().strip()
    except OSError:
        return ""
