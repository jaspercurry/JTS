# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Helpers for assertions over deploy/install.sh plus sourced install libs."""
from __future__ import annotations

import subprocess
from pathlib import Path


REPO = Path(__file__).resolve().parents[1]
INSTALL_SH = REPO / "deploy" / "install.sh"
INSTALL_LIB_DIR = REPO / "deploy" / "lib" / "install"


def installer_shell_paths() -> list[Path]:
    """Return the root installer and every sourced deploy/lib/install lib."""
    return [INSTALL_SH, *sorted(INSTALL_LIB_DIR.glob("*.sh"))]


def installer_text() -> str:
    """Concatenate the install surface that can run during deploy."""
    return "\n".join(
        path.read_text(encoding="utf-8") for path in installer_shell_paths()
    )


#: `getent`/`chgrp` stand-ins for the install helpers that gate on the shared
#: `jasper` group: CI has neither the group nor root, so both resolve to the
#: running user and the real `chmod` decides the modes under assertion.
JASPER_GROUP_STUBS = r"""
getent() {
    if [ "$1" = "passwd" ]; then
        printf 'jasper-web:x:%s:%s:::\n' "$(id -u)" "$(id -g)"
    else
        printf 'jasper:x:%s:\n' "$(id -g)"
    fi
}
chgrp() { :; }
"""


#: In-memory account tools over `$GROUPS_ON_IMAGE`: a name that no group has
#: fails as the real tools do (exit 6).
_ACCOUNT_TOOLS = r"""
_groups=" ${GROUPS_ON_IMAGE} "; _users=" "
_known() { local g; for g in ${1//,/ }; do [[ "$_groups" == *" $g "* ]] || return 6; done; }
getent() { case "$1" in group) _known "$2" ;; passwd) [[ "$_users" == *" $2 "* ]] ;; esac; }
groupadd() { _groups+="${!#} "; echo "CALL groupadd ${!#}"; }
useradd() {
    local user="${!#}" primary="${!#}" arg previous=
    for arg in "$@"; do
        [[ "$previous" != -g ]] || primary="$arg"
        previous="$arg"
    done
    [[ "$primary" == "$user" ]] || _known "$primary" || return
    _users+="${user} "
    echo "CALL useradd ${user} ${primary}"
}
usermod() { _known "$2" || return; echo "CALL usermod $3 $2"; }
"""


def create_service_users(
    *, absent: str = "",
) -> tuple[int, set[str], dict[str, tuple[str, set[str]]]]:
    """Run the installer's account step on an image without the group `absent`.

    Returns its exit status, the groups it made and user -> (primary group,
    supplementary groups)."""
    on_image = {"audio", "bluetooth", "input", "systemd-journal", "video"} - {absent}
    result = subprocess.run(
        ["bash", "-c", f'set -euo pipefail\n{_ACCOUNT_TOOLS}\n'
         f'source "{INSTALL_LIB_DIR}/service-users.sh"\ncreate_jasper_service_users'],
        env={"PATH": "/usr/bin:/bin", "GROUPS_ON_IMAGE": " ".join(sorted(on_image))},
        capture_output=True, text=True, timeout=20,
    )
    made: set[str] = set()
    users: dict[str, tuple[str, set[str]]] = {}
    for call in (line.split()[1:] for line in result.stdout.splitlines() if line.startswith("CALL ")):
        if call[0] == "groupadd":
            made.add(call[1])
        elif call[0] == "useradd":
            users[call[1]] = (call[2], set())
        else:
            users[call[1]][1].update(call[2].split(","))
    return result.returncode, made, users
