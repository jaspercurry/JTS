# JTS architecture review and cleanup plan — 2026-12-14

Frozen observations at `a315eac91` on `main` (same SHA as `origin/main` on the
review date). Eleven read-only lanes each covered one area. Two checkers then
tried to refute 55 of the main claims against the code. A reviewer then
attacked the first draft of this plan against about 30 decision records; ten
corrections were applied (see "Checked, and corrections"). The conductor
traced one claim by hand and read the systemd version and the watchdog state
from a lab speaker with read-only commands. No implementation change, no
GitHub post, no test run, no deploy, no sound and no paid session was made.

The owner's brief: make the codebase look like one senior staff engineer
built it. Modular, DRY, separated concerns, one source of truth, a hierarchy
that matches the domains, current types and docs, less text. Look hardest at
the audio pipelines, at the doctor as the tool that shows an LLM or the owner
every subsystem, and at a resiliency protocol that always tries to bring the
speaker back.

## How this differs from the 12-08 review

The [12-08 review](2026-12-08-cleanup-review.md) was a deletion campaign. It
is closed (ADR-0453, tracker #6391). Since its commit, 849 commits removed
about 194k lines. It ordered the structure work last (rows P-01 and S-14) and
that work did not start.

Every audit since September found the same classes of finding again: second
copies of a fact, bucket packages, overlapping watchers, domain logic in web
handlers. A finding that returns has a structural cause. This review is about
those causes. It is a design review, not a line-by-line comb; "Not opened"
lists what no lane read.

Line figures are lane estimates from `wc`, AST spans and reading. None comes
from a trial deletion.

## Headline

| Area | Today | Finding |
|---|---|---|
| Resiliency | 41 recovery mechanisms in four forms (units, shell, Python, Rust); 6 restart shapes copied by hand | There is no single protocol. A crash loop in voice, control or the AEC bridge reboots the music box. CamillaDSP has no automatic way back from its park. mux and the renderers stay `failed` until a human acts. One boot job is the only writer of the markers that let mux and every renderer start. |
| Doctor | 167 rows, 18.8k lines, about 20k test lines, 684 reason constants | A row is prose. It has no evidence fields, no module and no remedy. A symptom row and its cause look the same. The doctor judges again what other code already judged: one "stale" verdict has 7 code sites and 3 thresholds. |
| Audio, Rust and C | 49k lines (44% inline tests), 10 crates, 1 C plugin | The design is sound. The edges are not: the ring protocol is written twice (C and Rust); outputd's default period is one no box can use; every helper thread runs at real-time priority; STATUS JSON is built by hand in 237 calls and Python tests parse Rust source to check it. |
| Audio, Python | about 35k lines in 12 packages | The hearing clamp holds: one CamillaDSP client, one graph door. Around it, volume code sits in 10 packages and "camilla" in 5. Two reconcilers write the same env file and start each other. A new source costs 15 to 20 files. |
| Hierarchy | 38 packages, 3 loose modules | 25 packages form one import cycle. 10 are buckets, not subjects. The layers contract ranks 21 packages and ignores 17. `cli/` holds about 6k lines of daemons. Two web pages are 60% domain logic. |
| Types and docs | mypy skips 63 modules; 4 `TypedDict`s; 1,962 `dict[str, Any]` | The docs are mostly true. The gaps are structure: no page names every daemon, and the ADR index has 399 rows (230 on tuning) with no "current decisions" view. |
| Tests | 360k lines, 13k tests, 751 files in one flat folder | No rule says where a test lives. One fact is pinned at several altitudes. 245 fake classes in 116 files (19 fakes of the CamillaDSP client). 36k lines are comments and docstrings. |

What is strong and stays: the single CamillaDSP client and graph door, the
ring layout generated from one source, the measurement toolbox boundary
(`audio_measurement` imports nothing above it), `platform` as a true base
package, the install step table, the secrets compartments, and the CLI and
web page sharing one tuning daemon path (ADR-0460).

## The five rules

The plan applies five rules. Each track below is one rule applied to one
area.

1. **One owner per fact.** A health verdict, a threshold, a setting, a
   vocabulary or a constant is decided in one place, next to its subsystem.
   Every other surface reads it. For a health fact the owner is a module with
   a `snapshot()` function (ADR-0233, ADR-0270). To find an owner, look in
   the subject's package first; if there is none, make it there, not at the
   place of use.
2. **A package is a subject. `web`, `control` and `cli` are shells.** They
   hold routes and argument parsing, and call an owner.
3. **Daemons are crash-only and systemd is the supervisor.** One ladder, two
   unit classes, and no state that waits for a human unless it is a
   deliberate park.
4. **The doctor reads and reports. It does not heal.** A fact is judged once,
   by its Python owner, which also says "the daemon is down, so this was not
   observed".
5. **Typed at the boundary, shared by one file where two languages meet.** A
   payload that crosses a process or a file has one typed shape next to its
   writer.

## Track R — the resiliency protocol

### What exists (checked)

- Five units end a crash loop with `StartLimitAction=reboot`: fan-in, outputd,
  voice, control and the AEC bridge. CamillaDSP parks. mux and the renderers
  go to `failed` and stay there.
- Restart settings come in six hand-copied shapes. Comments have drifted from
  the values (the fan-in unit says it matches CamillaDSP; it does not).
- After CamillaDSP's park, "nothing re-arms the core graph on its own"
  (`deploy/bin/jasper-camilla-recover`). The unit has no `WatchdogSec=`.
- `jasper-source-intent-reconcile.service` is the only writer of
  `/run/jasper-source-intent/allowed/*`. `jasper-mux` and every renderer has
  `ConditionPathExists=` on those markers. `/run` is empty at boot, and the
  job is a oneshot with no `Restart=`. If it fails at boot, no source starts.
- Reconcilers call `systemctl reset-failed` before a restart, which wipes
  systemd's count. `jasper-usbmic-apply` restarts the AEC bridge with no
  reset, which spends that unit's reboot budget.
- Two reboot breakers keep separate records: the boot-loop guard (3 boots per
  hour) and `SystemSupervisor` (1 reboot per 24 h).
- The two park records use different field names and two readers.
- The web servers pat the watchdog with no proof of progress.
- Recovery events use nine log prefixes. A systemd restart and a reboot leave
  no `event=` line. Nothing records why the last boot ended.
- 54% of the lines under `deploy/systemd/` are comments. The ladder is written
  nowhere as one table; eight ADRs each tune one unit.
- On the lab speaker: systemd 257 (Debian trixie). The hardware watchdog is on
  at 1 minute by OS default. Nothing in the repo sets it or checks it.

### The protocol (one ADR)

1. Every long-running daemon is crash-only, and systemd supervises it. A JTS
   process restarts another unit in two cases only. (a) A config change,
   through one helper. (b) A listed wedge detector for a third-party daemon
   that cannot report its own hang: today AirPlay after the AP2 wedge, and
   librespot from mux. The ADR table lists each one.
2. Two unit classes. The **default** class is one prefix drop-in for every
   `jasper-*` unit. The **core** units (fan-in, CamillaDSP, outputd, mux, the
   renderers) state their own values in their unit files.
3. One ladder.
   - Rung 1: restart after a crash, after a short delay.
   - Rung 2: the burst is spent, so the unit is `failed`. One shared
     `OnFailure=` hook runs. It is shell, not Python (ADR-0226). It writes the
     recovery event, runs the unit's one class action, and arms a slow retry.
   - Class actions: fan-in and outputd reboot, because a reboot can clear a
     driver wedge (their `StartLimitAction=reboot` stays in their unit files,
     where the boot-loop guard reads it). CamillaDSP collects its ALSA
     evidence. Voice plays the park cue (non-negotiable 6). Others: none.
   - Slow retry: every unit that does not reboot is started again every few
     minutes, without end. No such unit waits for a human.
4. A deliberate park does not retry until its cause changes. There are three:
   exit 78 (a config refusal), exit 66 (no input; silent by ADR-0340; udev
   brings it back), and the tweeter topology gate (non-negotiable 2). Each
   names what un-parks it.
5. Hang detection is `WatchdogSec=` with one progress-gated heartbeat per
   language. A unit whose pat proves nothing has no `WatchdogSec=`.
6. A reconciler is for state systemd cannot see (hardware, env files). One
   shape: observe, plan, apply, report. One writer per file. The "reset the
   failure count" call is for config changes only. A failure path never
   resets fan-in or outputd (ADR-0409).
7. One park record: one schema, one directory, one reader.
8. Box floor: the hardware watchdog pinned in the repo, the boot-loop guard,
   and `SystemSupervisor` for a starved userspace (ADR-0146). The last two
   write one reboot record.
9. Priority by class: the OOM score and memory limits come from the class,
   so optional units die first.
10. Every recovery writes one `event=recovery.<action> unit= reason=` line.
    The existing `resilience` block of `/state` carries the counts and the
    cause of the last boot. The doctor has one recovery section.

### Steps

| Step | From | Change | Size | Tier |
|---|---|---|---|---|
| R-0 | — | A spike on a lab speaker. Pick the slow-retry primitive (a transient timer armed by the hook, or `Upholds=`). Check prefix drop-ins on each speaker's systemd. Check each install profile (a streambox has no DSP and no microphone) against the two classes. Write the ADR with the ladder table. | ADR | — |
| R-1 | RZ-03, RZ-10 | The shared failure hook (shell): event line, class action, slow retry. CamillaDSP's handler keeps its evidence step and loses "park until a human". | about +60 / −100 | normal |
| R-2 | RZ-01 | Voice, control and the AEC bridge stop rebooting the box; they use the hook. Delete control's exit-78 handler (ADR-0251's own removal condition). Closes B-13. Owner call 1. | −40 / +15 | normal |
| R-3 | RZ-05 | One config-change restart helper (shell) with the reset rule. `jasper-usbmic-apply` uses it. | about 10 | normal |
| R-4 | RZ-04 | The source markers are stored on disk, so a failed boot pass keeps the last verdict. The direction does not change: an absent marker is still closed. | about 20 | normal |
| R-5 | RZ-02 | One prefix drop-in for the default class. Core units state their values. Delete the per-unit copies. `_oom_adj.py`'s 21 rows become class values. | −200 | strict (install) |
| R-6 | RZ-08 | One park record, one reader. | −150 | normal |
| R-7 | RZ-10 | Recovery counts and the last-boot cause in `/state`'s `resilience` block. One reboot record for the guard and the supervisor. | ±40 | normal |
| R-8 | RZ-07 | Pin `RuntimeWatchdogSec=` in a `system.conf.d` drop-in. One doctor row. | +10 | strict (install) |
| R-9 | RZ-06 | `SystemSupervisor` stays. Delete its four knobs and the self-probe that repeats control's `WatchdogSec=`. | about −150 | normal |
| R-10 | RZ-11 | One heartbeat per language. Drop `WatchdogSec=` from the socket-activated web units. | −100 | normal |
| R-11 | RZ-09 | The ADR holds the ladder table. Delete the 45 "Tier N" prose references and the stale comments. | −400 comment lines | normal |
| R-12 | RZ-12 | The grouping supervisor's 30 s re-bond is off by default (multiroom is parked). Closes B-10. | about 5 | normal |

