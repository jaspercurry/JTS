# Audio paths and software volume knobs

One audio path reaches the final output owner. On solo and active-output
speakers, renderer audio and assistant TTS converge in `jasper-fanin` before
CamillaDSP, then `jasper-outputd` owns the final hardware sink. A passive
bonded member is the deliberate exception: its local TTS enters outputd after
CamillaDSP. That mix-stage boundary is what makes volume-controlled output and
assistant loudness behave differently on the two shapes, so it is the first
thing to establish when testing either.

Why the pre-mix sits in fan-in at all — CamillaDSP takes one ALSA capture
device per process — is [ADR-0282](adr/0282-the-pre-mix-lives-in-fan-in.md).

## The physical path

```
MUSIC / CONTENT chain (gets CamillaDSP processing)
    shairport-sync, librespot, bluealsa-aplay, correction/test playback
        → private snd-aloop lanes: hw:Loopback,0,{0-2,4} → 1,{0-2,4} ─┐
    USB audio (UAC2 gadget), where the reconciler has armed           │
    JASPER_FANIN_USB_DIRECT                                           │
        → jasper-fanin DIRECT-captures hw:UAC2Gadget: no aloop hop,   │
          no bridge process (ADR-0107) ───────────────────────────────┤
                                                                      ▼
              → jasper-fanin → Ring A (/dev/shm/jts-ring/program.ring)
              → jasper-camilla (jts_ring_capture; main_volume + filters)
              → Ring B (/dev/shm/jts-ring/content.ring), or the ACTIVE ring
                (/dev/shm/jts-ring/active-content.ring) on a roleful box
              → jasper-outputd → outputd_dac → amp → speakers

TTS / CUE chain (CROSSED OVER on every output profile)
    jasper-voice TtsPlayout → /run/jasper-fanin/tts.sock
                                   → jasper-fanin, mixed after program duck
                                   → jasper-camilla crossover/protection
                                   → Ring B, or the ACTIVE ring on a roleful box
                                   → jasper-outputd final sink
                                   → selected DAC(s) → amps → drivers
```

Renderer ingress has two shapes and no third: an snd-aloop lane, or fan-in
opening a capture device itself
([ADR-0281](adr/0281-renderer-ingress-is-aloop-lanes-plus-usb-direct-capture.md)).
Only the `usbsink` lane takes the second, and only where it is armed.

**The USB leg specifically.** `usbsink` is the one lane with no aloop
substream: its `INPUT_LANES` pair has an empty PCM. Pair 3 stays unused, and
`JASPER_FANIN_USB_DIRECT` decides whether the lane has a transport at all.
Armed (any on word; the reconciler writes `enabled`), fan-in opens `hw:UAC2Gadget` as an S32_LE
capture and feeds the lane resampler, which is the whole USB data plane
(ADR-0107). Unarmed, the lane is `LaneTransport::Disabled`: it opens nothing and
renders silence, keeps its roster label so mux can still address it, and
publishes `source: "disabled"` in `STATUS`. USB audio is then *unavailable*
rather than degraded — there is no aloop fallback for USB. Arming is not an
operator toggle: the
reconciler is the single writer of that key and arms it on any box that has
the resolved USB gadget capability, USB Audio Input on in the household, a role
that permits local sources, and the coordinator-derived
`jasper-usbsink.service` enablement. Off such a box it writes the explicit
`disabled` rather than unsetting, so a stale `enabled` in
`/etc/jasper/jasper.env` cannot win. The decision lives in
`jasper/route/coupling_auto.py`; the env I/O and daemon transitions in
`jasper/route/coupling.py`. `jasper-usbsink.service` itself runs no
process — it is the readiness marker the coordinator drives.

