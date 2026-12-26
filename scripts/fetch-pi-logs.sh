#!/usr/bin/env bash

# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

# Pull recent logs and configs from the Pi into ./logs/, redacted before they reach the disk. Keeps a
# timestamped copy; *-latest.* points at this fetch. A unit without lines has no file.
#
# Usage:
#   bash scripts/fetch-pi-logs.sh
#   SINCE='10 minutes ago' bash scripts/fetch-pi-logs.sh
#   PI_HOST=192.168.1.42 PI_USER=pi bash scripts/fetch-pi-logs.sh

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=_lib.sh
. "${SCRIPT_DIR}/_lib.sh"
SINCE="${SINCE:-1 hour ago}"

OUT="$REPO_ROOT/logs"
mkdir -p "$OUT"
TS="$(date -u +%Y%m%dT%H%M%SZ)"

# shellcheck disable=SC1091
. "$REPO_ROOT/scripts/_diagnostic_redaction.sh"

echo "Fetching logs from ${PI_USER}@${PI_HOST} (since '$SINCE') → $OUT/" >&2

remote_argv() {
    ssh_remote "$(quote_args "$@")"
}

# Run the bash body on stdin on the speaker, with these arguments as its "$@".
remote_redacted() {
    ssh_remote "bash -s -- $(quote_args "$@")" | redact_jasper_diagnostics
}

# fetch_remote_bash STEM EXT [ARG...] < body
fetch_remote_bash() {
    local stem="$1"
    local ext="$2"
    local out="$OUT/${stem}-${TS}.${ext}"
    shift 2
    if remote_redacted "$@" > "$out"; then
        local size
        size=$(wc -l < "$out")
        echo "  ${stem}: ${size} lines" >&2
        ln -sf "$(basename "$out")" "$OUT/${stem}-latest.${ext}"
    else
        echo "  ${stem}: failed" >&2
        rm -f "$out"
    fi
}

