#!/usr/bin/env bash

# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

# Rename a speaker. Its name is the OS hostname, Avahi's mDNS name and JASPER_HOSTNAME (management
# allowlist, spoken URLs, OAuth bounce). `hostnamectl` alone changes only the first two.
#
#   1. The target answers, and no other device on the LAN has the new name.
#   2. Pi: hostnamectl and the 127.0.1.1 line of /etc/hosts.
#   3. Pi: JASPER_HOSTNAME in /etc/jasper/jasper.env.
#   4. Pi: restart avahi-daemon, run jasper-identity-reconcile.
#   5. Laptop: .env.local and CLAUDE.local.md.
#   6. A full deploy under the new name, whose checks show a rename that broke the web pages.
#
# Usage:
#   bash scripts/rename-speaker.sh jts4            # or jts4.local
#   bash scripts/rename-speaker.sh jts4 --no-deploy
#
# The current target comes from scripts/_lib.sh. Another checkout that names the old speaker needs its
# own `bash scripts/use <new>.local`.

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
# shellcheck source=_lib.sh
. "${SCRIPT_DIR}/_lib.sh"

NEW_RAW="${1:-}"
DEPLOY=1
if [[ "${2:-}" == "--no-deploy" ]]; then
    DEPLOY=0
fi

if [[ -z "$NEW_RAW" ]]; then
    echo "rename-speaker: new hostname required" >&2
    echo "  usage: bash scripts/rename-speaker.sh <new-name> [--no-deploy]" >&2
    echo "  example: bash scripts/rename-speaker.sh jts4" >&2
    exit 2
fi

if ! NEW_FQDN="$(normalize_speaker_hostname "$NEW_RAW")"; then
    echo "rename-speaker: '$NEW_RAW' is not a usable hostname (IPs not allowed)" >&2
    exit 2
fi
NEW_BASE="${NEW_FQDN%.local}"
if ! [[ "$NEW_BASE" =~ ^[a-z0-9]([a-z0-9-]*[a-z0-9])?$ ]]; then
    echo "rename-speaker: '$NEW_BASE' is not a valid mDNS label" \
         "(lowercase letters, digits, inner hyphens)" >&2
    exit 2
fi

SSH_TARGET="${PI_USER}@${PI_HOST}"
# 8 s, before the shared 5 (ssh keeps the first -o): a new mDNS name takes longer to resolve than an
# established one.
SSH_OPTS=(-o ConnectTimeout=8 "${SSH_BATCH_OPTS[@]}")

remote() {
    ssh "${SSH_OPTS[@]}" "$SSH_TARGET" "$@"
}
remote_sudo() {
    remote "sudo -n $1"
}

echo "==> Renaming ${PI_HOST} → ${NEW_FQDN}"

# deploy-to-pi.sh needs passwordless sudo too: docs/bringup.md "Passwordless sudo for unattended
# deploys".
remote_sudo "true" >/dev/null 2>&1 \
    || die "rename-speaker: cannot reach ${SSH_TARGET} with passwordless sudo"
remote_sudo "test -r /usr/local/lib/jasper/jasper-env-file.sh" >/dev/null 2>&1 \
    || die "rename-speaker: ${SSH_TARGET} is missing the shared env-file lib — run bash scripts/deploy-to-pi.sh first"

OLD_BASE="$(remote "hostname" | tr -d '[:space:]')"
if [[ "$OLD_BASE" == "$NEW_BASE" ]]; then
    echo "==> Hostname is already '${NEW_BASE}' — converging the derived surfaces only."
fi

# Does a DIFFERENT device have the name? Ask from the Pi: the laptop can be on another subnet or a VPN.
RESOLVED_IP="$(remote "avahi-resolve-host-name -4 ${NEW_FQDN} 2>/dev/null" \
    | awk '{print $2}' || true)"
if [[ -n "$RESOLVED_IP" ]]; then
    OWN_IPS="$(remote "hostname -I" || true)"
    if ! grep -qw "$RESOLVED_IP" <<<"$OWN_IPS"; then
        die "rename-speaker: ${NEW_FQDN} already resolves to ${RESOLVED_IP}" \
            "(not this speaker) — pick a different name"
    fi