A CamillaDSP hang probe is **not** in the plan. No recorded incident asks for
it, and the project rule is not to defend a hypothetical.

### Done when

A fault drill on a lab speaker passes, with the result table on the tracking
issue. The drill plays sound and restarts daemons, so it needs the owner's
live clearance.

- `kill -9` each core daemon: the unit is active and the audio progress
  counters move again within 10 s; one recovery event line.
- Force an optional daemon into a crash loop: no reboot; the core units'
  restart counts do not change; the doctor shows it; it starts again when the
  fault is removed, with no human.
- Voice in a crash loop: the cue plays once. Voice with no microphone: no cue
  (ADR-0340).
- Stop CamillaDSP until its burst is spent: it comes back with no human.
- Make the source-intent job fail at boot: the sources the household had
  enabled still start.
- `SIGSTOP` fan-in: the watchdog restarts it.

## Track D — the doctor

### What exists (checked)

- A row is `name, status, detail, reason, speaker_silent`
  (`jasper/platform/doctor_contract.py`). The JSON is the same rows sorted
  worst first. No row names its module, its unit, its evidence or its remedy.
  Measured values sit in `detail` prose (one ok row is about 30 `k=v` pairs).
- Rows are sorted by status and then by roster order. A missing DAC shows as
  three peer failures.