The lane labels, and which label carries which source, are owned in two places
and mirrored nowhere: `INPUT_LANES` in `rust/jasper-fanin/src/config.rs`
and `MUSIC_SOURCE_SPECS` in `jasper/local_sources/music_sources.py`. The ALSA
substream-pair allocation behind the aloop lanes is owned by
`deploy/modprobe.d/snd-aloop.conf`. Room-correction and test playback have
their own `correction` lane, always mixed. Fan-in gates each lane (mux's
select), fades lanes in and out of the sum, resamples the USB direct
lane and, when armed, steers the USB host clock. It steers the clock of each
aloop lane to the DAC rate
([ADR-0521](adr/0521-fan-in-steers-each-loopback-lane-to-the-dac-rate.md)). It
mixes assistant TTS and cues with the program duck and loudness matching, then
writes Ring A.

The TTS chain above is also the active-output topology: assistant audio stays
in fan-in upstream of CamillaDSP so it rides the crossover/protection graph,
and outputd's post-crossover TTS mixer is not armed on active endpoints.
Passive/dumb bonded multiroom members are the exception — the grouping
reconciler points voice at `/run/jasper-outputd/tts.sock` and outputd mixes
that speaker's own assistant audio into its local post-round-trip content lane,
so replies do not ride the shared sync buffer.

The SHM slot ring is the only transport between fan-in, CamillaDSP and outputd.
The program wire is fixed `S32_LE`: fan-in publishes it unconditionally, and
the Python renderer gives the ioplug conf.d and CamillaDSP the same format.
CamillaDSP writes the post-DSP stereo program to `jts_ring_playback` and outputd consumes
Ring B one DAC-sized slot at a time. A roleful (active-crossover) box has a
ring of its own, carrying POST-crossover per-driver channels rather than a
full-range stereo program. That role rides the device NAME because it cannot
ride the width — on a 2-way speaker both rings are 2 channels — so outputd
admits the ACTIVE ring only when the hardware reconciler's
`JASPER_OUTPUTD_RING_ACTIVE_ENDPOINT` marker says so. The snd-aloop route
between those three daemons, and the machinery that migrated a live box between
the two, were retired under [ADR-0100](adr/0100-one-audio-transport.md).

A topology the ring cannot serve does not degrade onto a second path — it
parks loudly: doctor FAIL, `/system/snapshot.transport_park`, and one row per
park on the `/system` page, which is the only browser-facing park presentation
([ADR-0187](adr/0187-park-presentation-is-the-system-screen-only.md)).
`jasper/control/transport_eligibility.py` is the single classifier all three
surfaces read, so they cannot name different reasons for one box. Hard-park refusals
that prevent guessing — a full-range program into a protected driver — are
separate and survive: hearing safety, not transport arbitration.

## Threads and real-time

| Daemon | Thread | Role | Policy |
|--------|--------|------|--------|
| fan-in | main | read, mix and publish loop | FIFO 30 |
| outputd | main | playout loop to the DAC | FIFO 35 |
| outputd | `outputd-chip-ref` | writes the chip AEC reference PCM | FIFO 35 |
| fan-in | `fanin-state-server`, `-heartbeat`, `-direct-opener`, `-source-notify`, `-host-clock`, `-output-clock` | STATUS, watchdog, PCM open, mux hints, USB clock servo, pacing poll and aloop lane clocks | OTHER |
| outputd | `outputd-state`, `-heartbeat` | STATUS, watchdog | OTHER |
| both | `<daemon>-tts-ipc`, `-tts-client`, `-assistant-reference-writer` | TTS socket, reference file | OTHER |

The units give the whole process FIFO. Audio threads keep it; every other
thread starts through `jasper_daemon::spawn_helper`, which drops it to OTHER.
Real-time code only `try_lock`s a lock a helper shares, and outputd counts each
skip under `rt_lock_skips` in STATUS. One known exception can still wait
briefly: the std `mpsc` waker mutex.

## Manual source selection

The landing page's Source selector chooses which enabled renderer lane
the speaker passes; it does not turn renderers on or off. The on/off
surface remains `/sources/`.

Control path:

