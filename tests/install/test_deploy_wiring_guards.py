# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import math
import re
from pathlib import Path

import pytest

from tests import nginx_site
from tests._shell_corpus import shell_files
from tests.install_surface import installer_shell_paths
from tests.install.test_install_core_audio_graph_loop import staged_file_copies
from tests.systemd_unit_helpers import seconds_for, value_for, values_for

_REPO = Path(__file__).resolve().parents[2]
_DEPLOY = _REPO / "deploy"

_INSTALL_SCRIPTS = installer_shell_paths()


# deploy/ subtrees whose every file must be staged onto the Pi by an install step.
_SHIPPED_GLOBS = (
    "systemd/**/*",
    "udev/*.rules",
    "polkit/*.rules",
    "bin/*",
    "usbsink/*",
    "nginx/*.conf",
)

# Each entry must carry a reason. Stale entries fail.
_NOT_INSTALLED_ALLOWLIST: dict[str, str] = {}

_INSTALL_REF_RE = re.compile(r'\$\{REPO_DIR\}"?/(deploy/[^"\'\s)]+)')

# An install-rows table (_install_file_rows in deploy/lib/install/systemd-units.sh)
# holds bash rows of `"<octal-mode> deploy/<src> <dest>"` and prepends
# `${REPO_DIR}/` only at the call site, so _INSTALL_REF_RE misses them.
_INSTALL_ROW_REF_RE = re.compile(r'"[0-7]{3,4}\s+(deploy/[^"\'\s]+)\s')


# Referenced deploy paths that may be absent: the install script checks for
# them and no-ops. Stale entries fail.
_OPTIONAL_INSTALL_REFS: dict[str, str] = {}


def _install_refs(tmp_path: Path) -> set[str]:
    refs: set[str] = set()
    for script in _INSTALL_SCRIPTS:
        text = script.read_text()
        refs.update(_INSTALL_REF_RE.findall(text))
        refs.update(_INSTALL_ROW_REF_RE.findall(text))
    refs = {ref for ref in refs if "$" not in ref}
    for profile in ("full", "streambox"):
        for source, _ in staged_file_copies(tmp_path / profile, f"_stage_unit_files {profile}"):
            path = Path(source)
            if path.is_relative_to(_REPO):
                refs.add(path.relative_to(_REPO).as_posix())
    return refs


def _shipped_files() -> list[Path]:
    files: list[Path] = []
    for pattern in _SHIPPED_GLOBS:
        files.extend(p for p in _DEPLOY.glob(pattern) if p.is_file())
    return sorted(set(files))


def test_every_shipped_deploy_artifact_has_an_install_step(tmp_path):
    refs = _install_refs(tmp_path)

    covered: set[Path] = set()
    for ref in refs:
        rel = ref.rstrip("/")
        if "*" in rel:
            covered.update(p for p in _REPO.glob(rel) if p.is_file())
        else:
            path = _REPO / rel
            if path.is_dir():
                covered.update(p for p in path.rglob("*") if p.is_file())
            else:
                covered.add(path)

    missing = [
        str(p.relative_to(_REPO))
        for p in _shipped_files()
        if p not in covered and str(p.relative_to(_REPO)) not in _NOT_INSTALLED_ALLOWLIST
    ]
    assert not missing, (
        "Shipped deploy artifacts with no ${REPO_DIR}/deploy/... install "
        f"reference in install.sh / deploy/lib/install/*.sh: {missing}. "
        "A unit/rule/script that install.sh never stages silently never "
        "reaches the Pi. Add the install step, or allowlist with a reason "
        "in _NOT_INSTALLED_ALLOWLIST."
    )

    stale_allowlist = [
        rel for rel in _NOT_INSTALLED_ALLOWLIST
        if not (_REPO / rel).is_file() or (_REPO / rel) in covered
    ]
    assert not stale_allowlist, (
        f"Stale _NOT_INSTALLED_ALLOWLIST entries (file gone or now installed): "
        f"{stale_allowlist} — remove them so the list only shrinks."
    )


