# ADR-0508: The owner's rulings of 2026-12-25

- **Date:** 2026-12-25
- **Status:** Accepted. Supersedes in part:
  [ADR-0185](0185-latency-is-monitored-and-adapted-never-certified.md), its line that
  `/var/lib/jasper/audio-validation/` is the home of the hardware-validation artifacts.

Issues #6673 and #6674 (AUDIOPY-01, CTRL-02, DOCS-03, SOUND-08).

## Context

The [whole-codebase review of 2026-12-25](../audits/2026-12-25-whole-codebase-review.md) left calls
for the owner. On 2026-12-25 the owner said yes to four of them. Three delete something. The stored
choice of each speaker was read first: both store the converter `samplerate_medium` (the lab speaker
live, the household speaker in its saved settings of 2026-09-29).

## Decision

1. **The active lane arms only on the DAC that the layout was saved for.** The shared lane decision
   compares the saved output identity with the attached one. On a mismatch the lane is not armed and
   the reason is `saved_hardware_mismatch`. The remedy is to save the layout again or to connect the
   saved DAC.
2. **The audio-validation ladder is deleted**: `jasper-audio-validate`, `jasper-audio-hw-validate`,
   their package and their doctor row. No gate, page or unit read the result. Proof of chip-AEC is
   `jasper-aec-commission` and its row.
3. **Two laptop scripts are deleted**: `scripts/compare-readings.py` and `scripts/tense-grep.sh`.
   Only their tests called them.
4. **The Medium/Best conversion switch is deleted.** The converter is `samplerate_medium` for each
   source that needs one.

## Consequences

- A speaker keeps the old JSON files of the ladder. Nothing reads them, and no install step deletes
  them.
- The counters that the ladder watched stay in the outputd and fan-in STATUS and in the doctor.
- `samplerate_best` added response only between about 19.8 and 21.3 kHz. A speaker that stored it
  gets `samplerate_medium` at its next deploy.
- A new probe starts again from git history (ADR-0500, ruling 3).