```
deploy/index.html
  → jasper-control /source/state + /source/select
  → jasper-mux UDS /run/jasper-mux/control.sock
  → jasper-fanin UDS /run/jasper-fanin/control.sock
  → selected input gate in the fan-in audio loop
```

Ownership is deliberately split:

- `jasper-mux` owns policy and the source-handoff transaction. Auto mode is
  source-neutral latest-start-wins: every confirmed inactive→active transition,
  including USB frame flow, becomes the winner, and losing the winner falls
  back to the newest source still active. Confirmed-start order is
  process-local, so sources first observed active in one snapshot fall back to
  `MUSIC_SOURCES` registry order. Manual mode persistently pins the
  user-selected source; `/sources/` disables sources entirely. Native producer
  events are wake hints only — `jasper/local_sources/source_events.py` translates librespot
  inotify and AirPlay/Bluetooth D-Bus signals, fan-in sends USB frame-flow
  edges over mux's UDS — and every hint plus the fixed 1 Hz lost-alert patrol
  enters the same reconciler, which re-reads source state before applying
  policy. Alert arrival order never chooses the winner. The two event-backed
  probes — AirPlay over `busctl`, Bluetooth over BlueZ `MediaTransport1` — are
  re-read on that patrol once per `EVENT_BACKED_PROBE_SEC` instead of every
  tick; an alert naming either source still probes it at once. Source metadata
  (fan-in lane label, volume carrier) lives in `jasper/local_sources/music_sources.py`;
  operational lifecycle resources — the units that run, advertise, park while
  paired as a follower, restore on unpair and refresh after audio-graph
  changes, plus the `health_units` subset whose failure means the source is
  broken — live in `jasper/local_sources/registry.py`, which declares
  resources while the handoff below owns how intent is applied.
- Mux's `STATUS` already answers "what is audible now" in one field,
  `active_source`, which folds the test lease, the manual pin and a still-playing
  winner into one name. Readers consume that field and do not rebuild the answer
  from the pin and the raw winner: `RendererClient.selected_source()` returns it
  verbatim. Mid-handoff the honest answer would be `idle` — the losing source has
  stopped and the winner is not committed — so while the transition lock is held
  mux keeps answering its **last committed** name instead. That is what lets a
  reader treat a plain `idle` as *true* idle: the volume coordinator maps it to
  `Source.IDLE` and takes the attenuating Camilla-master carrier rather than
  resolving a carrier against a lane mux is about to leave.
  `/state.active_source` is this field verbatim, `idle` and the test lane's
  label included, and `null` when mux does not answer (ADR-0512). Every reader
  is fail-soft: an unreachable mux, an unparseable reply or a missing field is
  `None`, never an error. `active_renderers()` stays the raw per-renderer view.
- One source can be silenced through mux from outside: `PREEMPT airplay`.
  Deliberately AirPlay-only — its escalation is bounded by two 2 s `busctl`
  calls a socket client can wait out, while Spotify's tier-2 `try-restart` is an
  8 s worst case no client can, and nothing calls the other lanes. Any other
  name is refused with an `error` payload rather than silently ignored, and
  callers pass a 6 s timeout to cover the bounded escalation.
- Before mux exposes a new lane it asks
  `VolumeCoordinator.prepare_source_handoff(...)` to make the target volume
  carrier safe, sends `SELECT <label>` only then, and converges the
  steady-state carrier afterwards with `finalize_source_handoff(...)`. This is
  the guard against loud source-switch transients such as Spotify (Camilla
  0 dB) → AirPlay (Camilla-as-master). Mux logs one
  `event=source.handoff_start` and one terminal `event=source.handoff` per
  transition, both with a stable `id` also exposed in
  `/source/state.last_handoff`; a converge that fails after the gate has
  already moved logs `event=source.handoff_finalize_failed` with that same
  `id`, and the terminal record carries `result=finalize_failed`. So a switch
  is correlatable across journal, dashboard and control API without
  phase-by-phase log spam. When a Spotify winner stops, mux runs
  the same handoff to idle before the gate closes, so Camilla carries the
  listening level again. Mux also runs the volume observer and the boot
  restore (ADR-0455).