write_log_noise_summary() {
    local out="$OUT/log-noise-summary-${TS}.txt"
    local inputs=()
    local f
    for f in "$OUT"/*-"$TS".log \
        "$OUT"/systemctl-"$TS".txt \
        "$OUT"/reboot-summary-"$TS".txt; do
        [[ -f "$f" ]] && inputs+=("$f")
    done

    {
        echo "== line counts =="
        if ((${#inputs[@]})); then
            for f in "${inputs[@]}"; do
                printf "%8d %s\n" "$(wc -l < "$f")" "$(basename "$f")"
            done | sort -nr | head -50
        fi
        echo
        echo "== top repeated message fingerprints =="
        if ((${#inputs[@]})); then
            awk '
                function fingerprint(line) {
                    sub(/^[0-9-]+T[0-9:.+-]+[[:space:]]+[^[:space:]]+[[:space:]]+/, "", line)
                    gsub(/\[[0-9]+\]/, "[#]", line)
                    gsub(/[0-9]{4}-[0-9]{2}-[0-9]{2}[T ][0-9:.+-]+/, "<ts>", line)
                    gsub(/[0-9]+/, "#", line)
                    gsub(/[[:space:]]+/, " ", line)
                    return line
                }
                {
                    key = fingerprint($0)
                    if (key != "") {
                        count[key]++
                    }
                }
                END {
                    for (key in count) {
                        if (count[key] > 1) {
                            printf "%d\t%s\n", count[key], key
                        }
                    }
                }
            ' "${inputs[@]}" \
                | sort -nr \
                | head -50 \
                | awk -F '\t' '{ printf "%8d %s\n", $1, $2 }'
        fi
    } > "$out"
    ln -sf "$(basename "$out")" "$OUT/log-noise-summary-latest.txt"
    echo "  log-noise-summary: $(wc -l < "$out") lines" >&2
}

units=()
while IFS= read -r u; do
    units+=("$u")
done < <(jts_log_unit_names remote_argv)
[[ ${#units[@]} -gt 0 ]] || die "fetch-pi-logs: could not list the units of ${PI_USER}@${PI_HOST}"
rm -f "$OUT"/*-latest.*

# One file for each unit, from one connection. A journal line starts with a date, "-- ", or, inside a
# message of many lines, spaces: never with "== ".
split_unit_logs() {
    awk -v out="$OUT" -v ts="$TS" '
        /^== .* ==$/ { close(file); file = out "/" $2 "-" ts ".log"; next }
        file != "" && $0 != "-- No entries --" { print > file }
    '
}
remote_redacted "$SINCE" "${units[@]}" <<'REMOTE' | split_unit_logs || echo "  unit logs: failed" >&2
since="$1"
shift
for unit in "$@"; do
    echo "== ${unit} =="
    journalctl -u "$unit" --since "$since" --no-pager --output=short-iso 2>/dev/null
done
true
REMOTE
for u in "${units[@]}"; do
    out="${u}-${TS}.log"
    [[ -f "$OUT/$out" ]] || continue
    echo "  ${u}: $(wc -l < "$OUT/$out") lines" >&2
    ln -sf "$out" "$OUT/${u}-latest.log"
done

# Music, voice and DSP events on one timeline.
fetch_remote_bash "combined" "log" "$SINCE" "${JTS_LOG_UNITS[@]}" <<'REMOTE'
since="$1"
shift
journalctl --since "$since" --no-pager --output=short-iso "${@/#/--unit=}" 2>/dev/null
true
REMOTE

# Why did the box reset? The grep of the previous boot shows a watchdog, OOM, sudo or SSH cause.
fetch_remote_bash "reboot-summary" "txt" "${units[@]}" ssh <<'REMOTE'
set +e
echo "== collection =="
date --iso-8601=seconds
hostname
echo
echo "== boots =="
journalctl --list-boots --no-pager 2>&1
echo
echo "== uptime =="
uptime -s 2>&1
uptime -p 2>&1
echo "/proc/uptime: $(cat /proc/uptime 2>&1)"
awk '/^btime / { print "btime_epoch: " $2 }' /proc/stat 2>&1
echo
echo "== clock =="
timedatectl status 2>&1
echo
echo "== last reboot/shutdown records =="
last -x reboot shutdown 2>/dev/null | head -20
echo
echo "== build =="
sudo cat /var/lib/jasper/build.txt 2>&1
echo
echo "== failed units =="
systemctl --failed --no-pager 2>&1
echo
echo "== memory =="
free -h 2>&1
echo
if command -v swapon >/dev/null 2>&1; then
    swapon --show 2>&1
elif [ -x /usr/sbin/swapon ]; then
    /usr/sbin/swapon --show 2>&1
else
    cat /proc/swaps 2>&1
fi
echo
cat /proc/pressure/memory 2>&1
echo
echo "== cgroup controllers =="
cat /sys/fs/cgroup/cgroup.controllers 2>&1
echo
echo "== jasper unit memory policy/current peaks =="
systemctl show "$@" -p Id \
    -p Slice -p OOMScoreAdjust -p MemoryCurrent -p MemoryPeak \
    -p MemoryHigh -p MemoryMax -p MemorySwapMax --no-pager 2>&1
echo
echo "== slice memory events =="
for dir in \
    /sys/fs/cgroup/jts.slice \
    /sys/fs/cgroup/jts.slice/jts-audio.slice \
    /sys/fs/cgroup/jts.slice/jts-mic.slice; do
    [ -d "$dir" ] || continue
    echo "-- $dir --"
    cat "$dir/memory.current" 2>/dev/null
    cat "$dir/memory.peak" 2>/dev/null
    cat "$dir/memory.events" 2>/dev/null
    cat "$dir/memory.swap.current" 2>/dev/null
done
echo
echo "== pi throttling =="
if command -v vcgencmd >/dev/null 2>&1; then
    vcgencmd get_throttled 2>&1
else
    echo "vcgencmd unavailable"
fi
true
REMOTE

fetch_remote_bash "previous-boot-forensics" "log" <<'REMOTE'
set +e
echo "== previous boot OOM/watchdog/reset clues =="
journalctl -b -1 --no-pager --output=short-iso 2>/dev/null \
    | grep -Ei 'out of memory|invoked oom-killer|killed process|oom-kill|watchdog|hung task|blocked for more than|panic|kernel bug|segfault|reboot|shutdown|power' \
    | tail -1000
echo
echo "== previous boot operator breadcrumbs =="
journalctl -b -1 --no-pager --output=short-iso 2>/dev/null \
    | grep -Ei 'sshd.*Accepted|sshd.*session opened|sshd.*session closed|sshd.*Received disconnect|sshd.*Disconnected|sudo\[[0-9]+\]:.*COMMAND=' \
    | grep -Ei 'sshd|COMMAND=(/opt/jasper/\.venv/bin/python -|/usr/bin/python3? -|python3? -|(/usr/bin/)?systemd-run .*--unit=jts-diagnostic-|bash /[^ ]+/jts/deploy/install\.sh|/usr/bin/cat /var/lib/jasper/build\.txt)' \
    | sed -E 's#(COMMAND=(/usr/bin/)?systemd-run .*-- /usr/bin/bash -lc ).*#\1<diagnostic-command-redacted>#' \
    | tail -200
true
REMOTE

fetch_remote_bash "previous-boot-timeline" "log" <<'REMOTE'
set +e
echo "== previous boot tail (monotonic) =="
journalctl -b -1 -n 500 --no-pager --output=short-monotonic 2>/dev/null
true
REMOTE

fetch_remote_bash "current-boot-timeline" "log" <<'REMOTE'
set +e
echo "== current boot head (monotonic) =="
journalctl -b 0 -n 250 --no-pager --output=short-monotonic 2>/dev/null
true
REMOTE

fetch_remote_bash "previous-boot-kernel" "log" <<'REMOTE'
set +e
echo "== previous boot kernel warnings/errors =="
journalctl -b -1 -k -p warning..alert --no-pager --output=short-iso 2>/dev/null \
    | tail -1000
echo
echo "== previous boot kernel tail =="
journalctl -b -1 -k --no-pager --output=short-iso 2>/dev/null | tail -300
true
REMOTE

fetch_remote_bash "current-boot-kernel" "log" <<'REMOTE'
set +e
journalctl -b 0 -k -p warning..alert --no-pager --output=short-iso 2>/dev/null
true
REMOTE

# Each audio daemon's raw STATUS too: it survives a dead jasper-control, and /state drops outputd's
# chip_ref_writer.recent_writes.
fetch_remote_bash "audio-runtime" "txt" <<'REMOTE'
set +e
JASPER_PYTHON=/opt/jasper/.venv/bin/python
echo "== jasper-control /state =="
curl -fsS --max-time 10 http://127.0.0.1:8780/state 2>&1
echo
# One interpreter for both sockets: every jasper import costs seconds and
# tens of MB on the 415 MB Zero 2 W (ADR-0226).
sudo -n "$JASPER_PYTHON" - /run/jasper-fanin/control.sock \
    /run/jasper-outputd/control.sock 2>&1 <<'PY'
import json, sys
from jasper.platform.status_socket import read_status_socket_or_none
for sock in sys.argv[1:]:
    print(f"== STATUS {sock} ==")
    print(json.dumps(read_status_socket_or_none(sock), indent=2, sort_keys=True))
    print()
PY
true
REMOTE

# Only the CACHED report (jasper/platform/doctor_contract.py owns its path), never a live run: the doctor
# opens PCMs on the ring lanes and may use 600 s and 256 MB, which a box in trouble cannot spare
# (ADR-0242). Its age goes to stderr.
fetch_remote_bash "doctor" "json" <<'REMOTE'
set +e
doctor_cache=/run/jasper-control/doctor-result.json
stat -c "doctor cache mtime: %y" "$doctor_cache" >&2
timeout 10 sudo -n cat "$doctor_cache"
true
REMOTE

ssh_remote "sudo sh -c 'for f in ${JASPER_SECRET_ENV_FILES[*]}; do \
            [ -r \"\$f\" ] || continue; \
            echo \"== \$f ==\"; \
            cat \"\$f\"; \
        done' 2>/dev/null" \
    | redact_jasper_diagnostics \
    > "$OUT/jasper.env-${TS}.txt" 2>/dev/null || true
ln -sf "jasper.env-${TS}.txt" "$OUT/jasper.env-latest.txt" 2>/dev/null || true

# The shipped baseline. config_path in /var/lib/camilladsp/outputd-statefile.yml names the graph in use.
ssh_remote "cat /etc/camilladsp/outputd-cutover.yml 2>/dev/null" \
    > "$OUT/camilladsp-${TS}.yml" 2>/dev/null || true
ln -sf "camilladsp-${TS}.yml" "$OUT/camilladsp-latest.yml" 2>/dev/null || true
ssh_remote "sudo cat /var/lib/camilladsp/outputd-statefile.yml 2>/dev/null" \
    > "$OUT/camilladsp-statefile-${TS}.yml" 2>/dev/null || true
ln -sf "camilladsp-statefile-${TS}.yml" "$OUT/camilladsp-statefile-latest.yml" 2>/dev/null || true

ssh_remote "cat /etc/asound.conf 2>/dev/null" \
    > "$OUT/asoundrc-${TS}.txt" 2>/dev/null || true
ln -sf "asoundrc-${TS}.txt" "$OUT/asoundrc-latest.txt" 2>/dev/null || true

ssh_remote "echo '== aplay -L =='; aplay -L 2>/dev/null; \
        echo '== arecord -L =='; arecord -L 2>/dev/null; \
        echo '== aplay -l =='; aplay -l 2>/dev/null; \
        echo '== arecord -l =='; arecord -l 2>/dev/null" \
    > "$OUT/alsa-devices-${TS}.txt"
ln -sf "alsa-devices-${TS}.txt" "$OUT/alsa-devices-latest.txt"

fetch_remote_bash "systemctl" "txt" "${units[@]}" <<'REMOTE'
systemctl status --no-pager "$@" 2>/dev/null
true
REMOTE

ssh_remote "sqlite3 /var/lib/jasper/usage.db 'SELECT id, started_at, ended_at, input_tokens, output_tokens, cost_usd FROM sessions ORDER BY id DESC LIMIT 20' 2>/dev/null" \
    > "$OUT/sessions-${TS}.txt" 2>/dev/null || true
ln -sf "sessions-${TS}.txt" "$OUT/sessions-latest.txt" 2>/dev/null || true

write_log_noise_summary

echo "Done. Latest snapshot:" >&2
ls -1 "$OUT"/*-latest.* 2>/dev/null | sed 's|^|  |' >&2