- The "last progress is stale" verdict has 7 code sites (doctor, control,
  audio validation) and three thresholds (5000, 3000, 2500 ms; two are
  literals). The AEC bridge stats are "stale" at 30 s in the doctor and at 3 s
  in control.
- The doctor keeps its own split of control's signal-path codes into silent
  and not silent. The web page's JS keeps a copy of the memory thresholds. A
  test pins each copy.
- About 75% of the outputd check validates the shape and the internal
  invariants of outputd's own STATUS reply. The fan-in and ring checks do the
  same.
- About 18 rows only check that the install landed. `check_ram` cannot fail.
  Two rows cover wake-event storage. Parked multiroom carries 13 rows on
  every speaker.
- No row shows the deployed SHA, the unit start times or the restart counts,
  though the doctor already fetches them.
- No doctor row reads the supervisors' snapshots in `/state`.
- A full run costs about 52 subprocess sites, 7 ALSA opens and one child
  interpreter. `scripts/fetch-pi-logs.sh` reads only the cached report
  (ADR-0242).

### The target

**The row.**

| Field | Meaning |
|---|---|
| `id` | stable; the check function's name |
| `module` | the subsystem (`outputd`, `network`, …) |
| `status` | `ok`, `warn`, `fail`, `skipped` (unchanged) |
| `reason` | the existing reason code |
| `detail` | one line, at most 200 characters |
| `evidence` | a dict of measured values, units in the key names |
| `remedy` | the next command or action; empty when ok |
| `unit` | the systemd unit the row is about, or null |
| `speaker_silent` | unchanged |

**Cause first.** A check may name the rows it needs. When one of them failed,
the harness reports the check as `skipped`, with `evidence.blocked_by` set to
that row's id. Then the failing rows are the roots. No new status and no
graph framework.

**The header.** Deployed SHA, boot time, each rostered unit's start time and
restart count, the recovery events since boot, and one verdict line.