def test_every_install_deploy_reference_resolves(tmp_path):
    refs = _install_refs(tmp_path)
    broken = []
    for ref in sorted(refs):
        rel = ref.rstrip("/")
        if rel in _OPTIONAL_INSTALL_REFS:
            continue
        if "*" in rel:
            if not list(_REPO.glob(rel)):
                broken.append(ref)
        elif not (_REPO / rel).exists():
            broken.append(ref)
    assert not broken, (
        f"install scripts reference deploy sources that do not exist: {broken}. "
        "A renamed/deleted source file left a stale install line — this "
        "breaks `bash install.sh` on the next deploy. (Genuinely optional, "
        "existence-guarded sources go in _OPTIONAL_INSTALL_REFS.)"
    )

    stale_optional = [
        rel for rel in _OPTIONAL_INSTALL_REFS
        if rel not in refs or (_REPO / rel).exists()
    ]
    assert not stale_optional, (
        f"Stale _OPTIONAL_INSTALL_REFS entries (no longer referenced, or now "
        f"committed to the tree): {stale_optional} — remove them."
    )


_ENV_FILE_RE = re.compile(r"^EnvironmentFile=-?(\S+)", re.MULTILINE)


def _unit_files() -> list[Path]:
    return sorted(p for p in _DEPLOY.glob("systemd/**/*") if p.is_file())


def test_wizard_env_files_load_after_jasper_env():
    """systemd applies EnvironmentFile= directives in order and the later one
    wins: the wizard-owned files must override jasper.env."""
    violations = []
    for unit in _unit_files():
        paths = _ENV_FILE_RE.findall(unit.read_text())
        if "/etc/jasper/jasper.env" not in paths:
            continue
        base_idx = paths.index("/etc/jasper/jasper.env")
        for idx, path in enumerate(paths):
            if path.startswith("/var/lib/jasper/") and idx < base_idx:
                violations.append(f"{unit.relative_to(_REPO)}: {path} sourced before jasper.env")
    assert not violations, (
        "Wizard env files sourced BEFORE /etc/jasper/jasper.env — operator "
        f"values would override the wizard's: {violations}"
    )


_WANTS_RE = re.compile(r'SYSTEMD_WANTS\}\+="([^"]+)"')


def _shipped_unit_name(wants_target: str) -> str:
    """udev instantiates a template with the event's %k; the file ships as @."""
    return wants_target.replace("@%k.service", "@.service")


def test_udev_systemd_wants_units_are_shipped():
    missing = []
    for rules in sorted(_DEPLOY.glob("udev/*.rules")):
        for unit in _WANTS_RE.findall(rules.read_text()):
            if not (_DEPLOY / "systemd" / _shipped_unit_name(unit)).is_file():
                missing.append(f"{rules.relative_to(_REPO)} -> {unit}")
    assert not missing, (
        "udev rules request units that don't ship in deploy/systemd/: "
        f"{missing}. udev silently drops unknown SYSTEMD_WANTS targets, "
        "so the hotplug self-heal path becomes a no-op."
    )


# Socket-backed ports with deliberately no nginx route. Stale entries fail.
_SOCKET_ONLY_PORTS: dict[int, str] = {}

# nginx 127.0.0.1 upstreams deliberately not socket-activated. Stale entries fail.
_NGINX_ONLY_PORTS = {
    8780: "jasper-control — always-on daemon (jasper-control.service), "
          "not a socket-activated wizard",
}

_LISTEN_RE = re.compile(r"^ListenStream=127\.0\.0\.1:(\d+)", re.MULTILINE)
_PROXY_RE = re.compile(r"proxy_pass\s+http://127\.0\.0\.1:(\d+)")


def test_wizard_socket_ports_match_nginx_upstreams():
    """A ListenStream with no proxy_pass is an unreachable backend; a proxy_pass
    with no socket (or jasper-control) behind it is a 502."""
    socket_ports: dict[int, str] = {}
    for sock in sorted(_DEPLOY.glob("systemd/jasper-*.socket")):
        for port in _LISTEN_RE.findall(sock.read_text()):
            socket_ports[int(port)] = sock.name
    nginx_ports = {int(p) for p in _PROXY_RE.findall(nginx_site.conf_text("full"))}

    unrouted = {
        port: socket_ports[port]
        for port in socket_ports
        if port not in nginx_ports and port not in _SOCKET_ONLY_PORTS
    }
    assert not unrouted, (
        f"ListenStream ports with no nginx proxy_pass: {unrouted} — the "
        "wizard is unreachable through jts.local. Add the nginx location "
        "or allowlist in _SOCKET_ONLY_PORTS with a reason."
    )

    unbacked = sorted(
        port for port in nginx_ports
        if port not in socket_ports and port not in _NGINX_ONLY_PORTS
    )
    assert not unbacked, (
        f"nginx proxy_pass ports with no ListenStream in deploy/systemd/jasper-*.socket: "
        f"{unbacked} — that route 502s (PR #118). Add the ListenStream or "
        "allowlist in _NGINX_ONLY_PORTS with a reason."
    )

    stale = sorted(
        [p for p in _SOCKET_ONLY_PORTS if p not in socket_ports or p in nginx_ports]
        + [p for p in _NGINX_ONLY_PORTS if p not in nginx_ports or p in socket_ports]
    )
    assert not stale, (
        f"Stale parity-allowlist entries: {stale} — the exception no longer "
        "exists; remove it so the allowlists only shrink."
    )


