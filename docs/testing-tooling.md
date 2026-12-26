# Testing and measurement tools

Read this page before you write a test or measurement script. If a tool here
answers a part of your question, extend it. Add a tool only for an audio source,
an audience or a question that no tool here covers. Its row comes and goes in
the same PR.

[.github/CONTRIBUTING.md](../.github/CONTRIBUTING.md) owns the test lanes, the CI
gates and branch protection. [AGENTS.md](../AGENTS.md) owns the defaults for
tests, comments and evidence.

## Quick lookup

| If you want to … | Start with |
|---|---|
| Run the local or merge test lane | `scripts/test-fast`, `scripts/test-merge` |
| Format and lint every Rust crate, also on macOS | [`scripts/check-rust.sh`](../scripts/check-rust.sh) — its header and error texts name what it needs |
| Understand a test timeout, or bound a slow test | The comment above `timeout` in [`pyproject.toml`](../pyproject.toml). To wait on one `asyncio.Event`, use [`tests/_async_wait.py`](../tests/_async_wait.py) |
| Check a browser module against its Python twin | `node scripts/check-*-parity.mjs`; the header of each script names both sides |
| Run a lane from a worktree and be sure it tests that copy | [DEEP-AUDIT-PLAYBOOK.md](DEEP-AUDIT-PLAYBOOK.md) item 4 — pin `PYTHONPATH`; the shared venv points at the main checkout |
| See each step that an install would run | `bash deploy/install.sh --dry-run` |
| Check the live state of a speaker | [Pi-side diagnostics](#pi-side-diagnostics) |
| Test what the assistant does (does it call the right tool) | [Voice-eval](#voice-eval-paid-llm-tests) |
| Count wake-word detections in a recording | [Wake-word scoring](#wake-word-scoring-offline) |
| Get the wake events and clips from a speaker | [`scripts/fetch-wake-events.sh`](../scripts/fetch-wake-events.sh), then [`scripts/audit-wake-events.sh`](../scripts/audit-wake-events.sh); [`scripts/reset-wake-events.sh`](../scripts/reset-wake-events.sh) archives them and starts an empty set. Score lab recordings offline; do not add them to this set |
| Record the chip's processed mic channel | [`scripts/capture-chip-mic.sh`](../scripts/capture-chip-mic.sh) `[seconds] [out.wav]` |
| Make a fixed track of wake phrases (OpenAI speech, paid) | [`scripts/make-wake-test-track.sh`](../scripts/make-wake-test-track.sh) |
| Dump the state of the XVF3800 chip | [`scripts/xvf-interrogate.sh`](../scripts/xvf-interrogate.sh) |
| Read the delay of the USB microphone export | The "USB microphone export" row of `jasper-doctor`. It covers the time from the bridge to the ALSA write, not from the room to the host |
| Replay a crossover field incident in CI | `tests/audio_measurement/test_crossover_v2_incident_replay.py`; [`scripts/derive-crossover-incident-fixture.py`](../scripts/derive-crossover-incident-fixture.py) makes its fixture |
| Find, probe or move the USB turntable | [`jasper/turntable/README.md`](../jasper/turntable/README.md) |
| Run, read, prescribe or apply a tuning round | `jts-tune --help` and the [tuning Skill](../jasper/skills/jts-tuning/SKILL.md) |
| Read a tuning round on a laptop | Copy `/var/lib/jasper/active_speaker/campaigns/<round-id>/` from the speaker |
| Count the tokens that a tuning session reads | [`scripts/tuning-token-count.py`](../scripts/tuning-token-count.py) |
| Predict a woofer pair without a room | [`scripts/cabinet-model/README.md`](../scripts/cabinet-model/README.md) — optional; needs Boundary Lab and a solved case from the CAD repo |

## Pi-side diagnostics

Live Pi state without modifying anything:

| Tool | What it gives you |
|---|---|
| `sudo /opt/jasper/.venv/bin/jasper-doctor --probe` | Codified BRINGUP smoke tests — first command to run when something's broken. Also re-checks output-hardware observed-vs-active state and presence/hashes for staged runtime model files |
| `curl -s http://jts.local/system/diagnostics.json \| jq` | Dashboard doctor snapshot: the last root-fidelity `jasper-doctor --probe --json` result, refreshed in the background so the page never blocks |
| `curl -s http://jts.local:8780/state \| jq` | The control daemon's live view: voice, audio, active source, fan-in, outputd, source selection, supervisors, cues, measurement, debug (ADR-0270). A health fact lives in `/system/diagnostics.json` or a doctor row instead |
| [`scripts/fetch-pi-logs.sh`](../scripts/fetch-pi-logs.sh) | Journals + previous-boot OOM/watchdog/reboot forensics + boot timelines + configs + ALSA state into `./logs/`, redacting env-style secrets before write. Read the `*-latest.*` symlinks and `log-noise-summary-latest.txt` |
| [`scripts/pi-run-diagnostic.sh`](../scripts/pi-run-diagnostic.sh) | Safe lane for ad-hoc Pi-side diagnostics: wraps a command in `systemd-run` with `MemoryHigh`/`MemoryMax`/`MemorySwapMax=0`/`RuntimeMaxSec` and a positive `OOMScoreAdjust`. Laptop-side — it SSHes to `$PI_HOST` |
| [`scripts/tail-pi-logs.sh`](../scripts/tail-pi-logs.sh) | Live tail of all `jasper-*` and renderer units, or of the units you name |
| [`scripts/jasper-trace.sh`](../scripts/jasper-trace.sh) | Live tail of the `jasper-*` units' `event=` lines, wake and turn boundaries and source changes |
| [`scripts/airplay-latency-probe.sh`](../scripts/airplay-latency-probe.sh) | Read-only capture of the AirPlay latency budget + AP2 stream type a real sender negotiates, so you know whether a bonded leader's downstream delay fits. No config change, no restart |
| `ssh pi@jts.local sudo bash jts/scripts/pi-bundle.sh` | One-shot redacted dump of logs, configs and ALSA state as a tarball in `/tmp` on the Pi |

Read-only `jasper-active-speaker` verbs (none of them plays sound):

| Verb | What it gives you |
|---|---|
| `runtime-safe-graph [--write-statefile] [--json]` | Classify the saved topology against the current graph and pick the only legal persisted outputd statefile target. Active/protected topologies with no approved active graph park silent (exit 0); a graph that fails its headroom proof exits 1 |
| `environment-probe [--config <f.yml>] [--json]` | Read ALSA devices and the current/provided config shape, with no playback, reload or mutation. Exits 1 while any blocker stands |
| `baseline-reemit --out <f.yml>` | Preview: write the re-emitted active graph to that file and touch nothing else. **Without `--out` it changes the live graph file, and `--endpoint ring` has no rollback** |

The [sound server](../jasper/web/sound_setup.py) owns the active-speaker web
routes. Follow the [tuning Skill](../jasper/skills/jts-tuning/SKILL.md) for measurement.

## Voice-eval (paid LLM tests)

[`tests/voice_eval/`](../tests/voice_eval/) runs **paid** scenarios against
live voice providers and tools. It checks tool calls and answers through
simulated output. The harness owns its
[evidence limits](../tests/voice_eval/README.md).

Read its run rules and [AGENTS.md](../AGENTS.md)'s paid-tests non-negotiable
**before running anything**. Never wrap `harness.ask()` in a retry loop; never auto-rerun on
flake; state the scenario count, estimated cost and live tool side effects
before each invocation.

## Wake-word scoring (offline)

```sh
PYTHONPATH=. .venv/bin/python scripts/_offline_wake_count.py <wav> \
    --model <model.onnx> [--template <track.wav>] [--json]
```

`_offline_wake_count.py` scores one file with `openwakeword.model.Model` in
1280-sample (80 ms at 16 kHz) frames, as production does. With `--template` it
finds each utterance by cross-correlation and gives its peak score, RMS and
category: `detected`, `near_miss` (0.10 and up), `weak_signal` (0.02 and up) or
`silent_miss`. Without it, it lists the score peaks above 0.05.

- `--threshold` defaults to `JASPER_WAKE_THRESHOLD`, else 0.30, the production
  default. `--model` defaults to the speaker's `jarvis_v2.onnx`.
- It imports `jasper` when it scores, so on a speaker run it under
  `/opt/jasper/.venv/bin/python`.