**The modes.** The default run reads what the owners publish. `--probe` adds
the ALSA, journal and import probes. The human view shows failing rows and a
count of the rest; `--all` shows every row. `--json` and `--only <module>`
serve an LLM. `--core`, the deploy gate, keeps every probe it runs today: the
renderer device proof (non-negotiable 5), the live `volume_limit` read
(non-negotiable 1) and the import checks. The hearing read stays a direct
read; it is never a projection.

**One owner per verdict.** A threshold lives in a Python `snapshot()` next to
its subsystem. The doctor, `/system/snapshot`, the web JS and the fetch
script project it. The Rust daemons publish facts: progress ages, and a short
list of invariant codes computed when STATUS is read.

### Steps

| Step | From | Change | Size |
|---|---|---|---|
| D-1 | DR-01 | Add `id`, `module`, `evidence`, `remedy`, `unit` to `CheckResult`. Move remedies and values out of `detail`, one module per PR. | +40, then moves |
| D-2 | DR-11 | The header block. No new rows. | +40 |
| D-3 | DR-10 | `needs=` on a check; a dependent is `skipped` with `blocked_by`. One verdict line. | +60 |
| D-4 | DR-13 | Cheap default, `--probe`, failing-only view, the 200-character cap. `--core` does not change. The fetch script may then run the default live, inside ADR-0242's bounded transient unit. | +30 |
| D-5 | DR-03 to DR-06 | One `snapshot()` owner for: daemon progress (7 sites), AEC bridge freshness, the silent flag, memory and PSI tones. Delete the copies and the parity tests. | about −300 |
| D-6 | DR-02 | Delete the doctor's re-check of a daemon's own STATUS shape and invariants. The daemon already refuses a bad config at start; it lists its invariant codes in STATUS. The Python owner from D-5 reports them, and reports "down, not observed". | about −1,500 Python, +100 Rust |
| D-7 | DR-07, DR-08 | Fold the install-landed rows into the drift table. Delete `check_ram` and the second wake-storage row. | about −1,350 |
| D-8 | DR-09 | Skip the grouping module when grouping is off. One usbnet row. | small |
| D-9 | DR-12 | One recovery section that reads Track R's park record and events. Split `resilience.py`. | −100, 300 moved |

### Done when

- A healthy default run prints at most 40 lines and returns in seconds on a
  1 GB Pi and on a Pi Zero 2 W (measure both).
- The JSON has a committed schema.
- No threshold constant is left in `jasper/cli/doctor/`, in the control
  handlers or in the web JS.
- Five seeded faults on a lab speaker (stop outputd, unplug the DAC, stop
  CamillaDSP, drop Wi-Fi, fill the disk): the failing rows are the root
  cause, and its symptoms are `skipped`.
- A fresh LLM agent that sees only `jasper-doctor --json` names the cause of
  each seeded fault.
- About 70 to 90 rows are left. Lane estimate: −5k to −6k lines with tests.

## Track A — the audio pipeline

### Rust and C

Checked at HEAD: fan-in runs at FIFO 30, CamillaDSP at 25, outputd at 35.
Neither Rust unit resets the scheduler on fork and no code lowers a thread,
so the STATUS and TTS-socket threads run at real-time priority too. Logs on
the real-time loops are edge events only, not per period. The per-period
`Vec` in `chip_ref.rs` (B-14) is still there.

| Step | From | Change | Size |
|---|---|---|---|
| A-1 | RS-04 | First, the real-time side stops blocking on locks it shares with the STATUS snapshot (`chip_ref_writes`, `sro_estimator`): use `try_lock`, drop and count. Only then: one helper that starts a thread at normal priority, used for every non-audio thread. Remove the per-period `Vec`. | about +120 / −60 |
| A-2 | RS-02 | outputd's period is the ring slot constant (128). Delete the env key, the Python period axis and the doctor period rows. Keep the DAC buffer axis. Today a box with no declared floor gets 1024 and outputd refuses to start. This closes #2147 as not planned: owner call 6. | about −400 |
| A-3 | RS-07 | STATUS comes from `serde` structs. A committed `rust/contract.json` lists the STATUS keys, like `layout.json`. Python reads it; the tests stop parsing Rust source. | about −800 Rust, up to −1,000 tests |
| A-4 | RS-05 | The daemon skeleton exists once: logging, heartbeat, scheduler name, one boolean env vocabulary (fan-in takes `enabled`; outputd takes `1/true/yes/on`). | about −300 |
| A-5 | RS-10, RS-11 | Delete the 5 env keys nothing writes. Make the plugin's parameters required. Check each speaker's env files first. | about −300 |
| A-6 | RS-06, RS-09 | Crates along real lines: `jasper-pcm` owns rate, channels and sample widths (48 kHz is defined 6 times). Fold `jasper-clock` into the resampler and `jasper-host-clock` into fan-in. Cut `composite.rs` and `reference.rs` out of outputd. | moves, −2 crates |
| A-7 | RS-03 | outputd's TTS reads `JASPER_FANIN_ASSISTANT_*` keys from a file its unit does not load. Give it its own keys or load the file. | small |
| A-8 | RS-01 | The ring protocol exists once: the C plugin links the Rust crate through a C ABI. No ADR explains today's two copies. Owner call 4; a spike comes first. Last. | −4,500 C, +250 Rust |
| A-9 | RS-08 | Fix `docs/audio-paths.md`: `loudness.rs` is in `jasper-tts-protocol`; fan-in does more than sum; add a thread and real-time map. | ±40 |