- `jasper-fanin` owns the cheap audio gate and nothing above it. Its control
  socket takes `STATUS`, `SELECT <label>` (pass one renderer lane) and `NONE`
  (pass none). None of them carry policy — fan-in never chooses a source. The correction/test lane is always mixed so diagnostics and room
  correction still work. Fan-in starts in `NONE`, and mux keeps it there
  whenever no source has a guarded winner.
- `jasper-control` is the HTTP proxy for the web UI, and merges `/sources/`
  availability into `/source/state` so unavailable renderers can be disabled in
  the landing-page selector.

Those three sockets share one client and one vocabulary. Every sender goes
through `jasper.platform.uds.daemon_command`, whose single timeout covers
connect, send, response and close; every command line is built by a helper in
`jasper.platform.wire`. For the verbs `wire.py` owns — the fan-in select
verbs, the mux verbs and the TTS verbs — no caller spells one as a
literal, so a rename is one edit in `wire.py` plus its dedicated wire-format
pin in `tests/test_wire_contracts.py`, which spells every verb as a literal on
purpose so a formatter change that moves a byte on the wire fails there.

## Adding a new music source

The canonical checklist for another source that should play as
**music/content**. Not for TTS, cues, wake sounds or other assistant-owned
audio, which stay on the TTS/test-tone path. Keep the change boring: a new
source looks like the existing AirPlay, Spotify, Bluetooth or USB lanes, and
introduces no second mixer, second output device or new volume model.

1. **Give it one private fan-in lane.** Either an snd-aloop lane — one PCM
   alias in `deploy/alsa/asoundrc.jasper`, pinned to 48 kHz stereo `S32_LE` via
   `plug`, over a substream pair allocated in `deploy/modprobe.d/snd-aloop.conf`
   (`0` Spotify, `1` AirPlay, `2` Bluetooth, `4` correction/test; `3` UNUSED
   because USB is fan-in's direct capture, and `5`–`7` UNALLOCATED because the
   central hops those pairs carried are rings) — or, when fan-in can capture
   the source from a card of its own, a direct capture like the UAC2 gadget's:
   no alias, no aloop pair, fan-in opens the device. If the aloop pairs are
   exhausted, redesign the topology rather than overloading snd-aloop.
2. **Teach `jasper-fanin` about the lane.** Extend `INPUT_LANES` in
   `rust/jasper-fanin/src/config.rs` with its `(label, capture_pcm)` pair.
   An empty PCM reserves the USB direct slot. An aloop input that cannot be
   opened fails the daemon. Keep the label stable — mux uses it to select
   the lane.
3. **Wire the source daemon to the alias**, never to a ring PCM or a raw
   `hw:Loopback,*` name. Order the unit after `jasper-fanin.service` and reuse
   the existing sources' hardening/resource patterns. An optional source
   defaults off and costs zero resident RAM while disabled.
4. **Expose fail-soft playing state.** Add one probe in
   `jasper/local_sources/source_state.py` and surface it through
   `RendererClient.active_renderers()`, preserving the public bool contract
   (`False` plus debug logging on failure). If mux needs it for arbitration,
   also expose a tri-state observation where `None` means unknown, so one
   failed read is a bounded grace rather than a stop/start flap. This state
   feeds mux, volume, dashboards and voice tools — do not duplicate the probe
   per caller. If the renderer has a native event surface, add a wake adapter
   in `jasper/local_sources/source_events.py`; it marks the source dirty and must never
   choose a winner or command fan-in.
