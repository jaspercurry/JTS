# JTS whole-codebase cleanup review — 2026-12-08

Frozen observations at `8e7cc62d8` on `main` (same SHA as `origin/main` on the
review date). Nineteen read-only investigators each covered one lane; the
conductor checked the principal claims against the code. One read-only
`stat` was run on a lab speaker to test one claim (C-03). No implementation
change, no GitHub post, no test run and no paid session was made.

The owner's brief: commit to the XVF3800 with chip AEC as the only wake-word
microphone (plus the remote button), challenge the measurement and tuning
side hard, delete and simplify across the tree, and get the repo ready for a
public release.

## Scope and limits

This is a structural review, not a line-by-line comb. Each lane mapped its
area, read the largest and most central files in full, and outlined the rest
by AST and reference search. Rough share of in-scope files read in full:
measurement core 68 of 68; fits 37 of 47; rounds 31 of 57; safety 19 of 47;
tuning surface 39 of about 85; crossover package 29 of about 105; mic and AEC
17 of about 60; voice 6 of about 95; core audio path 11 of 77; hardware and
sources 16 of about 125; control 20 of about 105; web 14 of about 45;
doctor and CLI 10 of about 50; Rust and C 22 of about 57; deploy and CI 16 of
about 90. Tests were measured by script (930 files) and about 25 were read.
Docs were scanned by script; about 330 ADR bodies were not read.

Line estimates come from `wc`, AST spans and reading. None comes from a
trial deletion. "No caller" means no hit in `jasper/`, `rust/`, `deploy/`,
`scripts/`, `.github/`, `pyproject.toml` entry points and `tests/` by the
lane's search; dynamic dispatch was checked where the lane says so.
Runtime behavior, hardware behavior and timing were not established, except
C-03.

Severity words: **Blocker** = fix before the repo is announced or before the
next deploy. **Should-fix** = real debt or a real bug. **Cut** = deletion or
simplification with no loss a user would notice. **Owner** = a product
choice.

## Headline

| Area | Lines now | Finding |
|---|---|---|
| `jasper/` Python | about 305k | about 70k can go with no feature a user would miss; about 95k with the scope cuts in "Owner decisions" |
| `tests/` Python | about 429k | about 54k go with the deleted features; safe cuts reach about -24% |
| `rust/` | about 51k (44% inline tests) | about 4k to 6k of lab and legacy modes |
| `docs/` | about 66k in 487 files | about 44k are lab notes, agent process or archive |
| `scripts/` | about 22k in 80 files | 33 files and 9k lines are wake-training; 18 files are owner lab tools |

The two hard safety rules for sound (hearing limit, driver caps) hold on
every path the safety lane traced, each enforced in one place. The tuning
core is sound in design: one door starts a run, one door applies a tune, and
an LLM writes one tune document that code checks. The weight around that core
is the problem: one sweep passes about 20 layers and 40 checks, one round
leaves about 43 file types, and about 1 line in 6 of the tuning engine does
acoustics.

The repo is **not ready to announce**. Section 1 lists what to fix first.

## 1. Fix first

These are small. They matter because the repo is already visible.

| ID | Kind | What | Evidence |
|---|---|---|---|
| C-01 | Blocker, privacy | A real street address with coordinates, a home-area cluster (neighbourhood, nearby coordinates, local transit), a personal email used as an example account, the measurement mic's real serial, real DAC serials and a LAN address with a speaker name sit in tests, fixtures and three project files. About 60 lines to replace with placeholders. | Locations are withheld from this report on purpose (git history keeps the values after HEAD is fixed). The docs and tests lanes list them; the conductor confirmed the first by shape with the value masked. |
| C-02 | Blocker, security | `POST /assistant/ha/credentials-for-copy` returns the Home Assistant long-lived token. The only guard is the CSRF header, which any LAN client gets with one GET. | `jasper/web/home_assistant_setup.py:1041-1061` |
| C-03 | Blocker, secrets | The private web CA key and the Wi-Fi PSK stash are owned by the voice daemon's user, because that unit owns `StateDirectory=jasper` and a restart re-owns the tree. The CA has no name constraints. Confirmed by `stat` on a lab speaker. | `deploy/systemd/jasper-voice.service:231-243`; `deploy/lib/install/web-services.sh:30-36` |
| C-04 | Blocker, security | `/grouping/set` accepts a request with no token on any speaker that has no household secret, which is every fresh install. `SECURITY.md` says the route is authenticated. | `jasper/control/server.py:629-642`; `jasper/control/_secret_file.py:94-99` |
| C-05 | Blocker, paid tests | A plain `pytest` collects `tests/voice_eval/`. With a provider key in the shell it opens paid sessions. Only `scripts/test-merge` ignores the folder. | `pyproject.toml` `testpaths = ["tests"]`; `tests/voice_eval/conftest.py:73` |
| C-06 | Should-fix, hearing | The commissioning SPL stop is optional by construction in two play paths (monitor `None`). No production caller reaches them today. Make the monitor required. | `jasper/active_speaker/crossover_v2/wired_stimulus.py:129-130`; `program_transaction.py:243-244` |
| C-07 | Should-fix, hearing | The path door admits a graph file it cannot read. Refuse instead. | `jasper/audio_control/camilla.py:847-859` |
| C-08 | Should-fix, security | The control token is written into the served `index.html` (mode 0644) and nginx serves it to any LAN client. `SECURITY.md` already says so; then the token gate protects nothing and can go. | `jasper/web/landing.py:53,119` |
| C-09 | Owner action | Scan git history for the same personal data (deleted `captures/`, handoff docs, experiments). Tools: `gitleaks detect --log-opts=--all`, `trufflehog git file://. --only-verified`, plus a private regex for the address, emails and serials. Then prune about 3.3k merged agent branches and internal tags. | docs lane P2 |

