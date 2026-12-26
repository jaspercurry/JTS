#!/usr/bin/env bash

# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

# Pull the wake-event corpus (SQLite and one WAV per captured leg) from the Pi, for review and labels.
#
# Usage:
#   bash scripts/fetch-wake-events.sh
#   PI_HOST=192.168.1.42 bash scripts/fetch-wake-events.sh
#   NO_OPEN=1 bash scripts/fetch-wake-events.sh    # do not open Finder
#
# Writes ./wake-events/<UTC-timestamp>/, and points ./wake-events/latest at it:
#   wake-events.sqlite3     the whole database
#   <event_id>.<leg>.wav    6 s: 4 s before the wake and 2 s after it
#   index.csv, index.tsv    the metadata of each event, newest first

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=_lib.sh
. "${SCRIPT_DIR}/_lib.sh"

TS="$(date -u +%Y%m%dT%H%M%SZ)"
OUT="$REPO_ROOT/wake-events/${TS}"
mkdir -p "$OUT"

echo "Fetching wake-events corpus from ${PI_USER}@${PI_HOST} → $OUT/" >&2

REMOTE_SRC=/var/lib/jasper/wake-events

# sqlite3's backup gives a consistent copy while jasper-voice writes, without a write lock. Python,
# because the Pi needs no sqlite3 CLI. Owned by the SSH user, for the rsync.
ssh_remote "sudo /opt/jasper/.venv/bin/python -c \"
import sqlite3
src = sqlite3.connect('${REMOTE_SRC}/wake-events.sqlite3')
dst = sqlite3.connect('/tmp/wake-events.fetch.sqlite3')
src.backup(dst)
src.close()
dst.close()
\" && sudo chown ${PI_USER}:${PI_USER} /tmp/wake-events.fetch.sqlite3"

# A copy that rsync can read without sudo.
ssh_remote "
sudo rm -rf /tmp/wake-events-fetch
sudo mkdir -p /tmp/wake-events-fetch
# Glob expansion must run as root because /var/lib/jasper/ is mode
# 0750 root:root — the unprivileged shell that builds the cp command
# silently fails to expand ${REMOTE_SRC}/*.wav, leaving us with an
# empty staging dir. Wrap in 'sudo bash -c' so the shell that does
# the expansion is the root shell.
sudo bash -c 'cp -a ${REMOTE_SRC}/*.wav /tmp/wake-events-fetch/ 2>/dev/null || true'
sudo chown -R ${PI_USER}:${PI_USER} /tmp/wake-events-fetch
"

# -a keeps the mtimes, so the clips sort as on the Pi.
rsync -avz "${PI_USER}@${PI_HOST}:/tmp/wake-events.fetch.sqlite3" \
    "$OUT/wake-events.sqlite3" >/dev/null
rsync -avz "${PI_USER}@${PI_HOST}:/tmp/wake-events-fetch/" "$OUT/" \
    --exclude wake-events.fetch.sqlite3 >/dev/null

python3 - <<PY
import csv, sqlite3, sys
db = "${OUT}/wake-events.sqlite3"
conn = sqlite3.connect(db)
conn.row_factory = sqlite3.Row
# All columns the row review benefits from. Order chosen for
# spreadsheet readability: identifiers first, then scoring data,
# then context, then label fields at the end (where the user types).
cols = [
    "ts_utc", "event_id", "trigger_kind",
    "peak_score_aec_on", "peak_score_aec_off", "peak_score_dtln_aec",
    "peak_score_chip_aec_150", "peak_score_chip_aec_210",
    "peak_offset_ms_on", "peak_offset_ms_off", "peak_offset_ms_dtln",
    "peak_offset_ms_chip_aec_150", "peak_offset_ms_chip_aec_210",
    "outcome", "outcome_detail",
    "mic_muted",
    "mic_rms_dbfs_on", "mic_rms_dbfs_off", "mic_rms_dbfs_dtln",
    "mic_rms_dbfs_chip_aec_150", "mic_rms_dbfs_chip_aec_210",
    "music_active", "music_volume_db",
    "voice_provider", "wake_model", "threshold",
    "audio_on_path", "audio_off_path", "audio_dtln_path",
    "audio_chip_aec_150_path", "audio_chip_aec_210_path",
    "label", "label_notes",
]
existing = {r[1] for r in conn.execute("PRAGMA table_info(wake_events)")}
missing = [c for c in cols if c not in existing]
if missing:
    print(
        "  warning: wake_events DB lacks index columns: "
        + ", ".join(missing),
        file=sys.stderr,
    )
cols = [c for c in cols if c in existing]
rows = list(conn.execute(
    f"SELECT {', '.join(cols)} FROM wake_events ORDER BY ts_utc DESC"
))
# CSV — primary review format
with open("${OUT}/index.csv", "w", newline="") as f:
    w = csv.writer(f)
    w.writerow(cols)
    for r in rows:
        w.writerow([r[c] if r[c] is not None else "" for c in cols])
# TSV — kept for backward compat + grep/awk
with open("${OUT}/index.tsv", "w") as f:
    f.write("\t".join(cols) + "\n")
    for r in rows:
        vals = []
        for c in cols:
            v = r[c] if r[c] is not None else ""
            # Tabs/newlines in free-form fields (outcome_detail,
            # label_notes) would corrupt TSV — flatten to spaces.
            if isinstance(v, str):
                v = v.replace("\t", " ").replace("\n", " ")
            vals.append(str(v))
        f.write("\t".join(vals) + "\n")
conn.close()
print(f"  index.csv + index.tsv: {len(rows)} events (newest first)")
PY

ln -snf "${TS}" "${REPO_ROOT}/wake-events/latest"

ssh_remote "
sudo rm -f /tmp/wake-events.fetch.sqlite3
sudo rm -rf /tmp/wake-events-fetch
"

echo "" >&2
echo "Done. ${OUT}/ contains:" >&2
echo "  - $(find "$OUT" -maxdepth 1 -name '*.wav' | wc -l | tr -d ' ') WAVs (one file per captured wake leg; legacy events have fewer legs)" >&2
echo "  - index.csv (spreadsheet) + index.tsv (grep)" >&2
echo "  - wake-events.sqlite3 (full DB snapshot)" >&2
echo "" >&2
echo "Symlink: wake-events/latest -> ${TS}" >&2
echo "" >&2
echo "To label an event after listening:" >&2
echo "  sqlite3 '$OUT/wake-events.sqlite3' \\" >&2
echo "    \"UPDATE wake_events SET label='real_attempt', label_notes='clear hey jarvis' WHERE event_id='...'\"" >&2
echo "" >&2
echo "To sanity-check the corpus integrity (xcorr alignment + DB completeness):" >&2
echo "  bash scripts/audit-wake-events.sh" >&2

if [[ -z "${NO_OPEN:-}" ]] && command -v open >/dev/null 2>&1; then
    open "$OUT" 2>/dev/null && echo "Finder: opened ${OUT}" >&2 || true
fi