### Python

Checked at HEAD: `CamillaController` is the only importer of the CamillaDSP
client library, and every graph load passes its door. Nine modules call its
graph-load methods.

| Step | From | Change | Size | Tier |
|---|---|---|---|---|
| P-1 | AP-03 | mux passes its own winner to its volume coordinator. Today that coordinator asks mux's own socket once a second. | +10 | normal |
| P-2 | AP-04 | One writer of `outputd.env`. The coupling pass writes a key equal to outputd's default: stop writing it and remove the line from boxes that have it. Land it with the blank-write in `multiroom/grouping_env.py`. The two reconcilers stop starting each other. | about −80 | normal |
| P-3 | AP-09, AP-10 | Merge the second Spotify router builder, the stray `systemctl` runner and the three env readers. Delete the dead knobs. | about −130 | normal |
| P-4 | AP-11 | Move the non-audio files out of the six buckets (conversation history, wake conditions, model downloads, …). | 3.5k moved | normal |
| P-5 | AP-02 | `jasper/volume/`. A move plus contract edits (see "How to run it"). The delete of about 10 forwarding methods is its own PR. | 4.5k moved | strict |
| P-6 | AP-05 | `jasper/camilla/`: the client, the fader owner, the limit, apply, emit. The one place to read for non-negotiable 1. A move plus contract edits; the locked hearing test moves its path with it. | 2.5k moved | strict |
| P-7 | AP-07, AP-08 | `jasper/route/`: settings, plan, observations, ring, coupling. | 3.2k moved | normal |
| P-8 | AP-01 | `jasper/output/`: the DAC registry, topology, the hardware reconcile. | moves | normal |
| P-9 | AP-06 | One source table: extend `jasper/local_sources/registry.py` with each source's probe, pause and volume hooks. mux iterates the rows. No third registry. The 13-step checklist in the docs becomes "add a row". | −300, 600 moved | normal |
| P-10 | AP-01 | Delete the six bucket names from the layers contract. Closes P-01. | toml | normal |

### Done when

- No non-audio thread runs at real-time priority (read it from `/proc` on a
  lab speaker), and the audio progress counters show no new underruns.
- `contract.json` is committed and checked; no Python test opens a `.rs` file.
- Each env file under `/var/lib/jasper/` has one writer.
- Adding a source is one table row and its unit.
- `volume`, `camilla`, `route` and `output` exist; the six bucket packages do
  not.

## Track H — hierarchy and shells

### The target map of `jasper/`

- **Base:** `platform` (process plumbing only), `identity`, `net`.
- **Audio:** `local_sources`, `volume`, `camilla`, `route`, `output`, `fanin`,
  `usbsink`, `bluetooth`, `audio_validation`.
- **Microphone:** `mics`, `xvf`, `aec`, `chip_aec`.
- **Voice:** `voice` (with the wake loop and its config), `tools`, `cues`,
  `transit`.
- **Tuning:** `active_speaker`, `audio_measurement`, `sound`,
  `bass_extension` (Track L).
- **Rooms:** `multiroom`, `peering` (parked; moves only).
- **Shells:** `control`, `web`, `cli`, and `mux` as the source arbiter.

| Step | From | Change | Size |
|---|---|---|---|
| H-1 | PL-06, PL-05, HI-08 | `voice_daemon.py` becomes `voice/wake_loop.py`. The entry point is `voice.daemon_main:main`. `config.py` becomes `voice/config.py`. | 2.2k moved, 24 test files |
| H-2 | PL-08, PL-09 | The provider catalog entry carries its factories (the provider list is hard-coded in 6 places). Delete the Protocols with one implementer. | −220 / +60 |
| H-3 | PL-07 | Cut manual sessions and the input gate out of `WakeLoop` (51 methods). | 450 moved |
| H-4 | PL-10, HI-07 | Daemons leave `cli/`: `usb_mic` to `usbsink`, `aec_*` to `aec`, `wiim_remote_ce` to `accessories`. Script names do not change. | about 6k moved |
| H-5 | HI-05, PL-13 | `platform` keeps plumbing only (`biquad`, `ring_header`, `volume_latch` and others go to their audio domain). `service_state` splits by feature. | about 5k moved |
| H-6 | PL-11 | The control handlers lose their domain logic (the kick coalescer, the diagnostics refresh). | 500 moved |
| H-7 | PL-01 to PL-04 | Web, after the held PRs: one handler factory (18 `log_message` copies go); `_common.py` splits by concern; one save and clear owner per credential file; pairing and bond logic move to their domain. Closes p06c and p14b. | −650, 2.6k moved; PL-04 is strict (secrets) |
| H-8 | PL-12 | The 9 stray `systemctl` call sites use the wrapper. One `amixer` wrapper. | −120 / +60 |
| H-9 | HI-01 to HI-03 | The layers contract ranks every package (17 are ignored today). Hoist or mark the 275 unmarked local imports. `fanin` stops importing `cli`. | toml, 275 lines |