5. **Declare source metadata.** One `Source` enum member and one
   `MusicSourceSpec` in `jasper/local_sources/music_sources.py`: public ID, fan-in label,
   renderer active key, `/sources/` wizard key, display name, `volume_mode`.
   `VolumeMode.PUSH` means the source's own API carries `listening_level` and
   CamillaDSP returns to 0 dB; `VolumeMode.CAMILLA_MASTER` means CamillaDSP
   carries it.
6. **Declare source lifecycle resources** in `jasper/local_sources/registry.py`:
   persistent intent unit, runtime units, parked-follower units, advertise
   units, audio-refresh units, and any implementation subresource (as USB does
   with its readiness marker and gadget owner). Extend the fixed intent
   allowlist, and add a concrete applier only where plain systemd
   enable/start/stop is not enough. Never add a second persistence path or
   infer intent from process state.
7. **Define preemption** in `jasper/mux.py`, preferring a renderer-owned API:
   AirPlay uses shairport-sync's native `DropSession` after a successful fan-in
   handoff, Spotify uses Web API pause. A USB host cannot be paused; the
   fan-in gate alone silences it (ADR-0514). Cleanup failure must be observable and must not undo an
   already-completed handoff. Do not add a per-source escape-hatch env var to
   turn the preemption off — a preemption that does not work is a bug to fix. A
   source that genuinely cannot be controlled from the Pi documents that it may
   briefly mix. A caller outside mux that needs a source silenced asks mux over
   the control socket rather than reaching for the renderer itself — but only
   AirPlay is exposed that way (see above), so do not assume a new source earns
   a `PREEMPT` verb.
8. **Wire manual source selection.** The mux/control allow-lists derive from
   `jasper/local_sources/music_sources.py`; add the landing-page button in
   `deploy/index.html` and keep `/sources/` as the on/off surface.
9. **Teach the coordinator source-specific volume I/O.** Handoff safety policy
   comes from `volume_mode`, but a push-mode source still needs one writer in
   `jasper/volume/volume_push_sources.py`. Add inbound observation only if the source has a
   reliable user-facing volume surface.
10. **Decide transport/metadata truthfully.** If voice `pause`, `next`,
    `previous` or `now playing` can control the source, wire
    `jasper/tools/transport.py`; if not, return a concrete "not supported for
    this source" response.
11. **Add operator surfaces and observability**: `/sources/` if it can be
    enabled/disabled, `/state` if it has useful live state, `jasper-doctor` for
    topology drift and runtime health, and `jts-audio.slice` / no-swap checks
    for any resident audio-path daemon.
12. **Protect measurements and tests.** Give the source a fan-in lane, so
    `measurement_window()` isolating the correction lane silences it during a
    sweep, and add tests for asound wiring, fan-in config, source-state fail-soft behavior,
    mux preemption, source-handoff safety, volume dispatch and wizard toggles.
13. **Update docs in one place, then link.** This section is the cross-cutting
    checklist; the [documentation index](README.md) links current operational
    truth.

## Volume knobs and which path each affects

| Knob | Where it lives | Music | TTS |
|------|----------------|-------|----------------------------|
| CamillaDSP `main_volume` (listening level/source volume) | DSP, websocket port 1234 | yes | yes on pre-DSP fan-in; already upstream of passive outputd TTS |
| fan-in program duck | `jasper-fanin` TTS socket | yes | no |
| Source slider (Spotify Connect) | Renderer-side, before the fan-in lane | yes | no |
| Source slider (AirPlay, Bluetooth phone, host USB) | Moves `listening_level`, applied by CamillaDSP `main_volume` | yes | as `main_volume` |
| Source amplitude (PCM data) | The WAV / TTS PCM buffer | yes | yes |
| Assistant loudness matcher (auto) | jasper-fanin + provider profiles | n/a | yes |
| Apple dongle Headphone | Hardware mixer | (pinned 100%) | (pinned 100%) |
| TPA3255 amp | Physical knob | yes | yes |

Notes:

- `master_gain` is the CamillaDSP mixer the graph changes WIDTH at — identity
  on a flat stereo passive box, but carrying the mono fold and the active
  split on the shapes that need them
  (`jasper/active_speaker/graph/emit/flat.py`). Ducking never touches it; Camilla-side
  ducking operates on `main_volume`.
- The voice loop owns the duck/restore lifecycle and sends it through
  `TtsPlayout` down the same socket as the speech it is ducking for
  (`event=voice.duck`, `event=voice.duck_failed` — the voice loop's own
  prefix, because the voice loop is what ducked); fan-in owns where the
  attenuation happens, logs its own
  transitions as `event=fanin.program_duck`, and takes the depth from
  `JASPER_DUCK_DB` (cues: a fixed -6 dB). On the leader of a passive pair
  outputd does this with the same code and logs `event=outputd.program_duck`.
- `listening_level` is the canonical user-facing volume in the
  VolumeCoordinator. It maps to `main_volume` for IDLE, AirPlay, Bluetooth,
  and USB; for Spotify, `main_volume` stays pinned at 0 dB and
  the source slider carries `listening_level`. `listening_level=0` is special on
  every music source: Camilla also asserts `main_mute` and the calibrated
  volume floor (default −50 dB) so content mute means silent content
  rather than "very quiet."

## Assistant loudness matching

Assistant audio enters the same DSP path as music, so a fixed provider PCM
level would ignore how the user currently listens. One mixer compensates,
`rust/jasper-tts-protocol/src/mixer.rs`: `jasper-fanin` runs it before the DSP, and
outputd runs it after the DSP on the leader of a passive pair
([ADR-0526](adr/0526-one-assistant-mixer-serves-both-audio-daemons.md)). What follows
is the cross-process contract; the reference/held-content algorithm itself lives in
`rust/jasper-tts-protocol/src/loudness.rs` and is not restated here.

**What Python sends fan-in over `/run/jasper-fanin/tts.sock`:**

- `PREPARE_ASSISTANT` at wake-turn start, with `VOLUME_CONTEXT` embedded so the
  safety snapshot and the assistant identity are one atomic command. The
  context is absolute: canonical user dB, downstream Camilla dB, the quiet-room
  `tts_envelope(listening_level)` target, mute, and a `CLOCK_BOOTTIME`
  nanosecond stamp taken at snapshot acquisition and carried unchanged.
- A standalone `VOLUME_CONTEXT` for every later live volume or mute change.
  Mute is stricter: fan-in receives `muted=true` *before* the best-effort
  Camilla or source-slider write, so a wedged local controller cannot delay a
  speech stop.
- Un-gained 48 kHz stereo PCM per segment plus optional source-loudness profile
  metadata, paced to at most `_OUTPUTD_PACE_AHEAD_SEC` (1.2 s) ahead of
  realtime. That pacing is load-bearing: providers deliver faster than realtime
  (OpenAI Realtime, ~11 s of reply audio in ~4 s), and without it the surviving
  chunks play as garbled fast-forward audio.
- `SEGMENT_END`, which commits calibration for completed assistant speech only.

**What fan-in guarantees back:**

- The envelope target is a *speaker* target: fan-in subtracts downstream
  attenuation before computing gain, so Camilla cannot attenuate it twice.
  Reusing that `- downstream_db` algebra in outputd's post-DSP mix would
  double-compensate, which is why the passive bonded route
  (`JASPER_TTS_MIX_STAGE=post_dsp`, `MixStage::PostDsp`) treats `downstream_db`
  as zero. Outputd honors mute and live re-gain, and fails closed to silence
  when an atomic turn-start context is missing or rejected.
- Its TTS lane keeps a bounded pending queue (2 s) and drops audio commands
  arriving while it is full (`event=fanin.tts_command_dropped`) rather than blocking the socket
  reader, which would stall a barge-in `FLUSH_SYNC` behind queued audio.