def _location_matches(mod: str, path: str, uri: str) -> bool:
    path = path.strip("\"'")  # nginx accepts quoted location paths
    if mod in ("", "^~"):
        return uri.startswith(path)
    if mod in ("~", "~*"):
        return re.search(path, uri, re.IGNORECASE if mod == "~*" else 0) is not None
    return False


@pytest.mark.parametrize("callback", ["/spotify/oauth-callback", "/google/callback"])
@pytest.mark.parametrize("profile", tuple(nginx_site.PROFILE_CONFS))
def test_oauth_callbacks_are_never_logged(profile, callback):
    """Non-negotiable 3: OAuth codes in callback query strings must not reach nginx's logs."""
    servers = nginx_site.servers(nginx_site.conf_text(profile))
    assert {frozenset({80})} <= {ports for ports, _ in servers}
    for ports, locations in servers:
        # An exact match wins outright and proxies the code, so an upstream failure
        # would also log it at error level. Otherwise nginx picks one of the matching
        # locations, so each must be unlogged.
        exact = ("=", callback) in locations
        candidates = (
            [("=", callback)]
            if exact
            else [key for key in locations if _location_matches(*key, callback)]
        )
        assert candidates, ports
        for key in candidates:
            lines = {line.strip() for line in locations[key].splitlines()}
            assert "access_log off;" in lines, (ports, key)
            if exact:
                error_logs = {line for line in lines if line.startswith("error_log ")}
                assert error_logs and all(
                    re.fullmatch(r"error_log \S+ emerg;", line) for line in error_logs
                ), (ports, key, error_logs)


def test_librespot_backs_off_below_its_start_limit():
    """A start that Spotify refuses (librespot-org/librespot#1771) must keep
    retrying: a start limit would park the renderer until someone restarts it.

    systemd grows the delay from ``RestartSec`` to ``RestartMaxDelaySec`` over
    ``RestartSteps`` auto-restarts.
    """
    text = (_DEPLOY / "systemd" / "librespot.service").read_text(encoding="utf-8")
    interval = seconds_for(text, "StartLimitIntervalSec", default=10.0)
    if math.isinf(interval):
        return  # no start limit, nothing to park at
    burst = int(value_for(text, "StartLimitBurst") or 5)
    # RestartSec=0 means "at once", not the "no timeout" seconds_for reads it as.
    first = seconds_for(text, "RestartSec", default=0.1)
    first = 0.0 if math.isinf(first) else first
    ceiling = seconds_for(text, "RestartMaxDelaySec", default=math.inf)
    steps = int(value_for(text, "RestartSteps") or 0)

    def delay(n: int) -> float:
        if n <= 1 or not steps or not first or math.isinf(ceiling) or first >= ceiling:
            return first
        return ceiling if n > steps else first * (ceiling / first) ** ((n - 1) / steps)

    starts = [0.0]
    for n in range(1, 3 * burst):
        starts.append(starts[-1] + delay(n))
    busiest = max(sum(1 for t in starts if s <= t < s + interval) for s in starts)
    assert busiest < burst


# Each spelling turned every macOS lane red: GNU-only `sed -i` (#3021) and
# bash-4 builtins (#3015). Drop this guard if no lane executes deploy/ shell
# outside the Pi's dialect.
_NON_PORTABLE_SPELLINGS = (
    (
        "GNU-only in-place sed — BSD sed reads `-i`'s backup suffix as the "
        "NEXT ARGUMENT, so it parses the sed program as the suffix",
        # Only sed's own arguments (stop at a pipe, `;` or `&`), so a later
        # `grep -i` does not count. The shell strips the quotes of `-i''`, so
        # that counts too. `-i.bak` is the one accepted spelling.
        re.compile(r"\bsed\b[^\n|;&]*?\s(?:-i(?=['\"]|[\s\\]|$)|--in-place)"),
        "sed_inplace FILE EXPRESSION... from deploy/lib/jasper-sed-inplace.sh "
        "— but only install-time shell can source it from the deploy checkout; "
        "it is NOT installed to /usr/local/lib/jasper/. A deploy/bin script that runs "
        "on the Pi must inline `sed -i.bak` + `rm -f` instead",
    ),
    (
        "bash-4-only builtin — macOS /bin/bash is 3.2",
        re.compile(
            r"\b(?:mapfile|readarray)\b"
            r"|\b(?:declare|local|typeset)\s+-[A-Za-z]*A"
        ),
        "a `while IFS= read -r` loop, or parallel indexed arrays with a "
        "linear scan",
    ),
)


