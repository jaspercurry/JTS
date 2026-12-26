#!/usr/bin/env bash

# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

# Run ON THE PI: logs, configs and ALSA state in one tarball, /tmp/jasper-bundle-<TS>.tar.gz.
#
#   sudo bash ~/jts/scripts/pi-bundle.sh
#
# Then, on the laptop:
#   scp <PI_USER>@jts.local:/tmp/jasper-bundle-*.tar.gz ./logs/
set -euo pipefail

TS=$(date -u +%Y%m%dT%H%M%SZ)
DIR=/tmp/jasper-bundle-${TS}
mkdir -p "$DIR"

since="${SINCE:-2 hours ago}"

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck disable=SC1091
. "${SCRIPT_DIR}/_diagnostic_redaction.sh"

units=()
while IFS= read -r u; do
    units+=("$u")
    journalctl -u "$u" --since "$since" --no-pager --output=short-iso \
        2>/dev/null | redact_jasper_diagnostics > "$DIR/${u}.log" || true
done < <(jts_log_unit_names)
journalctl --since "$since" --no-pager --output=short-iso "${JTS_LOG_UNITS[@]/#/--unit=}" \
    2>/dev/null | redact_jasper_diagnostics > "$DIR/combined.log" || true

dmesg -T --since "$since" 2>/dev/null | redact_jasper_diagnostics \
    > "$DIR/dmesg.log" || \
    dmesg 2>/dev/null | redact_jasper_diagnostics > "$DIR/dmesg.log" || true

{
    for f in "${JASPER_SECRET_ENV_FILES[@]}"; do
        [[ -r "$f" ]] || continue
        echo "== $f =="
        cat "$f"
    done
} | redact_jasper_diagnostics > "$DIR/jasper.env.txt" 2>/dev/null || true
# The shipped baseline. config_path in /var/lib/camilladsp/outputd-statefile.yml names the graph in use.
cat /etc/camilladsp/outputd-cutover.yml 2>&1 | redact_jasper_diagnostics > "$DIR/camilladsp.yml" || true
cat /var/lib/camilladsp/outputd-statefile.yml 2>&1 \
    | redact_jasper_diagnostics > "$DIR/camilladsp-statefile.yml" || true
cat /etc/asound.conf 2>&1 | redact_jasper_diagnostics > "$DIR/asoundrc" || true
cat /etc/modules-load.d/snd-aloop.conf 2>&1 | redact_jasper_diagnostics > "$DIR/snd-aloop.conf" || true

# Redacted: an operator's hotfix can have a secret in an inline Environment=.
for unit in jasper-camilla.service jasper-voice.service; do
    src="/etc/systemd/system/${unit}"
    [[ -r "$src" ]] || continue
    redact_jasper_diagnostics < "$src" > "$DIR/${unit}" 2>/dev/null || true
done

{
    echo "== aplay -L =="; aplay -L 2>&1
    echo; echo "== arecord -L =="; arecord -L 2>&1
    echo; echo "== aplay -l =="; aplay -l 2>&1
    echo; echo "== arecord -l =="; arecord -l 2>&1
} | redact_jasper_diagnostics > "$DIR/alsa-devices.txt" || true

systemctl status --no-pager "${units[@]}" \
    2>&1 | redact_jasper_diagnostics > "$DIR/systemctl-status.txt" || true

sqlite3 /var/lib/jasper/usage.db \
    'SELECT id, started_at, ended_at, input_tokens, output_tokens, cost_usd FROM sessions ORDER BY id DESC LIMIT 50' \
    2>/dev/null | redact_jasper_diagnostics > "$DIR/recent-sessions.txt" || true

{
    echo "== uname =="; uname -a
    echo; echo "== os-release =="; cat /etc/os-release
    echo; echo "== camilladsp =="; /opt/camilladsp/camilladsp --version 2>/dev/null
    echo; echo "== python pkgs =="; /opt/jasper/.venv/bin/pip freeze 2>/dev/null | grep -E '^(google-genai|pycamilladsp|openwakeword|sounddevice|spotipy|httpx|onnxruntime|numpy)='
    echo; echo "== meminfo =="; head -3 /proc/meminfo
} 2>/dev/null | redact_jasper_diagnostics > "$DIR/versions.txt" || true

TARBALL="/tmp/jasper-bundle-${TS}.tar.gz"
tar czf "$TARBALL" -C /tmp "$(basename "$DIR")"
rm -rf "$DIR"

echo "$TARBALL"