- Hearing safety is peak-aware here: requested gain is capped so the profiled
  source peak stays under the assistant peak ceiling (default `-3 dBFS`), then
  floored. There is deliberately no fixed source-gain ceiling — the positive
  side is the dynamic peak cap — and a new segment's lower cap applies to every
  rendered frame immediately, even mid-ramp from a prior segment.
- Any muted rendered frame disqualifies a whole segment and `FLUSH_SYNC` clears
  the candidate: interrupted tails, cues and chirps never train the record.

**What Python owns alone** — provider source profiles, persisted in
`/var/lib/jasper/assistant_loudness_profiles.json`
(`JASPER_ASSISTANT_LOUDNESS_PROFILE_PATH` overrides). `/assistant/voice/`'s
**Save and Test** synthesizes one phrase, measures it silently and stores the
profile in one provider attempt; daemon-start seeding stays opt-in
(`JASPER_ASSISTANT_LOUDNESS_AUTO_SEED=1`). Live assistant PCM is measured
passively after real replies and merged into the same provider/model/voice
profile, finalized by `end_segment()` from the playout loop and again
idempotently by turn teardown, so a provider whose iterator only closes on
release (Gemini) still trains. Cue PCM sends a one-shot `source_profile` with
`segment_kind="cue"` and never trains a persisted profile. Profiles are
advisory: missing or malformed, fan-in falls back to conservative built-in
source loudness/peak values and still applies the peak cap and gain floor.

The loudness policy values (offset, -3 dBFS peak ceiling, fallback source
loudness, held-content TTL) are compiled defaults of
`AssistantLoudnessConfig` in `jasper-tts-protocol`, shared by both daemons; no
env key retunes them.

A cue, chirp or assistant segment arriving with no prepared wake-turn context
and no measurable content uses the default TTS envelope (-41 LUFS)
as its final quiet-room speaker target, keeping no-context feedback sounds on
the same profile and peak-cap path as live speech.

### Debugging assistant gain

Every assistant gain decision emits one structured journal line from the
active mix owner:

```
event=fanin.assistant_loudness kind=assistant provider=openai
  model=gpt-realtime-2 voice=verse reference=held_assistant
  calibrated=true confidence=0.82 baseline_lufs=-29.4 target_lufs=-27.9
  target_speaker_lufs=-39.5 envelope_offset_lu=1.2 source_lufs=-18.2
  source_peak_dbfs=-2.5 requested_gain_db=-9.7 peak_cap_gain_db=-0.5
  final_gain_db=-9.7 reason=target
```

`jasper-fanin` exposes the same decision fields under
`tts.assistant_loudness` in `/run/jasper-fanin/control.sock`, together with the
accepted volume context and stamp, held content/assistant values, the live
`envelope_offset_lu`, and `volume_context_rejected`. `/state.fanin`
embeds that STATUS block verbatim.

The clamp `final_gain_db = max(MIN_TTS_GAIN_DB, min(requested_gain_db,
peak_cap_gain_db))` has one owner, `decide_gain` in
`rust/jasper-tts-protocol/src/loudness.rs`, and its unit tests pin it; there
is no fixed ceiling, because the ceiling is the per-decision peak cap.
`jasper-doctor`'s fan-in row shows the decided gain and does not judge it. Read that
STATUS block first when debugging a loudness report: it names
whether a calibrated profile was used, which reference won (`live_content`,
`held_content`, `held_assistant`, `first_use_fallback`) and which clamp path
applied (`target`, `peak_cap`, `fallback_profile`, `gain_floor`).

## End-of-turn drain

TTS writes record bytes accepted by the output transport. They do not prove
DAC output or what a listener heard. `TtsPlayout` (`jasper/voice/tts_playout.py`)
estimates a drain deadline from accepted sample duration plus
`Config.tts_drain_tail_sec`
(`JASPER_TTS_DRAIN_TAIL_SEC`). `expected_drain_at()` returns that deadline;
`wait_drained()` waits for it. `play_responses()` and `idle_watchdog()` in
[`jasper/voice/turn_playback.py`](../jasper/voice/turn_playback.py) share that
one anchor to end a turn: the consumer awaits `wait_drained()` after its final
write while the watchdog polls `expected_drain_at()` cooperatively, so
whichever observes "drained" first completes the turn. The watchdog's separate
no-response and stalled-response reaper is `Config.idle_timeout_sec`
(`JASPER_IDLE_TIMEOUT_SEC`), measured from the turn's last activity.