Not worth the churn: a rename of `active_speaker` (240 test files import
it); a move of `mux.py` on its own; a one-sweep mirror of all 751 test files.

Knobs: 644 `JASPER_*` and `JTS_*` names, 106 of them in no installed file, no
test and no doc. The plan deletes the dead ones (A-5, P-3) and adds no knob
table. A table is new machinery; revisit it only if the count grows again.

### Done when

The package graph is a DAG under the layers contract with no ignore list.
`cli/` holds argument parsing and the doctor. No file under `web/` writes an
env file or defines its own handler class.

## Track T — types, docs and tests

**Types.**

| Step | From | Change |
|---|---|---|
| T-1 | DC-08, DC-12 | Five typed shapes, each next to its writer: the STATUS replies (keys from `contract.json`), the doctor row and header, the `/state` blocks, the park record, the graph-safety result. The measurement take record waits for Track L. |
| T-2 | DC-08 | A module leaves mypy's 63-entry ignore list when its payload gets a type. No new checker. |

**Docs.**

| Step | From | Change |
|---|---|---|
| T-3 | DC-01 | `docs/daemons.md`, written by hand, about 80 lines: one row per daemon (unit, owner module, socket or port, one link). |
| T-4 | DC-05 | Reshape the ADR index once: current decisions by subsystem first, history below, tuning in four sections. Retarget the 8 code cites of superseded ADRs. Append-only stays. |
| T-5 | DC-02, DC-04, DC-07 | Delete two pointer stubs, `dumb-endpoint-bringup.md` (871 lines, marked historical), the PipeWire note, `changelog.md`, and `doc-map.toml` with its script if nobody uses it. About −2,300 lines. Owner call 5. |
| T-6 | DC-06, DC-09 to DC-11 | Fix the few wrong claims. A module docstring is at most 8 lines and points at its ADR (143 are longer). Trim history comments. Do this in files a track already touches. |

**Tests.**

| Step | From | Change |
|---|---|---|
| T-7 | TS-05 | The home rule: a test lives in `tests/<pkg>/`, by the door it enters. Tests move with their package in the Track A and H move PRs. No separate sweep. |
| T-8 | TS-04 | Two shared doubles in `tests/fakes/`: the CamillaDSP client (19 copies today) and the `systemctl`/`run` stub (25 copies). No more for now. |
| T-9 | TS-01 | A second mechanical sweep of narration docstrings and comments in tests. About −20k lines. |
| T-10 | TS-02, TS-03, TS-07 | The door rule: one behavior, one pin, at the highest altitude that can express it. Convert about 1,400 prose asserts to codes. Delete "is gone" tests with no non-negotiable tie. The non-negotiable paths stay heavy. Owner call 3. |

## Track L — after the first real tuning session

