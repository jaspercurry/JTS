#!/usr/bin/env bash

# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

# One-time setup: log librespot in to a Spotify account, so that a cold start of "Hey Jarvis, play X"
# works before a phone has claimed the speaker.
#
# Without a login, the speaker is not in the account's Web API `devices()` list, and
# `start_playback(device=JTS)` has no target. A tap on JTS in the phone's Spotify app also logs it in
# (zeroconf addUser); this script uses librespot's --enable-oauth instead. With --system-cache, both
# survive a restart.
#
# SSH tunnel: librespot's OAuth callback is always http://127.0.0.1:8091, which is the machine of the
# browser and not the Pi.
#
# Usage:
#   bash scripts/claim-librespot.sh
#
# Target: see scripts/_lib.sh. OAUTH_PORT defaults to 8091.

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=_lib.sh
. "${SCRIPT_DIR}/_lib.sh"
OAUTH_PORT="${OAUTH_PORT:-8091}"
SYSTEM_CACHE="/var/cache/librespot"
# Interactive, so a password prompt is wanted when pubkey SSH is not set up: ssh keeps the first -o.
SSH_OPTS=(-o BatchMode=no "${SSH_BATCH_OPTS[@]}")

TUNNEL_SOCK="/tmp/jts-claim-librespot-$$.sock"
CLAIM_LOG="/tmp/jts-claim-librespot-$$.log"
CLAIM_PID_FILE="/tmp/jts-claim-librespot-$$.pid"
# The renderer's state at entry never decides the restore. librespot.service has the coordinator's
# Spotify marker as a condition, so an Off or a follower park during the long OAuth wait makes the
# restart below a clean skip.
RESTORE_COMPLETED=0

ssh_pi() { ssh "${SSH_OPTS[@]}" "${PI_USER}@${PI_HOST}" "$@"; }

cleanup() {
    set +e
    # By PID file, also after an early exit: another claim can run now, so never kill by pattern.
    ssh_pi "sudo pkill -F ${CLAIM_PID_FILE} 2>/dev/null || true; sudo rm -f ${CLAIM_PID_FILE} ${CLAIM_LOG}" \
        >/dev/null 2>&1 || true
    # After an early exit: the unit's own condition decides whether it may start.
    if [[ "${RESTORE_COMPLETED}" != "1" ]]; then
        ssh_pi 'sudo systemctl start librespot 2>/dev/null' >/dev/null 2>&1 || true
    fi
    if [[ -S "$TUNNEL_SOCK" ]]; then
        ssh -S "$TUNNEL_SOCK" -O exit "${PI_USER}@${PI_HOST}" 2>/dev/null || true
    fi
    set -e
}
trap cleanup EXIT INT TERM

echo "==> Verifying SSH access to ${PI_HOST}"
ssh_pi 'echo ok' >/dev/null

echo "==> Setting up local port forward localhost:${OAUTH_PORT} → ${PI_HOST}:${OAUTH_PORT}"
ssh -fN -M -S "$TUNNEL_SOCK" "${SSH_OPTS[@]}" \
    -L "${OAUTH_PORT}:127.0.0.1:${OAUTH_PORT}" \
    "${PI_USER}@${PI_HOST}"

echo "==> Stopping the regular librespot service"
ssh_pi 'sudo systemctl stop librespot'
# CacheDirectory= of the unit creates this only when librespot starts; for a source that stayed Off it
# is absent or has an earlier owner.
ssh_pi "sudo install -d -m 0700 ${SYSTEM_CACHE} && sudo chown -R librespot:audio ${SYSTEM_CACHE}"

echo "==> Starting librespot in OAuth mode (background, logging to ${CLAIM_LOG})"
# --backend pipe, --device /dev/null, --disable-discovery: no audio and no advertisement on the LAN.
ssh_pi "sudo -u librespot -g audio bash -c '
    nohup /usr/bin/librespot \
        --enable-oauth \
        --oauth-port ${OAUTH_PORT} \
        --system-cache ${SYSTEM_CACHE} \
        --name JTS-Claim \
        --backend pipe \
        --device /dev/null \
        --disable-discovery \
        > ${CLAIM_LOG} 2>&1 &
    echo \$! > ${CLAIM_PID_FILE}
'"

echo "==> Waiting for librespot to print the OAuth URL..."
URL=""
for _ in $(seq 1 30); do
    URL=$(ssh_pi "grep -oE 'https://accounts\.spotify\.com/authorize\?[^[:space:]]+' ${CLAIM_LOG} 2>/dev/null | head -1" || true)
    [[ -n "$URL" ]] && break
    sleep 0.5
done

if [[ -z "$URL" ]]; then
    echo "ERROR: librespot did not print an OAuth URL within 15s. Tail of log:"
    ssh_pi "tail -20 ${CLAIM_LOG} 2>/dev/null" || true
    exit 1
fi

echo
echo "==> Open this URL in your browser to sign in:"
echo "    $URL"
echo
if command -v open >/dev/null 2>&1; then
    open "$URL"
elif command -v xdg-open >/dev/null 2>&1; then
    xdg-open "$URL" >/dev/null 2>&1 || true
fi

echo "==> Sign in to Spotify, accept the permissions."
echo "    The browser will redirect to localhost:${OAUTH_PORT} via SSH tunnel."
echo "    Waiting up to 5 minutes for credentials to be saved..."
echo

DEADLINE=$(( $(date +%s) + 300 ))
SAVED=0
while [[ $(date +%s) -lt $DEADLINE ]]; do
    if ssh_pi "sudo test -e ${SYSTEM_CACHE}/credentials.json"; then
        SAVED=1
        break
    fi
    sleep 2
done

if [[ $SAVED -eq 0 ]]; then
    echo "ERROR: Timed out waiting for credentials. OAuth not completed?"
    echo "       Check the librespot log:  ssh ${PI_USER}@${PI_HOST} 'cat ${CLAIM_LOG}'"
    exit 1
fi

echo "==> ✓ Credentials saved at ${SYSTEM_CACHE}/credentials.json"
echo "==> Stopping OAuth-mode librespot"
ssh_pi "sudo pkill -F ${CLAIM_PID_FILE} 2>/dev/null; sudo rm -f ${CLAIM_PID_FILE} ${CLAIM_LOG}"
echo "==> Re-applying current Spotify source intent and speaker role"
# Restart, not start: a librespot that was enabled during the OAuth must load the new credentials. An
# Off or parked source skips.
ssh_pi 'sudo systemctl restart librespot'
RESTORE_COMPLETED=1
sleep 1

if ssh_pi 'sudo systemctl is-active librespot' >/dev/null; then
    echo
    echo "==> Done. librespot is logged in as your Spotify account."
    echo "    Try: 'Hey Jarvis, play Release Radar'"
elif ! ssh_pi 'test -e /run/jasper-source-intent/allowed/spotify' >/dev/null 2>&1; then
    echo
    echo "==> Done. Credentials saved; current Spotify source intent/role keeps it stopped."
else
    echo "WARNING: librespot is not active. Check:"
    echo "    ssh ${PI_USER}@${PI_HOST} 'sudo journalctl -u librespot -n 30'"
    exit 1
fi