On interruption, `flush()` sends `FLUSH_SYNC` and resets the drain clock
only after a valid acknowledgement. A missing or invalid acknowledgement
leaves the clock intact. Provider truncation uses the acknowledgement's
per-item ledger: assistant `drained_frames` are summed by `provider_item_id`
and converted at 48 kHz. Completed items can be absent; a turn-wide maximum
is not a substitute for an item's boundary.

Fan-in's ledger counts mix commits; outputd estimates drain. Both are
software evidence. Acoustic completion needs a microphone measurement.
The voice daemon's `drain wait` log measures its turn-close delay from the
last server activity, not acoustic latency.

## Operational notes

**Test the music chain** (volume-controlled): `aplay -D correction_substream
file.wav`. It goes through CamillaDSP, so `main_volume` applies. The product's
own measurement spawns resolve the same device through
`jasper.audio_measurement.stimulus.playback_lane.correction_play_device`.

**Test the TTS chain**: use `jasper-voice`/cue playback or the canonical
local TTS socket, `/run/jasper-fanin/tts.sock`.

On Apple-dongle installs, the dongle `Headphone` control is pinned at 100%
at boot by `jasper-dac-init` and on every replug by the udev rule
`deploy/udev/99-jasper-apple-dongle.rules`, and checked by `jasper-doctor`.
`jasper-audio-hardware-reconcile` runs at install/boot and from udev when a
sound card is added, changed or removed, so DAC changes converge without a
deploy-only scan, and `outputd_dac` follows the detected single-device final-output card. The same pass writes
`/run/jasper-output-hardware/output_hardware.json`, the observed state `/state`
exposes as `audio.output_hardware` and `GET /sound/output-topology` returns
beside the saved layout. JTS drives one final-output device: with two Apple
dongles attached the state is `partial`, it names both cards, and outputd parks
until one is removed
([ADR-0500](adr/0500-the-owner-rulings-of-2026-12-20.md)).

**Adding a DAC**: add one `DacProfile` row to `jasper/output/dac.py`.
That module owns detection (ALSA card label, HAT EEPROM product, or the
wizard's I2S HAT toggle), each row's `final_edge_format` and `latency_floor`,
and the lookup functions the wizard, classifier and boot-config writer resolve
rows through — so a new row needs no change outside it (ADR-0234). Its row
comments are the registry's own documentation; read them there. A USB DAC
that no row claims plays as the `generic_usb_stereo` row when it is the only
one attached: stereo S16_LE at 48 kHz, no mixer pins, no active crossover.

## AEC bridge implications

The bridge receives outputd's speaker monitor over localhost UDP, and that
is its only reference source. There is no pre-DSP ALSA reference: the
summed fan-in output reaches CamillaDSP over Ring A, which no diagnostic
tap reads.

- The bridge consumes outputd's 48 kHz stereo speaker monitor over UDP.
  That reference includes renderer/content, TTS/cues, fan-in ducking/gain, CamillaDSP filters/crossover/protection, and outputd sink
  selection. It is the final software/electrical reference; no software
  reference can include DAC, amp, driver, or room acoustics except through
  microphone observation.
- Chip AEC uses outputd's final speaker buffer as the XVF USB-IN reference,
  downsampled to the chip's 16 kHz playback contract. The profile and
  reconciler own activation. The bridge's UDP reference remains at
  outputd's 48 kHz graph rate. See the
  [microphone reference](../jasper/mics/README.md) for chip beam-plan support.