The tuning engine was rebuilt in the last two weeks. Nothing moves there
before the first session on new hardware (#6407).

- `crossover_v2` is not a layer. It and its parent import each other about
  900 times. Dissolve it into `active_speaker/<cluster>/`: `declaration`,
  `safety`, `capture`, `session`, `evidence`, `fits`, `tune`, `graph`,
  `apply`, `views`, `refusal`, `client`, `lab`. Closes S-14.
- The clusters do not form a DAG today. Split the four hub modules first
  (`measurement_programs`, `profile`, `run_manifest`, `refusal_copy`).
- About 2.6k lines of session engine move out of `jasper/web/`.
- One cluster per PR. The graph, apply and safety clusters are strict tier.
  About 140 test files need import edits across the sweep.
- Then: the two tuning design docs fold into the Skill (DC-03), and the take
  and set records get types.

## Order of work

One lane owns each folder. The doctor lane makes every edit under
`jasper/cli/doctor/`; another lane that needs one hands it over.

**Wave 0 — decide and unblock.**
The owner decisions below. Land or close the four held PRs (#6362, #6387,
#6392, #6363): they rewrite the web and install files this plan touches.
Reserve three ADR numbers (#4405) and write the ADRs: the resiliency
protocol, the doctor contract, the package map.

**Wave 1.**
- Resiliency: R-0 to R-5.
- Doctor: D-1 to D-4, D-7, D-8.
- Rust: A-1, A-9.
- Python audio: P-1, P-3, then A-2 with P-2 as one piece of work (they edit
  the same writers).

**Wave 2.**
- Resiliency: R-6 to R-12 (after D-1, because they add doctor fields), then
  the fault drill.
- Doctor: D-5, D-6, D-9.
- Rust: A-3, A-4, A-5, A-7.
- Voice: H-1 to H-3.

**Wave 3 — the package moves, one domain per PR, one at a time.**
P-4 to P-10, then H-4 to H-6, then H-9. Each move PR carries its tests to
`tests/<pkg>/` (T-7).

**Wave 4.**
Web (H-7, H-8), types (T-1, T-2), docs (T-3 to T-6), tests (T-8 to T-10),
Rust crates (A-6), the ring spike (A-8).

**Later.** Track L.

Scale: about 100 PRs. Lane estimates: about −12k to −18k lines of code and
docs, about 25k lines moved, and −20% to −30% of test lines if owner call 3
is yes.

## Owner decisions

Each row has the conductor's pick. A row the owner does not name follows the
pick. The owner accepted every pick on 2026-12-14; the work is tracked on
#6485.

| # | Decision | Pick |
|---|---|---|
| 1 | Voice, control and the AEC bridge never reboot the box. Voice plays the park cue and retries slowly. The cost: today's reboot can clear a wedged USB microphone; after this, only the USB recovery job does. | Yes. Music comes first. |
| 2 | No state waits for a human except the three deliberate parks. CamillaDSP and any unit with a spent burst get a slow retry without end. This replaces the "park until a human" of ADR-0175 and ADR-0264. | Yes. |
| 3 | The test door rule, with a delete accepted only when its package's line coverage does not drop. | Yes, after Wave 3, so coverage is measured on the final layout. |
| 4 | One ring implementation (the C plugin links the Rust crate). | Spike first, in Wave 4. Record the answer in an ADR either way. |
| 5 | Delete `changelog.md`, and `doc-map.toml` with `docs-impact.py`. | Delete. |
| 6 | outputd's period is a constant, which closes #2147 (a period derived from the DAC's floor) as not planned. | Yes. Build it again if a DAC needs it. |
| 7 | Start the package moves in Wave 3, audio first. (#6391 ordered them "last and alone".) | Yes. |

## Decisions this plan changes

Each new ADR must name what it supersedes or amends.

| ADR | What changes | Step |
|---|---|---|
| 0146 | The reboot tiers T5.1 to T5.3 are replaced by the one ladder. `SystemSupervisor` stays for the 05-23 starved-userspace incident. | R-0, R-2, R-8, R-9 |
| 0175, 0264 | CamillaDSP's handler keeps its evidence step; the park gets a slow retry; the record path and fields change. | R-1, R-6 |
| 0267 | Replaced by the ladder table. | R-0 |
| 0251 | Its removal condition is met; control's exit-78 handler goes. | R-2 |
| 0221 | The markers move from `/run` to disk. Absent is still closed. | R-4 |
| 0409 | Kept. The reset rule in protocol point 6 restates it. | R-3 |
| 0340 | Kept. Exit 66 is a deliberate, silent park. | R-0 |
| 0226 | Kept. Every hook and helper on a restart path is shell. | R-1, R-3, R-7 |
| 0233, 0270 | Kept and extended: the `snapshot()` owner is rule 1. The "verdict layer" wording is amended; the `/state` key count does not change. | D-5, D-6, R-7 |
| 0242 | The fetch script may run the cheap default live, inside the same bounded unit. | D-4 |
| 0248 | Kept. The deploy gate reads the same unit states; check it after R-5. | R-5 |
| 0351 | Kept. The locked hearing test follows its module's path. | P-6 |

## What this plan does not absorb

These rows of tracker #6391 stay there: the owner calls on the USB
microphone export, the wake models and the git-history scan; the hardware
proofs; the acoustics findings (A-02 to A-10), which wait for a later
program; the install chain (p11, p12), which waits for the held PRs.

This plan absorbs: P-01, S-14, p06c, p14b, B-10, B-13, B-14, and the second
pass of T-02 and T-05.

## How to run it

- One concern per PR, under 400 changed lines, except a move PR.
- A move PR is a move plus contract edits: the import-linter sub-contracts
  and the mypy ignore entries in `pyproject.toml`, the string `monkeypatch`
  targets in tests, and the import set of `--core` (ADR-0233 rule 5). Its
  description carries the old-path to new-path map and one command that
  rewrites imports, so a session with an open branch can rebase. There are no
  import shims.
- Review by tier (`AGENTS.md`). Strict here: R-5, R-8, P-5, P-6, PL-04 in
  H-7, A-8, and the graph, apply and safety clusters of Track L.
- A track is done when its "Done when" list passes on a lab speaker, not when
  its PRs merge.
- At most five builders at a time. Two builders never touch the same files.
- Report code, test and doc line counts apart. Aim for net-negative code.
- No new always-on process. Every hook is a oneshot.
- Per-lane reports go on the tracking issue (ADR-0284), not in git.

## Checked, and corrections

Confirmed by a checker reading the cited code: the row contract and JSON
shape; the 7 staleness sites; the two bridge thresholds; the doctor's copy of
the signal-path split; the JS threshold mirror; `check_ram`; the sort order;
the restart table for ten units; CamillaDSP's missing re-arm; the
`reset-failed` calls; the two breakers; the missing watchdog setting; the two
park schemas; the 54% comment share; the mux self-query; the two writers of
`outputd.env` and the wrong "single writer" comment; the mutual kicks; the
single CamillaDSP importer; the duplicate Spotify router builder; volume
files in 10 packages; the 17 ignored packages; the outputd period default;
the real-time priority of every thread; the two boolean vocabularies; the six
48 kHz constants; the crate consumers.

Traced by the conductor: the source-intent job is the only caller of
`publish_allowed_markers`, and mux and the renderers are gated on its markers.

Lane claims that did not hold:

| Claim | What was true |
|---|---|
| The Rust daemons publish no health verdict. | They publish a few (the AEC clock verdict, `content.deaf`, `direct.health`). |
| The second TTS engine is a copy of the first. | The protocol is already shared. `TtsMetrics` and `PlayoutLedger` share only names. The merge is dropped; A-7 keeps the env-key fix. |
| Fan-in logs synchronously on its real-time loop in `mixer.rs`. | Those calls are setup. Only edge-event logs run on the loops. |
| Nine Rust env keys have no writer. | Five. Four are seeded by `.env.example`. |
| `JASPER_TTS_MIX_STAGE` does not exist. | It exists in Python, not in Rust. |
| 168 doctor rows; 6 graph-load callers. | 167 rows; 9 callers, all through `CamillaController`. |
| The fetch script refuses to run the doctor. | It reads the cached report by design (ADR-0242). |

Corrections to the first draft of this plan, from the reviewer:

| The draft said | The correction |
|---|---|
| Restart forever with no burst limit. | Then no unit reaches `failed`, CamillaDSP's handler never runs, and the boot-loop guard (which reads `StartLimitAction=reboot` from unit files) sees nothing. The ladder keeps its bursts and gains one shared failure hook. |
| Only exit 78 and the topology gate park. | Exit 66 (no microphone) is a deliberate, silent park (ADR-0340). |
| Voice retries forever. | A crash loop would be deaf with no cue. The hook plays the cue when the burst is spent. |
| Delete `SystemSupervisor`. | It is the only catch for a starved userspace while PID 1 still pats the watchdog (ADR-0146). It stays, trimmed. |
| The source gate fails open with "denied" markers. | That brings back the bug ADR-0221 fixed. The allowed markers move to disk. |
| A helper resets the failure count before any restart. | Never from a failure path on fan-in or outputd (ADR-0409). |
| No JTS process restarts another unit. | Two wedge detectors for third-party daemons are needed and listed. |
| A cheap doctor default. | `--core` keeps every probe; the hearing read stays direct. |
| Lower the helper threads. | First remove the blocking locks they share with the real-time side, or a lowered thread can stall it. |
| Move the health judgment into Rust. | The Python `snapshot()` owner judges, because only it can report a daemon that is down. |
| Four Wave 1 lanes share no files. | Three pairs did. The waves and the one-lane-per-folder rule fix it. |
| A `caused_by` field, generated docs, a five-part test kit, a third source registry. | Cut to: `skipped` with `blocked_by`, hand-written docs, two doubles, the existing registry. |

Everything else stands on its lane's evidence alone.

## Not opened

Most test bodies. The bodies of `network.py`, `usbsink.py`, `grouping.py` and
the ring and fan-in doctor modules. The Python behind source intent, grouping
reconcile and accessories. The Wi-Fi and USB recovery script bodies. Most
Rust bodies outside the central files, all Rust test modules, and the body of
`pcm_jts_ring.c`. The multiroom, peering, net and identity packages (counted
only). About 230 tuning-engine modules (import graph and docstrings only).
Most ADR bodies outside the 30 the reviewer read. The four held PRs. No
timing was measured.

## What only hardware can prove

Every row of the fault drill. The slow-retry primitive on each speaker's
systemd (the lab speaker has 257; check the others). The two unit classes on
a streambox. The doctor's run time on a 1 GB Pi and a Pi Zero 2 W. That
lowering the helper threads changes no audio timing. The ring spike: one
Rust-backed plugin loaded by CamillaDSP, snapclient and the doctor's probe.