@pytest.mark.parametrize(
    ("reason", "pattern", "remedy"),
    _NON_PORTABLE_SPELLINGS,
    ids=("gnu-only-sed-inplace", "bash-4-only-builtins"),
)
def test_deploy_shell_stays_in_the_portable_dialect(reason, pattern, remedy):
    sources = shell_files("deploy")
    assert len(sources) >= 25, (
        f"shell-file selection collapsed to {len(sources)} files — the scan, "
        "not the tree, is what broke."
    )

    offenders = []
    for path in sources:
        lines = path.read_text(encoding="utf-8").splitlines()
        for lineno, line in enumerate(lines, start=1):
            if line.lstrip().startswith("#"):
                continue
            if pattern.search(line):
                offenders.append(f"{path.relative_to(_REPO)}:{lineno}")
    assert not offenders, f"{reason}: {offenders}. Use {remedy}."


_IDENTITY_ONESHOT = "jasper-identity-reconcile.service"
_SYSTEMD = _REPO / "deploy" / "systemd"


@pytest.mark.parametrize(
    "reader", ["jasper-voice.service", "jasper-control.service"],
)
def test_start_time_hostname_readers_order_behind_the_identity_oneshot(reader):
    """Both resolve the speaker's name ONCE at start. Before= orders only units
    already in the transaction, so each reader must also pull the oneshot in."""
    assert _IDENTITY_ONESHOT in values_for(
        (_SYSTEMD / reader).read_text(encoding="utf-8"), "Wants",
    )
    assert reader in values_for(
        (_SYSTEMD / _IDENTITY_ONESHOT).read_text(encoding="utf-8"), "Before",
    )


# Remove when the installer stops mutating /opt/jasper in place.
_INSTALL_MARKER_GATE = "!/run/jasper-install/in_progress"

# Async-activated units that carry no gate, each with the reason. Explicit,
# because an ExecStart can be a bash wrapper that execs venv Python
# (jasper-wifi-recover). Stale entries fail.
_UNGATED_ASYNC_UNITS = {
    "jasper-identity-reconcile.service": "pure bash; no /opt/jasper reference",
    "jasper-recover.service": "pure bash; skips its sweep on the marker itself, "
                              "so its OnUnitActiveSec= timer keeps re-arming",
    "jasper-wifi-recover.service": "bash recovery that must keep running during a "
                                   "long install; its Python branch self-gates on "
                                   "the marker instead",
}


def _async_activated_units() -> set[str]:
    """Units that something other than the installer can start mid-install.

    Path-activated services are excluded: a Condition there leaves the .path
    re-triggering until TriggerLimitBurst fails it, so the installer stops them.
    """
    units: set[str] = set()
    for rules in sorted(_DEPLOY.glob("udev/*.rules")):
        units.update(
            _shipped_unit_name(u)
            for u in _WANTS_RE.findall(rules.read_text(encoding="utf-8"))
        )
    for timer in sorted(_DEPLOY.glob("systemd/*.timer")):
        unit = value_for(timer.read_text(encoding="utf-8"), "Unit")
        units.add(unit or f"{timer.stem}.service")
    for watcher in sorted(_DEPLOY.glob("systemd/*.path")):
        unit = value_for(watcher.read_text(encoding="utf-8"), "Unit")
        units.discard(unit or f"{watcher.stem}.service")
    return units


def test_async_activated_units_are_gated_on_the_install_marker():
    """The recurrence risk is a new udev rule or timer without the gate."""
    async_units = _async_activated_units()
    # In the set only through the udev chain (#4123): its absence means a broken derivation.
    assert "jasper-audio-hardware-reconcile.service" in async_units
    assert _UNGATED_ASYNC_UNITS.keys() <= async_units
    gated = {
        unit.name
        for unit in sorted(_DEPLOY.glob("systemd/*.service"))
        if unit.is_file()
        and _INSTALL_MARKER_GATE
        in values_for(unit.read_text(encoding="utf-8"), "ConditionPathExists")
    }
    assert gated == async_units - _UNGATED_ASYNC_UNITS.keys()