## 2. Bugs

Reliability and behavior. Each is a small fix.

| ID | What | Evidence |
|---|---|---|
| B-01 | After `jasper-mux` restarts alone, a muted USB lane stays muted. The mute lives in fan-in; mux tracks it only in memory and starts with "not muted", so it never sends UNMUTE. USB can win the source gate and play nothing, with no log line. Fix: read the lane's `muted` from the fan-in STATUS that mux already fetches. | `jasper/mux.py:285,612,657,693,737,1508`; `rust/jasper-fanin/src/state.rs:322-331,554` |
| B-02 | A lost measurement run reads "starting" for up to 15 minutes. The client turns "daemon has no capture slot" into `status: starting` for any run id. | `jasper/active_speaker/wizard_client.py:142-147`; `jasper/cli/round.py:42` |
| B-03 | Apply answers "applied" and hides a failed declaration write. | `jasper/web/correction_crossover_v2_apply.py:96-104` |
| B-04 | If the graph restore fails at start, the tuning daemon does not start; pages give 502 and the recover button cannot be reached. The fader restore runs only while the control hold still shows. | `jasper/web/correction_setup.py:715-757` |
| B-05 | The audio-health sampler thread catches six exception types; any other ends it for good. | `jasper/control/audio_health_sampler.py:271-281` |
| B-06 | Six sections of `/system/snapshot` are not fail-soft; one bad read drops the whole dashboard payload. | `jasper/control/handlers/system.py:437-456` |
| B-07 | `jasper-doctor` imports every check module with no guard. One import error removes all 173 rows and the deploy verdict line. The planned AEC deletions will trigger it, so fix this first. | `jasper/cli/doctor/_registry.py:205`; `jasper/cli/doctor/aec.py:54-59` |
| B-08 | A doctor check that outlives its limit keeps its thread; the report then waits up to 300 s. Under `--core` the deploy gate can get no verdict. | `jasper/cli/doctor/_cli.py:282` |
| B-09 | No silent deafness: a chip-AEC bring-up fault parks voice with the mic present and plays no cue. | `jasper/aec/reconcile/runtime.py:297-302,330-335` |
| B-10 | The grouping supervisor re-bonds a follower every 30 s when it does not match, so a follower that left while the leader was offline is pulled back. | `jasper/control/grouping_supervisor.py:203-204,237-270,429-446` |
| B-11 | After "Clear credentials" the voice page still shows the old masked key, because the unit loads wizard env files through `EnvironmentFile=` and a helper falls back to the process env. | `jasper/web/_common.py:143`; `jasper/web/voice_setup.py:451` |
| B-12 | `check_ram` warns forever on the supported 1 GB Pi. | `jasper/cli/doctor/memory.py:108` |
| B-13 | Python crash loops reboot the speaker: `StartLimitAction=reboot` on voice, control and the AEC bridge. CamillaDSP parks instead. | `deploy/systemd/jasper-voice.service`, `jasper-control.service`, `jasper-aec-bridge.service` |
| B-14 | Real-time hygiene: a `Vec` is allocated per period on the playout thread (documented as a trade-off), and fan-in logs synchronously on its real-time thread. | `rust/jasper-outputd/src/chip_ref.rs:86-108`; `rust/jasper-fanin/src/mixer.rs:925,1334,1521` |
| B-15 | A lab udev rule and unit install by default and match any CH340 serial adapter. | deploy lane DC-04 |
| B-16 | One test skips everywhere except the owner's laptop (private corpus), and one required-lane test calls PyPI. | `tests/_flat_lin_corpus.py:42`; `tests/test_constraints_pi_resolvable.py:294` |

## 3. Microphone and voice

**How it is built.** A reconciler picks one of six input profiles and gates
chip AEC on the output DAC. `jasper-aec-init` sets the chip's delay from a
stored constant K. `jasper-aec-bridge` reads the XVF and either runs software
AEC3 or passes the chip beam through; it sends up to 15 UDP legs. The voice
daemon scores up to five wake legs. Thirteen places judge some part of "AEC
armed or healthy". Nothing at runtime measures whether the chip cancels echo.

