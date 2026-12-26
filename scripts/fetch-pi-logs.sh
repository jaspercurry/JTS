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

# Run the bash body on stdin on the speaker, with these arguments as its "$@". It fails only when ssh
# fails (the last `true`): a speaker may lack what a body reads.
remote_redacted() {
    { cat; echo true; } | ssh_remote "bash -s -- $(quote_args "$@")" | redact_jasper_diagnostics
}

# Point STEM-latest.EXT at the file of this fetch.
publish() {
    ln -sf "$1-${TS}.$2" "$OUT/$1-latest.$2"
    echo "  $1: $(wc -l < "$OUT/$1-${TS}.$2") lines" >&2
}

# fetch STEM EXT [ARG...] < body
fetch() {
    local stem="$1" ext="$2"
    shift 2
    if remote_redacted "$@" > "$OUT/${stem}-${TS}.${ext}"; then
        publish "$stem" "$ext"
    else
        echo "  ${stem}: failed" >&2
        rm -f "$OUT/${stem}-${TS}.${ext}"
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
    publish log-noise-summary txt
}

# Words, not an array: they are unit names, and bash 3.2 has no empty array under `set -u`. Only ssh
# exits 255. A speaker with a hung systemd gives no names, but its journal still answers.
units="$(jts_log_unit_names remote_argv)" || [[ $? != 255 ]] \
    || die "fetch-pi-logs: ${PI_USER}@${PI_HOST} does not answer"
[[ -n "$units" ]] || echo "  no unit names: the lines of all units are in combined" >&2
rm -f "$OUT"/*-latest.*

# One file for each unit, from one connection. A journal line starts with a date, "-- ", or, inside a
# message of many lines, spaces: never with "== ".
split_unit_logs() {
    awk -v out="$OUT" -v ts="$TS" '
        /^== .* ==$/ { close(file); file = out "/" $2 "-" ts ".log"; next }
        file != "" && $0 != "-- No entries --" { print > file }
    '
}
remote_redacted "$SINCE" $units <<'REMOTE' | split_unit_logs || echo "  unit logs: failed" >&2
since="$1"
shift
for unit in "$@"; do
    echo "== ${unit} =="
    journalctl -u "$unit" --since "$since" --no-pager --output=short-iso 2>/dev/null
done
REMOTE
for u in $units; do
    [[ ! -f "$OUT/${u}-${TS}.log" ]] || publish "$u" log
done

# Music, voice and DSP events on one timeline.
fetch combined log "$SINCE" "${JTS_LOG_UNITS[@]}" <<'REMOTE'
since="$1"
shift
journalctl --since "$since" --no-pager --output=short-iso "${@/#/--unit=}" 2>/dev/null
REMOTE

# Why did the box reset? The grep of the previous boot shows a watchdog, OOM, sudo or SSH cause.
fetch reboot-summary txt $units ssh <<'REMOTE'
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
REMOTE

fetch previous-boot-forensics log <<'REMOTE'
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
REMOTE

fetch previous-boot-timeline log <<'REMOTE'
echo "== previous boot tail (monotonic) =="
journalctl -b -1 -n 500 --no-pager --output=short-monotonic 2>/dev/null
REMOTE

fetch current-boot-timeline log <<'REMOTE'
echo "== current boot head (monotonic) =="
journalctl -b 0 -n 250 --no-pager --output=short-monotonic 2>/dev/null
REMOTE

fetch previous-boot-kernel log <<'REMOTE'
echo "== previous boot kernel warnings/errors =="
journalctl -b -1 -k -p warning..alert --no-pager --output=short-iso 2>/dev/null \
    | tail -1000
echo
echo "== previous boot kernel tail =="
journalctl -b -1 -k --no-pager --output=short-iso 2>/dev/null | tail -300
REMOTE

fetch current-boot-kernel log <<'REMOTE'
journalctl -b 0 -k -p warning..alert --no-pager --output=short-iso 2>/dev/null
REMOTE

# Each audio daemon's raw STATUS too: it survives a dead jasper-control, and /state drops outputd's
# chip_ref_writer.recent_writes.
fetch audio-runtime txt <<'REMOTE'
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
REMOTE

# Only the CACHED report (jasper/platform/doctor_contract.py owns its path), never a live run: the doctor
# opens PCMs on the ring lanes and may use 600 s and 256 MB, which a box in trouble cannot spare
# (ADR-0242). Its age goes to stderr.
fetch doctor json <<'REMOTE'
doctor_cache=/run/jasper-control/doctor-result.json
stat -c "doctor cache mtime: %y" "$doctor_cache" >&2
timeout 10 sudo -n cat "$doctor_cache"
REMOTE

fetch jasper.env txt "${JASPER_SECRET_ENV_FILES[@]}" <<'REMOTE'
sudo sh -c 'for f do [ -r "$f" ] || continue; echo "== $f =="; cat "$f"; done' sh "$@" 2>/dev/null
REMOTE

# The shipped baseline. config_path in /var/lib/camilladsp/outputd-statefile.yml names the graph in use.
fetch camilladsp yml <<'REMOTE'
cat /etc/camilladsp/outputd-cutover.yml 2>/dev/null
REMOTE
fetch camilladsp-statefile yml <<'REMOTE'
sudo cat /var/lib/camilladsp/outputd-statefile.yml 2>/dev/null
REMOTE

fetch asoundrc txt <<'REMOTE'
cat /etc/asound.conf 2>/dev/null
REMOTE

fetch alsa-devices txt <<'REMOTE'
for list in "aplay -L" "arecord -L" "aplay -l" "arecord -l"; do
    echo "== ${list} =="
    $list 2>/dev/null
done
REMOTE

fetch systemctl txt $units <<'REMOTE'
systemctl status --no-pager "$@" 2>/dev/null
REMOTE

fetch sessions txt <<'REMOTE'
sqlite3 /var/lib/jasper/usage.db 'SELECT id, started_at, ended_at, input_tokens, output_tokens, cost_usd FROM sessions ORDER BY id DESC LIMIT 20' 2>/dev/null
REMOTE

write_log_noise_summary

echo "Done. Latest snapshot:" >&2
ls -1 "$OUT"/*-latest.* 2>/dev/null | sed 's|^|  |' >&2
