#!/usr/bin/env bash
# Capture the latency budget that a real AirPlay sender negotiates with this speaker, and the AP2
# stream type. A bonded leader's lip-sync needs its downstream delay to fit inside that budget, which
# the sender CHOOSES for each session.
#
# READ-ONLY: shairport-sync already logs both. The latency line needs log_verbosity >= 1 and the stream
# type >= 2; the template ships 1, so the probe says when it cannot see the type.
#
# Usage:
#   bash scripts/airplay-latency-probe.sh             # watch for 120 s
#   DURATION=300 bash scripts/airplay-latency-probe.sh
#   PI_HOST=jts3.local bash scripts/airplay-latency-probe.sh
#
# Start the AirPlay session AFTER the probe: the lines are logged at session SETUP. A VIDEO app (TV,
# YouTube, QuickTime) stresses the lip-sync budget best.
set -euo pipefail
cd "$(dirname "$0")"
# shellcheck source=_lib.sh
. ./_lib.sh

DURATION="${DURATION:-120}"
# Checked, because it goes into a remote command.
if ! [[ "$DURATION" =~ ^[0-9]+$ ]]; then
    echo "DURATION must be a whole number of seconds (got: '${DURATION}')" >&2
    exit 2
fi
target="${PI_USER}@${PI_HOST}"

# shairport drops any debug(N) with N > log_verbosity (utilities/debug.c). An unreadable setting leaves
# this unknown, and the probe runs without the warning.
verbosity="$(ssh "$target" \
  "grep -hE '^[[:space:]]*log_verbosity' /etc/shairport-sync.conf 2>/dev/null" 2>/dev/null \
  | grep -oE '[0-9]+' | tail -1 || true)"
blind=0
if [[ "$verbosity" =~ ^[0-9]+$ ]] && (( verbosity < 2 )); then
    blind=1
    cat <<EOF
!! STREAM TYPE UNAVAILABLE: shairport-sync log_verbosity is ${verbosity} on
!! ${PI_HOST}; realtime-vs-buffered detection needs 2. Both markers are
!! debug(2) — rtsp.c:2890 (UDP realtime) and rtsp.c:2932 (TCP Buffered) —
!! and shairport drops any debug(N) with N > log_verbosity.
!! STILL REPORTED: a NON-DEFAULT negotiated budget, from the debug(1) line
!! at rtp.c:1698. But that line is logged only when the budget != 77175
!! frames, so a default-budget session logs NOTHING and is indistinguishable
!! from no session at all at this verbosity.

EOF
fi

cat <<EOF
Watching shairport-sync on ${PI_HOST} for ${DURATION}s (read-only).
>>> Now: AirPlay audio from a phone/Mac to this speaker. <<<
    A VIDEO app (TV / YouTube / QuickTime) stresses the lip-sync budget best.
    Start/re-start the AirPlay session now. Ctrl-C to stop early.

EOF

tmp="$(mktemp -t airplay-probe.XXXXXX)"
trap 'rm -f "$tmp"' EXIT

# The strings of the pinned shairport-sync 5.2.3:
#   rtsp.c:2890 debug(2) "... UDP realtime audio port opened: N."
#   rtsp.c:2932 debug(2) "... TCP Buffered Audio port opened: N."
#   rtp.c:1698  debug(1) "Stream-specified latency is N frames. Normally it is 77175."
#               Only on the AP2-REALTIME path and only when N is not 77175, so a session with the default
#               budget prints NOTHING. The summary below relies on that.
# "AP2 Realtime Audio Stream SETUP." is debug(4) and "Buffered Audio Stream SETUP" debug(3), so they are
# no use here. The port-opened pair has the same text and level in 4.3.7.
#
# The journal of a system unit needs the group adm or systemd-journal (the pi user is in adm on
# Raspberry Pi OS), or sudo.
ssh "$target" \
  "timeout ${DURATION} journalctl -u shairport-sync -f -n 0 -o cat 2>/dev/null" \
  | tee "$tmp" \
  | grep --line-buffered -iE 'audio port opened|Stream-specified latency is' || true

echo
echo "================ AirPlay budget summary ================"
# `|| true`: without a match, pipefail would end the script before the summary that explains it.
stream="$(grep -ioE '(UDP realtime|TCP buffered) audio port opened' "$tmp" \
  | grep -ioE 'realtime|buffered' | tr '[:upper:]' '[:lower:]' | sort -u | paste -sd', ' - || true)"
if [[ -n "$stream" ]]; then
    echo "Stream type(s) seen : ${stream}"
elif (( blind )); then
    echo "Stream type(s) seen : UNAVAILABLE (log_verbosity ${verbosity}, needs 2)"
fi

if grep -qiE 'Stream-specified latency is' "$tmp"; then
    echo "Negotiated latency  : NON-DEFAULT (sender overrode the ~2 s default)"
    grep -ioE 'Stream-specified latency is [0-9]+ frames' "$tmp" | sort -u \
      | sed 's/^/    /'
elif [[ -n "$stream" ]]; then
    echo "Negotiated latency  : DEFAULT (no 'Stream-specified latency' line)"
elif (( blind )); then
    echo "Negotiated latency  : CANNOT OBSERVE at log_verbosity ${verbosity}"
    echo "    Nothing was logged — but at this verbosity a default-budget"
    echo "    session and no session at all are INDISTINGUISHABLE. This run is"
    echo "    not evidence of an idle AirPlay, and not evidence of the default"
    echo "    budget. Raise log_verbosity to 2 and re-run to observe either."
else
    echo "No AirPlay session detected in the window."
    echo "    Start AirPlay audio to ${PI_HOST} and re-run. If you saw a"
    echo "    permissions error above, prefix the remote journalctl with sudo."
fi
if grep -qiE 'Stream-specified latency is' "$tmp" || [[ -n "$stream" ]]; then
    echo "Fit assessment      : see /state or jasper-doctor"
fi