**The key fact.** Software AEC3 is the automatic fallback today for any box
whose DAC is not on the approved list or has no stored K. Two DAC rows are
approved and one K row is shipped. So "XVF3800 with chip AEC only" needs one
rule change first: arm chip AEC on any 6-channel XVF and disclose an unproven
delay (the project's own "disclose, never park" rule). Then the rest can go.

| ID | Verdict | What | Code / tests |
|---|---|---|---|
| M-01 | Simplify, first | One rule replaces 6 profiles, 20 alias spellings, 5 leg knobs and the DAC gate. | -2,800 / -4,500 |
| M-02 | Cut, after M-01 | WebRTC AEC3 v1 and v2, the `jasper_aec3` C++ build, the enhanced-AEC installer and its 2 units, the AEC3 sweep, the contained-build script, the `libwebrtc` dependency. | -3,400 / -1,400 |
| M-03 | Cut | DTLN and its model download. | part of -2,300 / -800 |
| M-04 | Cut | The bridge becomes a thin carrier (3,552 lines to about 600), or goes away if the USB host-mic export goes. | -2,000 / -2,500 |
| M-05 | Cut | Multi-leg wake fusion: one leg needs no fire lock, no per-leg rings, no shadow VAD, no fusion card. | -1,100 / -1,500 |
| M-06 | Cut | Chip-AEC machinery 3,901 lines to about 1,600: keep the delay math, the profile write with readback, the stored rows, the commissioner and a four-state health record. | about -2,300 |
| M-07 | Cut | Doctor rows for DTLN, enhanced AEC and the AEC3 reference; the audio-validation ladder (a fourth AEC judge with no installed caller). | -4,250 / -2,900 |
| M-08 | Cut | Chip-ref observe mode and `aec_clock.rs` (observe only). | -700 / -300 |
| M-09 | Cut | `jasper-xvf-profile` (no caller); the shell shim's re-parse of the Python decision. | -175 / -210 |
| M-10 | Cut, owner | Wake corpus and wake training: `jasper/wake_corpus`, the corpus web page and its server, four CLIs, `wake_training/`, 33 scripts, the bridge's corpus lanes. None is on a runtime path and no trained model ships. `PLAN.md` still lists a custom wake model as "next". | -18,500 / -12,500 |
| M-11 | Owner | The remote's own Bluetooth mic stack (about 3k code, 5.5k tests). Today a button press opens a turn on the remote's mic, and that is the streambox's only voice input. The daemon can already open a turn on the XVF from the same button. | -3,000 / -5,500 if cut |
| M-12 | Owner | The experimental `openai_live` provider and its `continuous_input` branches. **REVERSED 2026-12-09: the owner keeps Live ("an important feature"); the deletion (#6322) was reverted in #6350. A cleanup of the Live code that keeps the feature is allowed. The owner's main speaker ran on this provider; the audit did not check stored choices on the speakers.** | 0 |
| M-13 | Owner | The USB host-mic export (`jasper-usbmic`, 2 units). It is the reason the bridge must fan out. | -1,750 |

Keep: the closed XVF command allow-list (no `SAVE_CONFIGURATION`), readback
writes, the K queue math, the provider base class, the cue registry, peer
arbitration, and the boot park table. No silent-deaf path was found in the
voice loop itself; B-09 is in the reconciler.

## 4. Measurement and tuning

### 4.1 What is sound

About 5,000 lines of `jasper/audio_measurement/` form a correct REW-like
toolbox: the sweep, alignment, frame fit, distortion, excess phase, decay and
analysis modules. All 68 files of that package were read. The exponential
sweep on one clock, gated speaker takes and ungated seat takes, the
gate-length floor, cut-preferred fits, room EQ kept low in frequency, the
Linkwitz transform with a high-pass and a limiter, the superposition preview
and the 85 dB stop all match established practice. The sweep count was
already cut in October from about 160 to about 30 per full run.

### 4.2 Acoustic errors and doubts

| ID | What | Evidence | Status |
|---|---|---|---|
| A-01 | The cardioid seed is not a gradient pair. Band filters sit on the rear branch only; the front chain is empty. The project's own ADR-0425 records the back as 4 to 14 dB louder than the front at 160 to 230 Hz. The seed ships unmuted. | `jasper/active_speaker/rear_seed.py:69-99` | Confirmed in code; model numbers are free-field estimates |
| A-02 | The rear null is judged 0.1 m behind the back panel. An ideal cardioid reads about +10 dB there, not a null, and the rear score rewards a quiet rear. | `jasper/active_speaker/measurement_plans.json:121-124`; `crossover_v2/rear_views.py:238-285` | Confirmed in code |
| A-03 | Room boosts are admitted on three seats 0.3 m apart. Below about 150 Hz that is nearly one point; the rule has no spacing term. | `jasper/audio_measurement/room_limits.py:88-95,258-322` | Confirmed in code |
| A-04 | The band from about 400 Hz to the gate floor (about 860 Hz near a wall) has no owner: the room layer stops below it and the speaker fit starts above it. The baffle step sits there. | `jasper/audio_measurement/room_boundary.py:7-9`; `linearization_envelope.py:339-346` | Confirmed in code |
| A-05 | The filter Q estimate uses the -3 dB width. The correct width is at half gain. A true Q of 2 reads 1.13 on a 4 dB peak and 3.57 on a 12 dB peak. | `jasper/audio_measurement/peq.py:74-105` | Confirmed in code |
| A-06 | The deconvolution floor (1e-3 of peak sweep power) tilts sweeps that start near 20 Hz: about -1.4 dB at 20.7 kHz. The summed and branch-probe sweeps are exposed. A floor of 1e-4 reads 0.0 dB. | `jasper/audio_measurement/deconv.py:29,110-111` | Confirmed in code; figures from the lane's numeric check |
| A-07 | The SNR verdict uses the raw sweep level and ignores the 24 to 27 dB that gating adds. Result: false "retake louder" refusals and louder takes than needed. | `jasper/audio_measurement/program_analysis/response.py:267-274`; `check.py:621-629` | Lane's numeric check |
| A-08 | The timing fit band is fixed at 1.2 to 5 kHz and is not built from the crossover corner. It works for the shipped corners by luck. | `jasper/active_speaker/crossover_v2/summed_alignment.py:133` | Not checked by the conductor |
| A-09 | The rear score uses a 10 ms window on 160 to 250 Hz bands, below the gate's trusted floor, and anchors each take at its own peak. | `crossover_v2/rear_views.py:112-114,232` | Not checked by the conductor |
| A-10 | Bass assumes a sealed box and nothing declares it; the compressor threshold is not tied to a driver cap. An in-room take can still source the Linkwitz alignment and it scatters. | `jasper/active_speaker/bass_fit.py:37-51`; `jasper/cli/round_views/bass_alignment.py:69-78` | Not checked by the conductor |
| A-11 | The mic calibration parser defaults to the wrong sign convention; every caller overrides it today. The UMIK-1 level formula may be 20 dB off (latent; no UMIK-1 ids are registered). | `jasper/audio_measurement/calibration.py:168,211,304-329` | Not checked by the conductor |

### 4.3 Where the lines are

| ID | Verdict | What | Code / tests |
|---|---|---|---|
| S-01 | Cut | The old by-ear commissioning ramp chain. Only CLI verbs start it; no runbook names it; the SPL stop is not in it. Not a clean cut: `calibration_level` has 10 importers and three `path_safety` helpers stay. Tests that touch the SPL stop move, they do not go. | -5,900 / -4,200 |
| S-02 | Cut | Emit bench (`bench/loop`, `bench/compare`, `delta_probe`, its CLI). Keep the replay modules. | -2,540 / -3,070 |
| S-03 | Cut | Verified-playback fortress (memfd copy, re-hash, one caller) and the typed fingerprint ledger. Check the bytes once and play the same bytes. Needs the strict review tier. | -950 / -800 |
| S-04 | Cut | Per-take re-proofs: the graph is proved 4 times, the fader 6, "SPL stop present" 4. Keep the fader latch. | -450 / -600 |
| S-05 | Cut | One take is written in about ten places; only one holds data. Unread sidecars, manifest fields and a second "bank" script. | -1,300 / -1,100 |
| S-06 | Cut | Reflection detector in the gate (71% detection and 27% false alarms by its own header; it never fires on JTS rigs). Use the declared geometry. Delete the gate sentence that nothing reads. | -630 / -1,050 |
| S-07 | Cut | `linearization_fit.py` is 1,948 lines; the core fit is 450 to 500. The rest repeats later doors. | -1,300 / -2,000 |
| S-08 | Cut | Eight receipt fields no code reads; the same PEQ-list parser three times, re-validated up to five times; 334 lines that copy strings nothing acts on. | -950 / -1,750 |
| S-09 | Merge | Six delay and polarity producers. The automatic path does not use the one a comment names "method of record". | -500 / -450 |
| S-10 | Cut | Nine data shapes between a fit and the YAML CamillaDSP loads; six text emitters. Build one dict and dump once. Strict review tier. | -600 / -450 |
| S-11 | Cut | Dead and test-only code across the fits, profile and views; legacy shapes and migrations; four POST routes with no caller and the DAC re-pin feature behind them; a read-only bass page. | -2,300 / -1,900 |
| S-12 | Cut | Hold protocol: delete rolling-deploy compatibility and the second "permissive" mode. Keep the three leases. | -250 / -800 |
| S-13 | Cut | Comment and docstring history in the tuning engine (22% of the package; the project rule bans it). | -2,500 prose |
| S-14 | Move | `crossover_v2` is misnamed: it is the whole tuning engine and no v1 exists. About 2,260 lines of session engine live in `jasper/web/`. Rename and split by cluster together with the cuts, never alone (166 test files import it). | 0 net |
| S-15 | Owner | Pair-sync page. It is the only browser-mic user, so it is the only reason for the private CA, the server certificate and the `:443` server (and for C-03). | -1,750 / -1,300 |
| S-16 | Owner | USB route-latency harness and the fan-in impulse tap. ADR-0185 says nothing reads it. | -2,990 Python, -1,330 Rust / -2,700 |
| S-17 | Owner | The motorized turntable rig and `arm_walk.py` move to a lab folder and leave the default install. | move |

### 4.4 The smallest method that gets most of the result

From outside sources (Farina 2007, Toole 2015, the REW help pages, Audio
Precision, Keele 1974, Linkwitz, Olive 2009, EAW and others; URLs are in the
research lane's report on the tracking issue).

- **Technique.** One long sweep per take. Repeats buy noise averaging only.
  Gate from the declared geometry. Keep the 85 dB stop.
- **Drivers and crossover.** Each driver once at 1 m, away from walls when the
  speaker can move. Acoustic LR4 targets, 3 to 5 cuts per driver, level match,
  delay from the arrival difference, checked on one summed sweep.
- **Room.** 20 to about 300 Hz only. Cut peaks in a real spatial average (4 to
  6 spots over half a metre, or one moving-mic pass). One shelf. One
  confirmation sweep, no A/B trial for a linear filter.
- **Bass.** Box corner and Q once, from driver data or one near-field sweep.
  Linkwitz transform, high-pass, limiter. No in-room take for the boost.
- **Cardioid.** Rear equals the front signal, inverted, delayed by 0.6 to 1.0
  times spacing over the speed of sound, level-matched, with the same filters
  on both. Prove the pattern once away from walls with two sweeps at equal
  distance front and back. At the wall: front alone and rear alone at the
  seat, compute offline, one confirmation sweep.

A cleanup must not keep: the 0.1 m pose as null proof; the Linkwitz source
from a seat take; rear-only filters called a cardioid; boosts on three
near-identical seats; a silent fallback to a fixed gate when geometry is
missing. It must not delete the near-field path before something owns the
400 to 900 Hz band.

## 5. Platform

**Structure.** Six packages with near-same names (`audio_control`,
`audio_routes`, `audio_resources`, `playback_state`, `runtime`,
`runtime_config`) are import-linter layer buckets from a mechanical move in
late September. They are not domains: `runtime/` holds a transit client and
conversation history; `playback_state/` holds wake modules; volume code is
spread over three of them and audio validation over four.

| ID | Verdict | What | Code / tests |
|---|---|---|---|
| P-01 | Move | Re-cut the six buckets into domain packages (`volume`, `sources`, `audio_validation`) as move-only PRs. | 0 net, -4 concepts |
| P-02 | Should-fix | Music-volume convergence runs in the voice daemon, which does not run on a box with no mic or no provider. Slider changes from Spotify and Bluetooth are then lost. Move the observer into mux. | -200 / -150 |
| P-03 | Should-fix | An unregistered DAC parks the speaker. Add one generic stereo row so a stranger's DAC plays. | small add |
| P-04 | Cut | Overlapping watchers: three pins of the Apple dongle mixer, three replug recoveries, three grouping kicks. Delete `jasper-headphone-monitor`, `jasper-dongle-recover`, the UAC2 name patch, the gadget forensics sampler. | -1,775 / -1,050 |
| P-05 | Cut | `camilla_rate_storm.py` (one past issue, nothing reads it, writes CSVs to the SD card); small dead knobs and wrappers in control. | -600 / -300 |
| P-06 | Merge | Five volume-coordinator assembly sites; three Spotify router builders; two STATUS socket readers; three systemctl paths; three env-file readers; fifteen `log_message` copies and eight `_read_json` copies in web handlers. | -900 |
| P-07 | Merge | Fold the system, chat and Bluetooth web servers into `jasper-web`; merge the root-run streambox web unit into the main one. | -410, saves RAM |
| P-08 | Cut | CamillaGUI: a downloaded third-party binary that runs as root and can apply a config with a positive volume limit. | -250 |
| P-09 | Cut | Doctor: about 15 unit up/down rows become one table row; fold install-landed rows into the drift table; delete `system_soak`, two auth CLIs with no caller, the weekly journal-review timer (it re-logs raw lines without redaction). | -1,700 |
| P-10 | Cut | Rust: about 12 dead or single-valued env knobs; the ignored `GAIN` wire command (Python still sends it); loopback-era comments and defaults in the C plugin. | -600 |
| P-11 | Cut | Install: 14 old-install migration blocks; advisory extras in the deploy script that tie to no hard rule; a comments-only sweep of `deploy/` (36% of the install libs and 53% of unit files are comments). | -3,150 |
| P-12 | Merge | One Python pin system. `constraints-pi.pins` is stale and unhashed and is why most recent dependency PRs are red. One hash source for downloads instead of two kept in sync by an 831-line checker. | -1,350 |
| P-13 | Should-fix | User `pi` is hard-coded in the installer and three units. | small |
| P-14 | Move | Web handlers own domain logic: rooms bond (about 1,200 lines), the Bluetooth dispatcher (about 650), Spotify scraping. Weather and transit each store a home location and write each other's file. | move, -190 |
| P-15 | Owner | Multiroom: about 13k code and 18k test lines, refactor-only commits since September. | up to -13k / -18k |
| P-16 | Owner | The dual-Apple composite DAC (already parks): about 1,100 Rust lines, 150 Python references, 56 test files. | -1,500 / large |
| P-17 | Owner | The second TTS engine in outputd (2k to 2.5k lines) serves only bonded passive members, and it plays after CamillaDSP, so it skips the main volume; its bound is a peak cap. | -2,250 |
| P-18 | Owner | Transit is a New York only tool pack with a single-city "city pack" layer. | keep as opt-in; -layer |

Keep: the single CamillaDSP client with its bounded transport, the ranked
volume claims, the mux reconcile loop, the DAC registry shape, the restart
broker, bounded control workers, the ring core and its attach validation, the
single layout generator with C static asserts, the install step table with
its exit trap, pinned and hashed fetches, the secrets compartments, the CSRF
and Host/Origin guard, socket activation, and the single redaction point in
doctor.

## 6. Tests

930 Python files, about 429k lines, 14,606 test functions, 19% parametrized.
The typical test is small (median 15 lines). Mock-only tests and copy-paste
clusters are rare: the bulk is real behavior tests, so half the size is not
reachable by safe cuts alone.

| ID | What | Lines |
|---|---|---|
| T-01 | Tests of the features in sections 3 to 5 go in the same PR as the feature: about 98 files. | -53,800 |
| T-02 | One-file source-text pins that ADR-0351 already ordered deleted are still in the tree (about 330 to 450 tests). Keep the 20 locked tests and the tree lints. | -7,000 to -9,000 |
| T-03 | Narrative docstrings: 15k lines beyond a three-line summary, 11k of them history. | -12,000 to -18,000 |
| T-04 | 136 files hold three tests or fewer; 88 test modules are imported by other tests as fixture libraries. Fold and move helpers out. | -2,000 to -3,000 |
| T-05 | About 1,400 assertions on prose (`match=`, `str(exc)`, long literals). Assert the type or code. | rewrite |
| T-06 | For a deeper cut: one CI run with per-test coverage contexts, then delete files whose coverage is a subset of another's, starting with the 63 tuning-engine test files (175k test lines against 100k source). | owner |

### Measured by script

A separate lane measured the tree with AST and reference scripts. Each
figure is "no reference found by that method", not a verdict.

- **Dead-by-name code is tiny.** Of 7,601 top-level definitions, 2 have no
  reference and 9 (186 lines) are referenced only by tests. Function-level
  duplication is also small: one identical pair and three near-duplicate
  groups. Earlier audits already removed this layer. The weight left is
  structural, which is what sections 3 to 5 size.
- **Shape.** 99 modules are over 800 lines and 170 functions are over 120
  lines (largest: an 828-line `main` in `jasper/multiroom/reconcile.py`).
  Three classes have more than 50 methods (`Mux`, `WakeLoop`,
  `VolumeCoordinator`). Of 32 Protocol classes, 9 have exactly one
  implementation and 2 have none.
- **Settings.** 804 distinct `JASPER_*` and `JTS_*` names appear in the tree.
  374 are read by code and set by no installed file; 86 of those appear in no
  test and no doc. 63 are set or documented and never read. 512 defaulted
  parameters are passed only by tests.
- **Dependencies.** `websocket` is imported and not declared.
  `onnxruntime` has one importer (DTLN), though the wake engine also needs
  it. `matplotlib` sits in the main extra for one plotting module.
- **Words.** `fallback` 740, `legacy` 252, `v1` 129, `migrat` 121, `compat`
  94 across code and comments. No `TODO`, `FIXME` or `HACK`.

## 7. Docs and release readiness

The licence base is clean: Apache-2.0 everywhere, 2,130 consistent SPDX
headers, no real key at HEAD, no audio or model file ever committed.

| ID | What |
|---|---|
| D-01 | The default wake model and three others are openWakeWord pre-trained models. Their licence is believed to be non-commercial and is not disclosed; `LICENSE-third-party.md` says "needs verification" on about 10 rows. One model name is another company's trademark. Verify, and switch the default if needed. |
| D-02 | `SECURITY.md` does not match the code for C-02 and C-04. `docs/privacy.md` leaves out about eight outbound services (geocoding, weather with coordinates, routes, transit, Spotify, a calibration fetch that sends the mic serial, install downloads) and the OAuth bounce pages, which sit in the owner's personal GitHub Pages and which every user's OAuth code would pass through. |
| D-03 | The README states no login, HTTP only, kept wake audio and cloud voice nowhere a stranger will see them. Its hardware text is wrong: only one XVF3800 variant with 6-channel firmware has a chip-AEC plan, and the DAC list is in code, not in the doc it points to. |
| D-04 | The quickstart never flashes the mic firmware or commissions AEC. The install flow is told three times. No uninstall path exists. |
| D-05 | `docs/historical/` (19k lines) and `docs/research/` (11.5k lines) describe themselves as not current. Archive under one tag and repoint 18 code pointers. |
| D-06 | The ADR corpus: 364 records, 22k lines, written in six weeks; 208 cited from code, 63 cited by nothing, 53% about tuning. In a sample of 25, about 28% record an architectural decision. Archive the 81 unreferenced or superseded ones; delete a feature's ADRs with the feature; add one short `docs/architecture.md`. |
| D-07 | Seven tuning docs (1,928 lines) restate each other; the playbook is a lab notebook for one cabinet that no longer exists. Keep the runbook and one playbook. |
| D-08 | `PLAN.md` contradicts the 12-08 direction. `doc-map.toml` cites an AGENTS.md section that is gone. |
| D-09 | Builds take about two hours on the device. Prebuilt arm64 artifacts would remove about 600 lines of build machinery. |

## 8. Owner decisions

Each row has the conductor's pick. "Cut" rows are sized in the tables above.

| # | Decision | Pick |
|---|---|---|
| 1 | Chip AEC arms on any 6-channel XVF, with an unproven delay disclosed, and software AEC goes (M-01, M-02). | Yes. It is the 12-08 direction; it needs one hardware proof on a DAC without a stored K. |
| 2 | The remote button: its own Bluetooth mic, or a turn on the XVF (M-11). | Keep the remote's mic for now. It is the streambox's only voice input. Two lanes split on this. |
| 3 | Wake corpus and training (M-10). | Delete. Re-create from history if a custom wake model becomes real work. |
| 4 | USB host-mic export (M-13) and the experimental live provider (M-12). | Delete both. **Owner, 2026-12-09: keep the live provider (M-12 reversed).** |
| 5 | Measurement method: adopt 4.4, fix A-01 to A-07 before the new cabinet's first session, mute the cardioid seed until it is a true gradient pair. | Yes. |
| 6 | The old by-ear ramp, the emit bench, the playback fortress (S-01 to S-03). | Delete. |
| 7 | Pair-sync page with the HTTPS and CA stack (S-15). | Delete. It also closes C-03. |
| 8 | Route-latency harness and impulse tap (S-16); turntable rig out of the default install (S-17). | Delete the first; move the second. |
| 9 | Multiroom (P-15) with the passive-member TTS engine (P-17). | Park for the first public release, or cut to passive members. Needs the owner's use. |
| 10 | Dual-Apple composite DAC (P-16), CamillaGUI (P-08). | Delete both. |
| 11 | Auth posture: trusted LAN, stated plainly, with C-02, C-04 and C-08 fixed. | Yes now; an optional password later. |
| 12 | Git history: rewrite, or scan and accept (C-09). | Scan first; accept if nothing new turns up. |
| 13 | Docs: archive tag for historical, research and unreferenced ADRs (D-05, D-06). | Yes. |

### Owner rulings (2026-12-08, after reading this report)

The owner asked for the plan to be executed and gave these rulings. Rows the
owner did not name follow the conductor's pick above.

| Topic | Ruling |
|---|---|
| Wake microphone | The Seeed XVF3800 is the one microphone the product is built around. |
| Echo cancel | Chip AEC only. AEC3, DTLN and the C++ build go (M-02, M-03). A microphone that is not the XVF runs with no echo cancel. |
| AEC health | One place answers "is AEC healthy" (replaces the thirteen judges; M-06, M-07). |
| Chip delay | The delay for a DAC that is not the chip's own was solved once and worked. Whether it holds over a long time is not known. It joins "What only hardware can prove". |
| Remote button | Keeps its own Bluetooth microphone (M-11 stays). |
| Wake corpus and training | Delete (M-10). |
| Multiroom | Parked for the first public release (P-15, P-17). The code stays and gets no work. |
| Pair-sync and the CA stack | Delete (S-15). |
| Cardioid | Out of scope. No cardioid file changes in this campaign. The findings stay open; see the next section. |
| Scope | "This is really about deleting cruft." Changes to the acoustic method that are not deletions or bug fixes wait for a later program. |
| Dual-Apple composite DAC | Keep it; remove the cruft around it (P-16 changes from "delete" to "trim"). Ruling given during the campaign, after the planner found the row's premise wrong: only the passive composite parks; the roleful 4-channel composite is live. |
| Web servers | Fold the system, chat and Bluetooth web servers into the main one (P-07). Ruling given during the campaign. |

### Cardioid: deferred, kept open for a later program

The owner's direction for that program: make the method scientific. The
pattern is driven by one known quantity, the time difference between the
front and the rear woofer. Start from that number and derive the rest.

**Frozen set for this campaign.** No deletion, rename or behavior change in:
`jasper/active_speaker/rear_seed.py`, `rear_fit.py`, `rear_calibration.py`,
`rear_compare.py`, `camilla_yaml/decorate_rear.py`,
`crossover_v2/rear_pair_round.py`, `rear_preview.py`, `rear_views.py`,
`jasper/audio_measurement/rear_evidence.py`,
`jasper/cli/round_views/rear_fit.py`,
`deploy/assets/sound-profile/js/cardioid-compare.js`,
`scripts/cabinet-model/rear-design.py`, the rear layouts in
`measurement_plans.json`, and their tests. A cut elsewhere that these files
import keeps what they need.

**Open findings that wait.** A-01 (the seed is not a gradient pair and ships
unmuted), A-02 (the null is judged 0.1 m behind the panel), A-09 (the rear
score reads below the gate's trusted floor). ADR-0425 itself records the back
as 4 to 14 dB louder than the front at 160 to 230 Hz with the geometry seed.
The measurement-fits lane's option to delete `rear_fit.py` also waits.

**What is already sound and should be kept.** Two jobs for the rear woofer
(a gradient in one band, in-phase bass below it); band edges from the spacing
and the wall distance; the pair take on one clock (front alone, rear alone,
both); the no-sound preview by superposition, which the project measured to
0.4 to 0.8 dB; judging the result at the seat.

**Notes for the scientific method.**

1. *Measure the time difference; do not take it from a ruler.* Play the front
   woofer alone and the rear woofer alone, on one clock, into one microphone
   on the front axis at 1 m or more. The arrival difference is the acoustic
   path time T (spacing d over the speed of sound, around the cabinet, with
   both drivers' own delays included). Repeat once behind the cabinet at the
   same distance as a check: the sign flips and the size should match.
2. *The pair.* Rear signal = front signal, polarity inverted, delayed by r·T,
   level-matched at the rear position. r = 1 gives a cardioid (one null
   straight behind); r near 0.6 gives a supercardioid (nulls to the rear
   sides, a small lobe straight behind). The on-axis sum is
   2·sin(π·f·(1+r)·T).
3. *The same filters on both drivers.* A band filter on the rear branch alone
   breaks the invert-and-delay phase (the present seed's high-pass leads by
   about 118 degrees at band centre). Either both branches carry the same
   filters, or the front carries a matching all-pass.
4. *The band follows from T.* The pair peaks at 1 / (2(1+r)T) and equals one
   woofer alone at 1 / (6(1+r)T). Below that point the pair is quieter than
   one woofer, so the rear goes in phase there. For d = 0.33 m this is about
   87 to 260 Hz at r = 1. Forward output falls 6 dB per octave below the
   peak; a boost can pay it back and costs excursion, so the driver caps set
   the lower edge.
5. *Prove the pattern once, away from walls.* Two sweeps at equal distance in
   front of and behind the cabinet, as far as the space allows. The figure is
   front level minus back level per third octave. Published outdoor tests of
   a cardioid pair read 12 to 16 dB. A microphone 0.1 m behind the rear cone
   cannot show a null: the rear cone is at least 12 dB louder there by
   distance alone.
6. *At the wall.* Keep the pattern fixed. Measure front alone and rear alone
   at the seat, compute the sum offline, and confirm with one sweep. Commercial
   active cardioids (Kii Three, Dutch & Dutch 8c, Genelec W371A) fix the
   pattern in free field and change only modes and EQ in the room.
7. *Long-run check.* The time difference is a property of the cabinet and the
   DAC channels. It should not move. Re-measure it after any DAC, firmware or
   output-path change, and record the number with the tune.

**State of the hardware.** The lab cabinet was destroyed on 2026-10-05. A new
cabinet and a new tweeter are coming, and a rear-woofer hardware fault was
recorded on 2026-10-02. The first cardioid session waits on the new build.

Sources for these notes are in the research lane's report (EAW, ProSoundWeb,
Sound On Sound, Stereophile, Genelec).

## 9. Order of work

1. **Fix first** (section 1), then B-07 (doctor import guard), because later
   deletions trip it.
2. **Bugs** (section 2 and A-05, A-06, A-11): one small PR each, one behavior
   pin each.
3. **Deletions with no dependency**: emit bench, dead routes and symbols,
   legacy shapes and migrations, overlapping watcher scripts, dead knobs,
   source-text pins, the docs archive.
4. **XVF-only mic**, in this order: M-01 with its hardware proof, M-02, M-03,
   M-07, M-05, M-04, M-06, M-08.
5. **Measurement**: S-01 first (move the SPL-stop tests), then A-01 to A-04
   and A-07 to A-10 as designed changes, then S-03 to S-13, then the rename
   and split S-14.
6. **Platform structure**: P-01, P-02, P-06, P-07, P-09 to P-14.
7. **Release**: D-01 to D-09, P-03, P-13.

Steps 4 and 5 touch the strict review tier (output-path DSP, clamps, the
installer). Deletions that preserve behavior are small changes by the
project's own rule, but they still land as single-concern PRs.

## Conductor verification

Checked by reading the cited code: C-02, C-04, C-08, B-01 (mechanism), B-02,
A-01, A-02, A-05, A-06 (and by spectrum reasoning: an exponential sweep's
power falls as 1/f, so a 20 Hz to 23 kHz span exceeds the 1e-3 floor), the
software-AEC fallback behind M-01, the per-period allocation in B-14 (real,
and documented in the code as a trade-off). Checked by import graph: M-10,
S-02, S-16 are isolated as claimed; S-01 is not a clean cut. Checked on
hardware: C-03. Checked by shape with values masked: C-01. Checked in
config: C-05. Two lanes disagreed on S-15; a reference search settled it
(one page imports the browser-mic module).

Everything else stands on its lane's evidence alone.

## What no one opened

Bodies not read by any lane: most of `jasper/tools/`, the voice prompt and
conversation modules, the Bluetooth engine, peering transport, multiroom arm
bodies, the gadget compose scripts, `host_clock.rs`, the body of
`jts_ring_shm.c`, most Rust test modules, most `deploy/bin` bodies, most
JavaScript, 53 files of the tuning engine (outlined only), and about 330 ADR
bodies. The Rust and deploy lanes were the thinnest against their risk; a
second pass on the real-time code is worth its cost before a release.

## What only hardware can prove

Whether chip AEC cancels on a DAC with no stored K (decision 1). The cardioid
figures in A-01 and A-02 (free-field model, and every stored number describes
a cabinet that no longer exists). The audible size of A-06 and A-07 on real
captures. B-01 and B-10 as live failures. C-03 on boxes other than the one
checked.

## What is strong

The hearing clamp and the graph doors live in one file and nothing else
writes to CamillaDSP. The measurement toolbox is correct and well bounded.
The tune path (document, judge, compose, fingerprint, apply) is one path.
The installer survives a failure half-way. The web layer's CSRF and origin
guard is solid. Secrets do not reach logs, `/state` or doctor output. The
test suite is mostly real behavior tests.

## Corrections found during the work

The work that followed this report proved some rows wrong. The rows above are
left as written. This list is the record.

| Row | What the report said | What was true |
|---|---|---|
| M-12 | Delete the OpenAI Live provider. | Reversed. The owner's speaker had Live as its stored choice, and the owner ruled that Live stays. The provider was restored. Lesson: read each speaker's stored choice before a selectable option is deleted. |
| M-08 (and the Rust and doctor notes behind it) | The clock-drift estimator only observes, and exists only with software AEC. | It runs on the owner's speaker with chip AEC and reports a locked estimate. Kept, with its doctor row. |
| S-06 | The reflection detector changes no reading, so one fixed gate can replace it. | It set the gate floor on 36 of 738 banked gate records. A measurement review then found that none of the 36 was a real room reflection (18 on overrun takes, 12 woofer arrivals before any room path, 6 unexplained). The detector was deleted (ADR-0454). |
| S-08 | The operator's build notes and some receipt fields have no reader. | The tuning AI reads them. A field is unread only if no code reads it and the AI is not shown it. |
| S-13 | About 2,500 lines of narration in the tuning engine. | 754 lines went; the rest were constraints or pointers. |
| T-02 | 330 to 450 one-file source-text tests to delete. | 31 were deleted. Most of the others pin a declarative file (a unit, a config) or guard a non-negotiable. 43 wait in files that other work owned. |
| D-01 | The default wake model is an openWakeWord stock model. | The default is `jarvis_v2` (MIT). The stock `hey_jarvis` (non-commercial licence) is the compiled-in fallback and is staged on each install. |
| D-05 | 18 code pointers into the old docs folders. | 12 code path cites, 6 live-doc links and 12 ADR links. |
| D-08 | `PLAN.md` promises corpus work and a custom wake model. | That text was already gone. |
| P-16 | The dual Apple DAC composite already parks. | Only the passive composite parks. The owner ruled: keep it, remove the cruft. |
| MIC-4 plan | 6 profile ids, 20 aliases. | 4 profile ids, 16 aliases. |
| TTS gain command (Rust note) | Deleting the dead `GAIN` wire command changes nothing audible. | Its write also found a restarted audio daemon before any audio went out. The delete kept that check in a different form. |
| P-09 | One table for the doctor's unit rows removes about 900 lines. | The table replaced three hand-kept lists, and the code came out the same size (+278 / −278). Kept as a consolidation, not as a deletion. |
| M-13 (plan step MIC-7) | Delete the USB microphone export; nobody uses it. | The owner's speaker has it switched on and running. The delete is on hold; the default is to keep it. |
| M-12b part 2 | The `openai_live_api_key` alias and the catalog's continuous-input pin are dead. | The doctor reads the alias by name, and the catalog pin is the only one. Both stay. |
| M-07 | The audio-validation ladder has no installed caller. | It has two console scripts, `jasper-audio-validate` and `jasper-audio-hw-validate`. Both were already in `pyproject.toml` at the report's commit. |
| M-09 | The shell shim re-parses the Python decision. | The lines after the Python call run only when the Python import fails. They are the fallback, not a copy. |
| S-04 | Per-take re-proofs can be cut. | The planner found the work already done. |
| S-10 | One dict and one dump replace nine shapes. | The duplication sits in frozen cardioid code and in the ADR-0385 double emit. Dropped. |
| T-03 | The scripted test cut removes 12,000 to 18,000 lines. | It removed 21,498 net lines. The AST and the collected test ids did not change. |
| T-04 | Folding small test files removes 2,000 to 3,000 lines. | The honest fold was 13 files and about 124 lines. 98 of the 138 small files have no single home file to fold into. |
