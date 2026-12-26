# Testing & measurement tools — index

> **Before writing a new test or measurement script, read this doc.**
> If your question overlaps with what one of these already answers,
> **extend or reuse it** rather than writing a parallel tool.

Test lanes, CI gates and branch protection are owned by
[.github/CONTRIBUTING.md](../.github/CONTRIBUTING.md); the test/comment/evidence defaults are
owned by [AGENTS.md](../AGENTS.md). This file is the tool catalog and does not
restate either.

---

## Quick lookup — by question

| If you want to … | Start with |
|---|---|
| Run the local or merge test lane | [.github/CONTRIBUTING.md](../.github/CONTRIBUTING.md) — `scripts/test-fast`, `scripts/test-merge` |
| Format/type-check/Clippy every Rust crate locally | [Rust formatting and Clippy cross-check](#rust-formatting-and-clippy-cross-check) |
| Understand a pytest-timeout failure, or bound a slow test | [Hang backstop (pytest-timeout)](#hang-backstop-pytest-timeout) |
| Check JS↔Python math parity (PEQ, level trims) | [JS ↔ Python parity checks](#js--python-parity-checks) |
| Run a lane from a worktree and be sure it exercised THAT copy | [DEEP-AUDIT-PLAYBOOK.md](DEEP-AUDIT-PLAYBOOK.md) item 4 — pin `PYTHONPATH` and confirm a known edit is visible; the venv's editable install hardcodes the main checkout's path, so an isolated worktree silently imports the LIVE tree |
| Preview what install.sh would mutate | [Install dry run](#install-dry-run) |
| Check live Pi state (services, config, mic, renderer clock) | [Pi-side diagnostics](#pi-side-diagnostics) |
| Test the assistant's *behavior* (does it call the right tool) | [Voice-eval (paid LLM tests)](#voice-eval-paid-llm-tests) |
| Count wake-word detections on captured audio offline | [Wake-word scoring (offline)](#wake-word-scoring-offline) |
| Pull production wake events + clips off the Pi | [Wake-event telemetry (production)](#wake-event-telemetry-production) |
| Record the chip's processed mic channel | [`scripts/capture-chip-mic.sh`](../scripts/capture-chip-mic.sh) `[seconds] [out.wav]` |
| Generate a fixed audio test track | [Test-track generation](#test-track-generation) |
| Diagnose a bridge / AEC issue forensically | [AEC / bridge forensics](#aec--bridge-forensics) |
| Read the reverse `JTS Mic` emit→ALSA-write latency | [USB microphone export latency](#usb-microphone-export-latency) |
| Hold a field incident still in CI as a committed fixture | [Committed incident replay](#committed-incident-replay) |
| Detect, probe, or move the USB turntable | [USB turntable](#usb-turntable) |
| Pull a crossover-v2 round's evidence off the Pi | [Crossover-v2 round banking](#crossover-v2-round-banking) |
| Run, read, prescribe or apply a speaker-tuning round | [Tuning tools](#tuning-tools) |
| Predict a woofer pair without a room (near-field takes x a Boundary Lab cabinet solve) | [`scripts/cabinet-model/README.md`](../scripts/cabinet-model/README.md) — optional; needs Boundary Lab and a solved case from the CAD repo |

---

## Rust formatting and Clippy cross-check

```sh
scripts/check-rust.sh
```

Local and CI source of truth for Rust formatting and Clippy. Reads the pinned
`RUST_TOOLCHAIN` from `.github/workflows/tests.yml`; checks formatting and runs
Clippy across the workspace with all targets and features, denying warnings.

- Needs `pkg-config`; Linux needs real ALSA headers (`libasound2-dev` /
  `alsa-lib-devel`). On macOS it cross-targets Linux and stubs `alsa.pc` — the
  Linux target is load-bearing, since the `alsa` crate rejects a Darwin target
  before type-checking. The script fails before Cargo with the exact `rustup`
  command when a toolchain, component or cross target is missing.
- It does **not** execute Rust unit tests (those link against ALSA and stay a
  Linux/CI gate), but `--all-targets` does type-check `#[cfg(test)]` modules.

---

## Hang backstop (pytest-timeout)

Every test is bounded at **300 s** (`timeout` / `timeout_method` in
`[tool.pytest.ini_options]`, pinned by
`tests/test_build_and_ci_contracts.py::test_hang_backstop_is_configured_and_uses_the_signal_method`).

- **`timeout_method = "signal"` is load-bearing.** `thread` kills the whole
  pytest process and loses every later result; `signal` fails only the stuck
  test and survives `pytest-xdist`. It cannot interrupt a hang inside a C
  extension or at collection time, so CI's job-level `timeout-minutes` is the
  outer belt.
- **300 s is a hang-breaker, not a timing assertion** (~20x the slowest healthy
  test). Never tighten it to make a slow test fail — assert timing in the test.
- **Overrides:** `@pytest.mark.timeout(N)`; `N = 0` disables.
  `tests/voice_eval/conftest.py` raises the paid suite to `VOICE_EVAL_TIMEOUT_S`
  (900 s).
- For the `await <event>.wait()` shape, `tests/_async_wait.py::wait_signalled()`
  fails in ~10 s and names the producing task's exception.

---

## JS ↔ Python parity checks

Both are shared-fixture contracts between a browser module and its Python
twin. The `js` CI job runs them; run them locally when touching either side.

```sh
node scripts/check-peq-parity.mjs              # eq-math.js vs peq_response_fixture.json
node scripts/check-balance-trim-parity.mjs
```

Python sides: `tests/test_sound_peq_response.py` and
`tests/test_web_rooms_setup.py::test_balance_trim_python_matches_fixture`.

Most files under `tests/js/` run from pytest: a test starts Node on one harness,
or on a glob such as `crossover_*_test.mjs`
(`tests/test_crossover_wizard_js.py`). The `js` CI job runs three more by path.

Those pytest tests skip when `node` is not on `PATH`. No CI job installs Node;
the runner image ships it. If that changes, the tests go **green by skip**.
`scripts/check-js-syntax.sh` checks syntax only.

---

## Install dry run

```sh
bash deploy/install.sh --dry-run          # or JASPER_INSTALL_DRY_RUN=1
```

- `--dry-run` exits before the root check and renders `install.sh`'s
  `INSTALL_STEPS` table for the resolved profile — one `name: phrase` line per
  step the real run would execute, in execution order. It is a planning
  surface; host-specific no-op decisions still live inside each step.

---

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

---

## Voice-eval (paid LLM tests)

[`tests/voice_eval/`](../tests/voice_eval/) runs **paid** scenarios against
live voice providers and tools. It checks tool calls and answers through
simulated output. The harness owns its
[evidence limits](../tests/voice_eval/README.md).

Read its run rules and [AGENTS.md](../AGENTS.md)'s paid-tests non-negotiable
**before running anything**. Never wrap `harness.ask()` in a retry loop; never auto-rerun on
flake; state the scenario count, estimated cost and live tool side effects
before each invocation.

---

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
- Wake shell wrappers resolve their interpreter in one order: an explicit
  `PYTHON` (authoritative, fails visibly if invalid), the invoking checkout's
  `.venv`, the main checkout's `.venv` when invoked from a linked worktree, then
  `python3` — anchored to the wrapper's checkout, never the working directory.

---

## Wake-event telemetry (production)

Production capture is [`jasper/voice/wake_events.py`](../jasper/voice/wake_events.py) —
SQLite at `/var/lib/jasper/wake-events/wake-events.sqlite3` plus per-event WAVs
(4 s pre + 2 s post wake fire, AEC ON and AEC OFF legs).

| Tool | Purpose |
|---|---|
| [`scripts/fetch-wake-events.sh`](../scripts/fetch-wake-events.sh) | Consistent SQLite snapshot + all WAVs to `./wake-events/<UTC-ts>/`, with `index.csv` / `index.tsv` |
| [`scripts/audit-wake-events.sh`](../scripts/audit-wake-events.sh) | WAV integrity + cross-leg parity (xcorr alignment) + DB column populated counts (wraps `scripts/_audit_wake_events.py`) |
| [`scripts/reset-wake-events.sh`](../scripts/reset-wake-events.sh) | Archive the events on the Pi and start an empty collection; it stops `jasper-voice` for a moment |

**Production telemetry only.** Controlled-lab WAVs have a different schema and
different assumptions — score them offline instead of ingesting them here.

---

## Test-track generation

```sh
bash scripts/make-wake-test-track.sh <slug>
```

TTS-based fixed track (N × phrase, fixed gaps) for "the same N utterances every
time". Output lands at `logs/wake-test-track/<slug>/<slug>.wav`. Helper:
[`scripts/_make_wake_test_track.py`](../scripts/_make_wake_test_track.py).

---

## AEC / bridge forensics

| Tool | Purpose |
|---|---|
| [`scripts/xvf-interrogate.sh`](../scripts/xvf-interrogate.sh) | Deep XVF3800 dump — USB descriptors, ALSA card state, all chip params, RMS levels, tagged by chip iSerial |

---

## USB microphone export latency

`jasper-usbmic` measures its own `bridge_emit_to_alsa_write` age continuously and
publishes p50/p95/p99 in `/run/jasper-usbmic/status.json`. `jasper-doctor`'s
"USB microphone export" check reads that live number while a computer is
actively recording from `JTS Mic` and warns above 120 ms; it deliberately does
not judge a frozen idle ring. Nothing is certified
([ADR-0185](adr/0185-latency-is-monitored-and-adapted-never-certified.md)).

```sh
ssh pi@jts.local 'jq "{host_streaming, source_age_ms_p50, source_age_ms_p95, source_age_ms_p99}" /run/jasper-usbmic/status.json'
```

The scope is `bridge_emit_to_alsa_write` — **not** physical mic→host end-to-end
latency. XVF/PortAudio capture time, gadget fill, USB transport and the host
audio stack are separate terms.

---

## Committed incident replay

`tests/test_crossover_v2_incident_replay.py` and the fixtures under
`tests/fixtures/crossover_v2_*incident_*/` hold two field incidents still in CI.
[`scripts/derive-crossover-incident-fixture.py`](../scripts/derive-crossover-incident-fixture.py)
`--check` compares the first with its bank; it needs that bank, so CI cannot run it.

---

## USB turntable

[`jasper/turntable/jts_turntable.py`](../jasper/turntable/jts_turntable.py)
is the manual JTS3 adapter for the reusable `usb_turntable` controller package:
USB detection, identity/firmware probe, read-only offset query, left/right
relative movement, a confirm-gated zero redefinition, home, the vendor stop, and
guarded absolute measurement positions (which always home first).

**Every motion command is bounded to −45…+45° from the acoustic on-axis zero by
one constant with no runtime override.** `position` refuses an out-of-envelope
target outright; `left`/`right` refuse a move whose predicted endpoint would
leave the envelope unless it moves back toward zero. JTS owns the Pi power
preflight, the travel envelope, the measurement-rig guard, the `set-zero`
confirmation gate and a bounded one-retry recovery on the vendored transport's
`ProtocolError`; the upstream package owns discovery, framing and parsing.

Positioning is opt-in: no voice tool, no scheduler, no daemon. The hot-plug stop
in `deploy/lab/turntable/` is installed by hand on the lab Pi only. Read the
adapter's [`README.md`](../jasper/turntable/README.md) before use.

---

## Crossover-v2 round banking

The Pi banks each round itself (`jts-tune wait`, or the web page) under
`/var/lib/jasper/active_speaker/campaigns/<round-id>/`. To read a round on a
laptop, copy that directory.

---

## Tuning tools

Each tuning CLI's `--help` owns its calls, flags and exit codes
([ADR-0204](adr/0204-per-tool-contracts-live-in-the-tool-the-operator-surface-is-tiered.md)).

- `jts-tune plan`, `measure` and `wait` plan, run and trial measurements and
  bank their rounds. See `jts-tune --help`.
- `jts-tune status --rounds` lists rounds, `jts-tune facts` shows one, and
  `jts-tune apply` applies a tune. See `jts-tune --help`.
- `jts-tune view` reads the evidence of a banked round. See
  `jts-tune view --help`.
- `jts-tune schema`, `check` and `save` print what a prescription document
  may write, judge it and bank its tune; `jts-tune status`
  reports where the speaker stands. See `jts-tune --help`.
- `jts-tune measure --mover arm` walks the lab turntable arm.
  [`arm_walk.py`](../jasper/active_speaker/run/arm_walk.py) owns its loop and
  safety checks.

- `scripts/tuning-token-count.py` counts the tokens that a tuning session reads.

The arm walk polls the session, checks power, moves, settles for 30 seconds, and
sends `position-ready`. The run is refused unless the person attests that the
arm's path is clear (`--attest-rig-clear`); a power sign voids it.

---

## Adding and maintaining tools

Default to extending: a flag on an existing tool is cheaper than a new file. Add
a new tool only for an audio source, an output audience or a question that no
tool here covers. Its row here comes and goes in the same PR as the tool.