fi

echo "==> [Pi] hostnamectl set-hostname ${NEW_BASE} (+ /etc/hosts)"
remote_sudo "hostnamectl set-hostname $(shell_quote "$NEW_BASE")"
# Raspberry Pi OS resolves its own name through the 127.0.1.1 line; a stale or missing one makes each
# sudo print 'unable to resolve host'. The regex above makes NEW_BASE safe to embed.
remote_sudo "bash -c 'if grep -qE \"^127\.0\.1\.1\" /etc/hosts; then \
sed -i \"s/^127\.0\.1\.1.*/127.0.1.1\t${NEW_BASE}/\" /etc/hosts; \
else printf \"127.0.1.1\t%s\n\" \"${NEW_BASE}\" >> /etc/hosts; fi'"

echo "==> [Pi] JASPER_HOSTNAME=${NEW_FQDN} in /etc/jasper/jasper.env"
remote_sudo "$(remote_env_file_set_cmd /etc/jasper/jasper.env JASPER_HOSTNAME "$NEW_FQDN" 0640 0755)"

echo "==> [Pi] restart avahi-daemon + refresh identity snapshot"
remote_sudo "systemctl restart avahi-daemon"
remote_sudo "systemctl start jasper-identity-reconcile" || \
    echo "  (identity reconcile not installed yet — deploy will install it)"

echo "==> [laptop] pointing this checkout at ${NEW_FQDN}"
PEER_ID=""
if target_is_on_record; then
    PEER_ID="$(build_manifest_value "$(cat "${REPO_ROOT}/.env.local" 2>/dev/null)" PI_PEER_ID)"
fi
write_laptop_state "$NEW_FQDN" "$PI_USER" "${NEW_FQDN%%.*}" "$NEW_FQDN" "$PEER_ID"

echo "==> Waiting for ${NEW_FQDN} to answer (mDNS re-advertisement)…"
NEW_TARGET="${PI_USER}@${NEW_FQDN}"
for attempt in 1 2 3 4 5 6; do
    if ssh "${SSH_OPTS[@]}" "$NEW_TARGET" true 2>/dev/null; then
        break
    fi
    if [[ "$attempt" == 6 ]]; then
        echo "rename-speaker: ${NEW_FQDN} not reachable after rename." >&2
        echo "  The Pi answered at ${PI_HOST} moments ago; give mDNS a" >&2
        echo "  minute and retry: ssh ${NEW_TARGET}" >&2
        exit 1
    fi
    sleep 5
done

if [[ "$DEPLOY" == "1" ]]; then
    # The deploy restarts the daemons that read the name (spoken URLs, OAuth bounce) and probes the web
    # pages under the new Host.
    echo "==> Deploying under the new identity (daemon restarts, verification)"
    PI_HOST="$NEW_FQDN" PI_USER="$PI_USER" JASPER_HOSTNAME="$NEW_FQDN" \
        bash "${SCRIPT_DIR}/deploy-to-pi.sh"
    # jasper-voice reads its hostname at startup, and the deploy's reconcile restarts it only for a mic
    # change. try-restart leaves a parked voice parked.
    ssh "${SSH_OPTS[@]}" "$NEW_TARGET" "sudo -n systemctl try-restart jasper-voice" \
        >/dev/null 2>&1 || true
else
    echo "==> --no-deploy: daemon env is still on the old name."
    echo "    Finish later with: bash scripts/deploy-to-pi.sh"
fi

echo "==> Done. Speaker is ${NEW_FQDN}"
echo "    verify: ssh ${NEW_TARGET} sudo /opt/jasper/.venv/bin/jasper-doctor --all | grep 'identity coherence'"
echo "            — OS, mDNS and configured names agree"
echo "    note: an onboard-time ssh alias for the old name may linger in"
echo "    ~/.ssh/config; update its HostName if you use it."
