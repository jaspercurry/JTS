# JTS whole-codebase review and cleanup plan — 2026-12-25

Frozen at `2e47a58c5` on `main`. Eighteen read-only readers each covered one
area. A second agent then tried to refute each A and B finding against the
code. Live state is on [#6674](https://github.com/jaspercurry/JTS/issues/6674), not here.

The owner's goals: low resource use, a speaker that repairs itself, excellent
sound, easy speaker setup, driver linearization, room correction, a working
cardioid. A smaller codebase with no feature lost, nothing dead, nothing
double, no extra comments, no stale docs.

## Result

237 findings. 180 were confirmed (147 of them with a correction), 3 were
refuted, 9 were decided before, and 45 small ones got no second check. The
confirmed ones, with duplicates counted one time, are worth about 36,000
product lines and 32,000 test lines. These are estimates; no trial deletion
stands behind most of them.

| Goal | What the review found |
|---|---|
| Nothing dead | Unused names are almost gone (13 in 240,000 lines). What is left is larger: whole paths that have lost their producer. The largest is the staged startup anchor (TUNE3-01), which nothing can start since September. |
| Nothing double | Exact copies are rare (343 lines). The same fact is judged two to four times in the doctor, the ring header, the graph proof and the STATUS writers. |
| Self-repair | Three real holes: a refused wake with peering on leaves a speaker deaf (ROOMS-01), a cleanly stopped DSP stays down (RESIL-01), a killed microphone pass leaves the speaker deaf (RESIL-03). One false repair: a speaker reboots when only `sshd` is off (RESIL-02). |
| Sound | The driver limiter distorts every sample, not only peaks (SOUND-01). Banked curves are single FFT bins (MEAS-01). Bluetooth volume talks to an interface that does not exist (SOUND-02). Spotify is 5 to 8 dB quieter than the other sources (SOUND-03). |
| Low resource use | One open home page keeps two processes busy and spawns Python every 15 s (WEB-02, CTRL-06). The SSH probe writes to the SD card every 30 s (RES-01). |
| Setup and tuning | No code blocks the cardioid, but Save to speaker leaves it off (FLOWS-01), and the tool names the wrong next take (FLOWS-03). Cabinet sizes are locked behind microphone facts (FLOWS-06). No page can undo a tune (FLOWS-07). |
| Extra comments | 23 to 38 percent of Rust, deploy, voice and measurement text is comment. Some of it is false. |
| Speed of work | One pytest job makes each CI run 12 minutes (DEPLOY-03). |

## Order of work

1. **Wave 1: real bugs, the largest dead code, faster CI.** Sixteen lanes with
   separate file sets.
2. **Wave 2: simpler structure, low resource use, the cardioid setup flow.** It
   starts from the merged wave 1.
3. **Wave 3: web pattern, comments and docs.** Comment work comes last because
   it touches every file. Each comment-only change is proved by an equal syntax
   tree or token stream.

Each lane: one builder in its own worktree, one independent reviewer (two for
the non-negotiable tier), one fix round. Lanes land together as one proven
tree: one CI run, one lab-speaker deploy with readings before and after, one
merge. The limits in AGENTS.md hold in each lane.

Wave 1 and 2 touch the tuning engine before the first real tuning session. They
delete what has no producer and repair wrong results, with equal output shown
where output must stay equal. The package split (Track L of #6485) still waits
for that session.

## Decisions for the owner

The owner said yes to the first five on 2026-12-25
([ADR-0508](../adr/0508-the-owner-rulings-of-2026-12-25.md)). The others are open.

| ID | Question | Pick |
|---|---|---|
| AUDIOPY-01 | Build the fix of #6673 (the active lane arms on a DAC that the layout was not saved for)? | yes |
| CTRL-02 | Delete the audio-validation ladder, two operator commands that no gate reads (about 2,900 lines)? | yes |
| DOCS-03 | Delete `scripts/compare-readings.py` and `scripts/tense-grep.sh`, which only their tests call? | yes |
| SOUND-08 | Delete the Medium/Best conversion switch, which has no audible effect? | yes |
| DEPLOY-04 | Delete the laptop correction recorder (two scripts and their test) and `scripts/airplay-reset.sh`? | yes |
| AUDIOPY-05 | Fold the hand-typed USB latency route into Low/Medium/High? The household speaker uses that route (saved settings of 2026-09-29), so its latency must be measured before and after. | keep until that speaker can be measured |
| AUDIOPY-03 | Delete the lab override store and its command? The lab speaker has no stored override; the household speaker must be read first. | yes, after that read |
| SOUND-05 | Take Spotify off push volume, so that one stage sets the volume for all sources? It needs a trial with a phone. | trial first |
| VOICE-09 | Delete the long tool texts that no page and no model reads? ADR-0338 keeps them. | yes |

`no work` in the tables means parked, refuted or decided before.

## Findings

### TUNE1

| ID | Value | Tier | Product / test lines | Wave | Finding |
|---|---|---|---|---|---|
| TUNE1-01 | B | normal | -235 / -200 | 1 | Apply writes a candidate summary nobody reads, after the tune is live, and can fail there (includes L-2) |
| TUNE1-02 | B | normal | -30 / 10 | 2 | A branch take banks its impulses twice, once as 1.2 MB of JSON text |
| TUNE1-03 | B | strict | -185 / -275 | 2 | Three nested lifetimes hold one fader and one graph; TuningSession repeats the level window |
| TUNE1-04 | B | normal | -205 / -55 | 1 | About 210 lines of prescription contract prose never leave the process |
| TUNE1-05 | B | strict | -145 / -70 | 2 | Five prescription doors each write the same header reader and filter check |
| TUNE1-06 | B | normal | -115 / -200 | 1 | A second begin gate that can never refuse |
| TUNE1-07 | B | normal | -50 / -15 | 2 | Round readers parse every take, then open the same takes again |
| TUNE1-08 | B | normal | -110 / -70 | 2 | One prediction spread over three modules, with arms only tests reach |
| TUNE1-09 | A | normal | -496 / -173 | 1 | L-4: the incident fixture script is broken and would put a microphone serial back into a public file |
| TUNE1-10 | B | normal | -220 / -65 | 1 | The capture plan is validated ten lines after the only code that builds it |
| TUNE1-11 | B | normal | -105 / -150 | 2 | Multi-position measure loop and five playback stages that only tests use |
| TUNE1-12 | C | normal | -155 / -260 | 2 | A smoothed curve is computed only to ask if it is None; a module of unused constants (not second-checked) |
| TUNE1-13 | B | normal | 0 / 0 | no work | L-17: the package already falls into five groups; few edges block the split (decided before) |
| TUNE1-14 | C | normal | -75 / -20 | 2 | Two verdict types converted back and forth, and two forwarding layers of seams |

### TUNE2

| ID | Value | Tier | Product / test lines | Wave | Finding |
|---|---|---|---|---|---|
| TUNE2-01 | A | strict | -2050 / -3000 | = TUNE3-01 | Delete the staged all-muted startup anchor: nothing can make a first one |
| TUNE2-02 | B | strict | -500 / -350 | 1 | Delete the verifier arms for graph shapes that no emitter can make |
| TUNE2-03 | B | strict | 0 / 10 | 2 | Parse graphs with the C YAML loader the repo already has (compile plus proof 4 times faster) |
| TUNE2-04 | B | normal | -15 / 0 | 2 | An idle crossover page compiles and proves the tune again every 5 seconds |
| TUNE2-05 | B | strict | -250 / -250 | 2 | The driver declaration computes and stores facts nobody reads |
| TUNE2-06 | B | normal | -290 / -260 | 2 | The render bench still carries the deleted linear bench |
| TUNE2-07 | B | strict | -250 / -40 | 1 | Delete emit_active_speaker_startup_config, which only tests call (L-5 confirmed) |
| TUNE2-08 | B | strict | -165 / -100 | = TUNE3-04 | Delete the bundled preset fallback (another speaker's drivers) |
| TUNE2-09 | B | normal | -125 / -90 | = TUNE1-01 | L-2 is dead data, not lost data: delete the pin, mic-tier and octave summary keys |
| TUNE2-10 | B | strict | -200 / -40 | 2 | Build the graph as data and write text once; delete the hand-written YAML reader |
| TUNE2-11 | B | strict | -140 / -60 | 2 | The baseline proof checks the same filters twice |
| TUNE2-12 | C | normal | -100 / -60 | 2 | The evidence store walks the whole tree and reads each file back three times per publish |
| TUNE2-13 | B | strict | -160 / -170 | 2 | delay_graph.py is 223 lines for one comparison with one caller |
| TUNE2-14 | C | strict | -85 / -20 | 2 | One snapshot reader and one bass rule in graph/bass_extension.py |

### TUNE3

| ID | Value | Tier | Product / test lines | Wave | Finding |
|---|---|---|---|---|---|
| TUNE3-01 | A | strict | -2800 / -3500 | 1 | Delete the staged startup-anchor chain: it has no producer |
| TUNE3-02 | A | normal | 6 / 15 | 1 | A round cut by power loss while banking can never be banked again |
| TUNE3-03 | B | normal | -330 / -1250 | 1 | The flat-spec grade is computed and tested, but nothing reads it |
| TUNE3-04 | B | strict | -200 / -150 | 1 | Delete the unreachable fallback to a bundled preset for other drivers |
| TUNE3-05 | B | strict | -180 / -550 | 2 | Remove two-dongle (composite sink) code left in the flat graph |
| TUNE3-06 | B | normal | -350 / -200 | 1 | Delete the old environment-probe report; the doctor covers it |
| TUNE3-07 | B | normal | -165 / -200 | 1 | Every banked round writes index.md, and nothing reads it |
| TUNE3-08 | B | normal | -215 / -150 | 2 | Dead modules, a dead profile record and an always-true parameter |
| TUNE3-09 | C | normal | -65 / 0 | 2 | preset_binding builds gate checklists that every live caller discards |
| TUNE3-10 | C | normal | -25 / 20 | 2 | plan_run _run is one 436-line function with a hidden level state machine |
| TUNE3-11 | B | normal | -500 / 0 | 3 | Comments and docstrings are 16 percent of this area |
| TUNE3-12 | C | normal | -45 / 0 | 2 | linearization_fit writes one response expression 11 times (not second-checked) |
| TUNE3-13 | C | strict | -120 / 0 | 2 | Graph selector, convergence and admission repeat themselves (not second-checked) |
| TUNE3-14 | C | normal | -200 / -30 | 2 | Small copies of group rules and to_dict, and one unclear reason code (L-18) (not second-checked) |

### MEAS

| ID | Value | Tier | Product / test lines | Wave | Finding |
|---|---|---|---|---|---|
| MEAS-01 | A | normal | 35 / 35 | 1 | Banked take curves are single FFT bins, not band averages; the room and driver fits read them |
| MEAS-02 | A | normal | -15 / -10 | 1 | One fixed analysis FFT size: timing fit about 5 times faster, about 7 times less memory kept |
| MEAS-03 | B | strict | 2 / 8 | 1 | The test WAV truncates toward zero and so contains a false third harmonic |
| MEAS-04 | B | strict | -165 / -20 | 1 | Sweep gates inside a program have no composer since the null-confirm loop was deleted |
| MEAS-05 | B | normal | -115 / -230 | 1 | Phone-page frame balance, zero-run scan and three checks that can never run |
| MEAS-06 | C | strict | -95 / -130 | no work | The stereo graph preserves a room layer that nothing can write any more |
| MEAS-07 | C | normal | -25 / 0 | 1 | The drift estimate locates the same sweep pairs up to four times |
| MEAS-08 | B | normal | -650 / 0 | 3 | Prose is 23 % of the area and 44 % of model.py |
| MEAS-09 | C | normal | -45 / -55 | 2 | A cosmetic render id in the YAML header needs a regex to be ignored again (not second-checked) |
| MEAS-10 | C | normal | -45 / -25 | 2 | Options and fields of the distortion and VERIFY readers that no caller uses (not second-checked) |
| MEAS-11 | C | normal | -40 / 0 | 2 | The band power mean is written in several places although series_stats owns it (not second-checked) |
| MEAS-12 | C | normal | -45 / -20 | 2 | sound/profile.py copies all fields by hand and accepts second names for its keys (not second-checked) |
| MEAS-13 | C | normal | -45 / -15 | 2 | measurement_window repeats one exception tuple and carries a mode with one legal value (not second-checked) |

### FLOWS

| ID | Value | Tier | Product / test lines | Wave | Finding |
|---|---|---|---|---|---|
| FLOWS-01 | A | strict | 30 / 25 | 2 | Save to speaker leaves cardioid off, though it needs no microphone |
| FLOWS-02 | A | strict | -1900 / -1600 | = TUNE3-01 | Staged startup anchor: whole lifecycle has no writer since 2026-09-14 |
| FLOWS-03 | A | normal | 10 / 12 | 1 | status and apply send a cardioid speaker to the wrong take |
| FLOWS-04 | B | normal | 0 / 6 | 1 | The tool's own next call drops --side, so both cabinets play |
| FLOWS-05 | B | normal | -30 / 15 | 2 | The page's Reset fails on a corrupt layout file; only an SSH command recovers |
| FLOWS-06 | B | normal | 30 / 15 | 2 | Cabinet sizes are locked behind microphone facts and asked only after Save |
| FLOWS-07 | B | normal | 16 / 12 | 2 | No page can undo a tune |
| FLOWS-08 | C | normal | 0 / 12 | 2 | setup geometry set wipes every field you do not type again |
| FLOWS-09 | C | normal | -58 / 0 | 2 | The finish-commissioning wrapper computes facts nobody reads |
| FLOWS-10 | B | normal | -110 / -105 | 1 | Start over clears a file nobody writes and reports it to nobody |
| FLOWS-11 | C | normal | 3 / 2 | 2 | The measure page ends with no next step after a good round (not second-checked) |
| FLOWS-12 | C | normal | 6 / 4 | 2 | check is a step that save does again (not second-checked) |
| FLOWS-13 | C | normal | 4 / 6 | 2 | Driver spacing has no field, only a raw JSON box (not second-checked) |

### WEB

| ID | Value | Tier | Product / test lines | Wave | Finding |
|---|---|---|---|---|---|
| WEB-01 | A | normal | -25 / 20 | 1 | The Transit page silently deletes saved bus stops and Citi Bike stations |
| WEB-02 | A | normal | -8 / -20 | 2 | One open landing page keeps the web process awake and floods the journal |
| WEB-03 | A | strict | -45 / -8 | 1 | jasper-web keeps start-time copies of wizard files and shows cleared keys |
| WEB-04 | B | normal | -330 / -30 | 3 | The shared pattern: a route returns its answer and one wrapper writes it |
| WEB-05 | B | normal | -350 / -50 | 3 | Serve all pages from one server on one port, not 16 |
| WEB-06 | B | normal | 0 / -10 | 1 | The banner colour is guessed from words, so errors look neutral |
| WEB-07 | B | normal | -5 / 10 | 1 | Transit 'enter stop IDs manually' does nothing when a picker is shown |
| WEB-08 | B | normal | -220 / -230 | 2 | The Wake and System pages re-forward requests that control already checks |
| WEB-09 | C | normal | -75 / 0 | 3 | Every page rebuilds the same shell by hand |
| WEB-10 | C | normal | -55 / -25 | 2 | The EQ page asks the server for a graph it already drew, and carries dead page modes |
| WEB-11 | C | normal | -80 / 0 | 3 | Two hand-written POST dispatchers remain beside the route tables |
| WEB-12 | C | strict | -20 / 0 | 2 | The Spotify and Google account wizards are near copies |
| WEB-13 | C | normal | 0 / 5 | 2 | Listed Wi-Fi networks cannot be opened from a keyboard, and raw fetch hides errors |
| WEB-14 | C | normal | -115 / -45 | 3 | Dead CSS, a dead page parameter, a dead import and an old link route (not second-checked) |

### CTRL

| ID | Value | Tier | Product / test lines | Wave | Finding |
|---|---|---|---|---|---|
| CTRL-01 | A | strict | 4 / 6 | 1 | The supply-voltage check says ok when the read failed |
| CTRL-02 | A | normal | -2870 / -1460 | owner | Delete the audio-validation ladder: it gates nothing |
| CTRL-03 | B | strict | -245 / -230 | 2 | Delete the USB lane mute: SELECT already silences USB |
| CTRL-04 | B | normal | -200 / -200 | 2 | One crossed transport gives four doctor rows |
| CTRL-05 | B | strict | -280 / -270 | 2 | A second pairing change waits up to 60 seconds |
| CTRL-06 | B | normal | -190 / -170 | 2 | One open landing page fetches 60 KB every 5 s and spawns Python every 15 s |
| CTRL-07 | B | normal | -30 / -10 | 2 | No microphone shows as up to six warnings |
| CTRL-08 | B | normal | -500 / -450 | 2 | Eight doctor rows that cannot help |
| CTRL-09 | C | normal | -45 / -40 | 2 | The same row precondition is copied into 19 places |
| CTRL-10 | B | normal | -100 / -100 | 2 | USB gadget rows repeat each other |
| CTRL-11 | B | normal | -210 / -190 | 2 | /state carries blocks nobody reads and works out the active source a third time |
| CTRL-12 | C | normal | -50 / -40 | 2 | AirPlay 'is it playing' is asked twice, once by a fork |
| CTRL-13 | B | normal | -160 / -70 | 2 | The audio-health card repeats its tables and does its work twice |
| CTRL-14 | C | normal | -120 / -40 | 2 | One bad CamillaDSP config gives four to six red rows; stale /state text (not second-checked) |

### VOICE

| ID | Value | Tier | Product / test lines | Wave | Finding |
|---|---|---|---|---|---|
| VOICE-01 | A | normal | 0 / 20 | 1 | Google tools stop the whole voice event loop during token refresh |
| VOICE-02 | A | normal | 0 / 0 | 1 | Pure-Python loudness filter blocks the loop before every spoken cue |
| VOICE-03 | B | normal | 3 / 10 | 1 | One weather question sends 22 KB of JSON to the model |
| VOICE-04 | C | normal | -3 / 4 | 1 | OpenAI reasoning switch matches dated model names |
| VOICE-05 | B | normal | -300 / -280 | 2 | AEC bridge still has the shape of a software canceller |
| VOICE-06 | B | strict | -165 / -180 | 2 | Tuning spend ledger has readers everywhere and no writer |
| VOICE-07 | B | normal | -1100 / 0 | 3 | A quarter of the area is prose, and some of it is false |
| VOICE-08 | C | normal | -190 / -15 | 2 | session.py Protocols restate the provider base classes |
| VOICE-09 | B | normal | -430 / -40 | owner | Long tool texts reach neither the model nor the page (decided before) |
| VOICE-10 | B | normal | -105 / -220 | 1 | Second Home Assistant probe cache can never hit |
| VOICE-11 | C | normal | -60 / -60 | 2 | Usage writer wakes each second and republishes disk snapshots |
| VOICE-12 | C | normal | -90 / -60 | 2 | Wake rows still carry parameters for five microphone legs (not second-checked) |
| VOICE-13 | C | normal | -65 / 0 | 2 | Copies of the 'finish the work, then raise the cancel' loop (not second-checked) |
| VOICE-14 | C | normal | 0 / 0 | no work | The 0.8 s end-of-speech wait is the largest local delay (refuted) |

### AUDIOPY

| ID | Value | Tier | Product / test lines | Wave | Finding |
|---|---|---|---|---|---|
| AUDIOPY-01 | A | strict | 20 / 35 | owner | #6673 confirmed: the active lane arms on a DAC the layout was not saved for; the guard belongs in the shared decision |
| AUDIOPY-02 | A | strict | -2870 / -1330 | = CTRL-02 | Delete the audio-validation ladder (same item as CTRL-02; count it once) |
| AUDIOPY-03 | A | normal | -590 / -330 | owner | Delete jasper-audio-config and the lab override store |
| AUDIOPY-04 | B | normal | -215 / -145 | 1 | Delete the FIR latency gate: nothing in the repo writes a FIR filter |
| AUDIOPY-05 | B | normal | -260 / -250 | owner | USB latency has two owners: fold the hand-typed usb_low_latency_48k route into the Low/Medium/High choice |
| AUDIOPY-06 | B | normal | -225 / -330 | 2 | Delete the CamillaDSP stop and start around the USB-combo fan-in restart |
| AUDIOPY-07 | B | normal | -115 / -80 | 1 | USB volume bridge: read the range from ALSA, not from two amixer runs and five regexes |
| AUDIOPY-08 | B | normal | -135 / -85 | 1 | Two judges for one ring header: the doctor should use ring_flow_state |
| AUDIOPY-09 | B | normal | -1500 / 0 | 3 | Cut history, repeats and stale text: 9,030 of 39,693 lines are comments and docstrings |
| AUDIOPY-10 | C | normal | -95 / -25 | 2 | USB mic relay: one status payload, no v1 packets, no fields without a reader (not second-checked) |
| AUDIOPY-11 | C | normal | -65 / -60 | 2 | The coupling entry lock re-implements advisory_file_lock (not second-checked) |
| AUDIOPY-12 | C | strict | -75 / 0 | 2 | camilla/client.py repeats one 'read or None' block in ten reads and about five writes (not second-checked) |
| AUDIOPY-13 | C | normal | -45 / 0 | 2 | The runtime plan is built twice to resolve three numbers (not second-checked) |
| AUDIOPY-14 | C | normal | -40 / -85 | 2 | Small dead and weak bits: pairing_intent, no time limit on the connect after a pair, double reload, copied helpers (not second-checked) |

### ROOMS

| ID | Value | Tier | Product / test lines | Wave | Finding |
|---|---|---|---|---|---|
| ROOMS-01 | A | strict | 10 / 15 | 1 | With peering on, one refused turn or voice restart leaves the speaker deaf with no cue |
| ROOMS-02 | B | normal | 0 / 8 | 1 | GET /grouping compiles the tuning graph every 10 s and throws it away |
| ROOMS-03 | B | strict | -290 / -275 | = CTRL-05 | Delete the 60 s grouping kick scheduler; the kick helper already merges bursts |
| ROOMS-04 | B | normal | 12 / 40 | no work | The 'best speaker answers' ranking almost never runs; the first detector wins |
| ROOMS-05 | C | normal | -90 / 20 | no work | Split the 796-line reconcile.main() into about 12 named steps (decided before) |
| ROOMS-06 | B | normal | -235 / -65 | 1 | Delete the pair_lock verdict; it can never report a locked pair |
| ROOMS-07 | C | strict | -90 / 0 | no work | One build-and-prove and one swap-and-prove for active follower and active leader (decided before) |
| ROOMS-08 | C | normal | -30 / 0 | no work | The pair page backend repeats its left/right preamble three times (decided before) |
| ROOMS-09 | C | strict | 2 / 0 | 1 | Do not run the grouping reconcile on a speaker that never bonded |
| ROOMS-10 | C | normal | -45 / -15 | 2 | Drop the time-limit sums that only tests read |
| ROOMS-11 | C | normal | 15 / 12 | 2 | Show the household why a speaker did not join the pair |
| ROOMS-12 | C | normal | -75 / -45 | 2 | Root Wi-Fi repair parses a C header with eval to get three fixed numbers (not second-checked) |
| ROOMS-13 | C | normal | -107 / 0 | 2 | Peer calls and peering messages exist twice; peering off still runs a loop (not second-checked) |
| ROOMS-14 | C | normal | -163 / -24 | 3 | Tidy: stash forwarder, hand-made compares and parsers, wrong page names in errors (not second-checked) |

### RUST

| ID | Value | Tier | Product / test lines | Wave | Finding |
|---|---|---|---|---|---|
| RUST-01 | B | strict | 10 / 40 | 2 | USB resampler kernel: 35 to 40 dB more error than needed, and about twice the CPU |
| RUST-02 | B | normal | -150 / -50 | 2 | USB clock servo winds up without limit, and the L1 'warn' state is only that wind-up |
| RUST-03 | A | normal | -800 / -60 | 1 | STATUS JSON is written by hand, one comma at a time |
| RUST-04 | A | normal | -3300 / -900 | 3 | Comments are 28 percent of the Rust and C product code, and some are wrong |
| RUST-05 | B | normal | -330 / 0 | 1 | Two mechanisms carry the same loudness snapshot to STATUS |
| RUST-06 | B | normal | -190 / -60 | 2 | Log lines are written to stderr on the audio threads |
| RUST-07 | B | normal | -300 / -250 | 2 | Three output keys have only one legal value, and one has a wrong default |
| RUST-08 | C | strict | 10 / 0 | no work | Every ALSA read and write on the audio threads allocates memory (refuted) |
| RUST-09 | C | normal | -85 / -40 | 2 | Host-clock STATUS has fields that nobody reads, with code that only feeds them |
| RUST-10 | C | normal | 25 / 30 | no work | Echo-cancel reference folds treble into the voice band (refuted) |
| RUST-11 | B | normal | -210 / -150 | 2 | Shared crates carry an API with no product caller |
| RUST-12 | B | normal | -180 / -10 | 1 | Each live gauge is declared two or three times |
| RUST-13 | C | normal | -120 / 0 | 2 | outputd's core contains test transports (not second-checked) |
| RUST-14 | C | normal | -40 / 0 | 2 | Three almost equal arms retire the USB capture handle (not second-checked) |

### SOUND

| ID | Value | Tier | Product / test lines | Wave | Finding |
|---|---|---|---|---|---|
| SOUND-01 | A | strict | -18 / -30 | 1 | Active-speaker driver limiter distorts every sample, not only peaks |
| SOUND-02 | A | normal | -35 / -30 | 1 | Bluetooth volume is written to and read from a D-Bus interface that does not exist |
| SOUND-03 | A | normal | 0 / 0 | 1 | Spotify plays 5 to 8 dB quieter than AirPlay and USB at the same percent |
| SOUND-04 | C | normal | 4 / 25 | = RUST-01 | USB resampler does not blend between phase rows, 25 to 55 dB worse than its own table allows |
| SOUND-05 | B | strict | -550 / -400 | owner | One volume stage for all sources: take Spotify off push mode |
| SOUND-06 | C | normal | 35 / 25 | no work | Any unregistered USB DAC is fed undithered 16-bit audio after the digital volume (decided before) |
| SOUND-07 | B | normal | 10 / 15 | 1 | Microphone audio for OpenAI is upsampled with linear interpolation, called polyphase |
| SOUND-08 | B | normal | -430 / -290 | owner | The Medium/Best conversion switch has no audible effect and only covers two sources |
| SOUND-09 | C | normal | -55 / -45 | 2 | 16-bit sample helpers used only by tests, and Rust docs of a deleted path (not second-checked) |
| SOUND-10 | C | normal | -35 / 0 | 3 | Audio config comments that contradict the running path (not second-checked) |

### RESIL

| ID | Value | Tier | Product / test lines | Wave | Finding |
|---|---|---|---|---|---|
| RESIL-01 | B | strict | 20 / 30 | 1 | A cleanly stopped core audio unit is never started again |
| RESIL-02 | A | normal | 3 / 10 | = RES-01 | SystemSupervisor reboots a healthy speaker when only sshd is down |
| RESIL-03 | B | strict | 5 / 12 | 1 | A killed microphone reconcile leaves the speaker deaf with no cue |
| RESIL-04 | B | normal | 0 / 0 | 1 | Spotify Connect returns up to 10 minutes after the network does |
| RESIL-05 | B | normal | 10 / 20 | 1 | With no assistant set up, the full doctor shows 1 row instead of about 150 |
| RESIL-06 | C | normal | 0 / 0 | no work | The recovery ladder has never run on a real daemon (decided before) |
| RESIL-07 | C | normal | 6 / 0 | = RES-03 | 91 percent of an idle speaker's journal is recovery machinery noise (not second-checked) |
| RESIL-08 | C | normal | -7 / -8 | 2 | The time-sync.target gate on both web units waits for nothing (not second-checked) |
| RESIL-09 | C | strict | 1 / 0 | 1 | A killed installer switches all recovery off until a reboot (not second-checked) |
| RESIL-10 | C | normal | 1 / 0 | 1 | jasper-usb-hcd-recover reports a failure on every normal stop (not second-checked) |
| RESIL-11 | C | normal | -45 / 0 | 1 | Recovery prose from before ADR-0487 is now wrong (not second-checked) |

### RES

| ID | Value | Tier | Product / test lines | Wave | Finding |
|---|---|---|---|---|---|
| RES-01 | B | normal | -88 / -60 | 1 | The SSH liveness probe makes the SD card write every 30 s, for ever |
| RES-02 | A | normal | 3 / 5 | 1 | The wake-word library reports usage data to Microsoft by default; nobody turned it off |
| RES-03 | B | normal | 4 / 0 | 1 | Each timer run logs three lines about itself: 3,648 lines a day |
| RES-04 | B | normal | -38 / -4 | 1 | Two heartbeat log lines that nobody reads |
| RES-05 | A | normal | -245 / -280 | 2 | Fold the USB volume daemon into jasper-mux; end the 5-second POST loop |
| RES-06 | B | strict | -35 / -20 | 2 | Four Google GETs load two libraries: 23 MB in voice, 103 MB on disk |
| RES-07 | B | normal | 9 / 12 | 1 | spotipy loads a Redis client into mux and voice, also when no account is linked |
| RES-08 | C | normal | 0 / 0 | no work | bt-agent is a root Python daemon for a rare pairing; run it inside jasper-input (decided before) |
| RES-09 | C | strict | 4 / 6 | 2 | The audio ring wait wakes four times per slot: 70 % of all wakeups on the box (not second-checked) |
| RES-10 | C | normal | 4 / 6 | 2 | identity.env is written again every 5 minutes with the same facts (not second-checked) |
| RES-11 | C | normal | 0 / 0 | 2 | The USB controller watcher maps the whole journal (not second-checked) |
| RES-12 | C | normal | 0 / 0 | 2 | 12.5 GB of measurement recordings with no limit (owner action, no code) (not second-checked) |

### DEPLOY

| ID | Value | Tier | Product / test lines | Wave | Finding |
|---|---|---|---|---|---|
| DEPLOY-01 | A | strict | -2300 / 0 | 3 | Comments are 38% of the deploy text, and some are wrong |
| DEPLOY-02 | A | strict | 45 / 50 | 2 | A small board is silent for the whole install, even when nothing is built |
| DEPLOY-03 | A | normal | 15 / 2 | 1 | CI waits 12 minutes for one pytest job |
| DEPLOY-04 | A | normal | -1005 / -108 | 1 | Laptop scripts for flows that are gone |
| DEPLOY-05 | B | normal | -50 / -20 | 2 | The deploy script does the installer's restarts again |
| DEPLOY-06 | B | strict | 12 / 25 | 2 | A new version pin never reaches an installed speaker |
| DEPLOY-07 | B | normal | -120 / -90 | 1 | CI parts that never help: fast-landing lane, second link check, tripled result loop |
| DEPLOY-08 | B | strict | -200 / -50 | 2 | Unit files are placed by two installers and eleven helpers; core units sit outside the rollback |
| DEPLOY-09 | B | normal | -200 / -20 | 2 | jasper-apply-airplay-mode uses 673 lines to fill two template values |
| DEPLOY-10 | B | strict | -170 / 0 | 2 | ring-platform.sh uses 358 lines for one build and four files |
| DEPLOY-11 | B | strict | -110 / 10 | 2 | service-users.sh is a table written as prose |
| DEPLOY-12 | C | strict | -55 / -40 | 2 | One RAM rule is read in seven places, with build knobs nobody sets |
| DEPLOY-13 | C | normal | -65 / 0 | 2 | deploy-to-pi.sh writes its failure ending about ten times |
| DEPLOY-14 | B | strict | -135 / -150 | 2 | Two Camilla start guards are one script |

### DOCS

| ID | Value | Tier | Product / test lines | Wave | Finding |
|---|---|---|---|---|---|
| DOCS-01 | B | normal | -110 / -190 | 2 | .env.example freezes code defaults into /etc/jasper/jasper.env |
| DOCS-02 | B | normal | -1500 / 0 | 3 | Comment diet: remove history and narration, worst files first |
| DOCS-03 | A | normal | -1700 / -925 | owner | Laptop tools that only their own tests call (owner call) |
| DOCS-04 | B | normal | -130 / 0 | 3 | multi-user-spotify.md: false log lines and history |
| DOCS-05 | B | normal | -280 / 0 | 3 | Cut the deep-audit playbook to rules, phases, output |
| DOCS-06 | C | normal | -75 / 0 | 3 | Tuning design docs keep unused math and history |
| DOCS-07 | C | normal | -45 / -4 | 2 | Delete env keys nothing writes, tests or documents |
| DOCS-08 | C | normal | -130 / 0 | 3 | extensibility.md: remove the unbuilt contract and research prose (not second-checked) |
| DOCS-09 | C | normal | -120 / 0 | 3 | testing-tooling.md: drop the test-pattern catalogue (not second-checked) |
| DOCS-10 | C | normal | -70 / 0 | 3 | CONTRIBUTING.md: wrong count and a rule against AGENTS.md (not second-checked) |
| DOCS-11 | C | strict | 0 / 0 | 2 | Streambox install copies 3.1 MB of docs nothing reads (not second-checked) |
| DOCS-12 | C | normal | -20 / 0 | 3 | PLAN.md still plans finished cutover work (not second-checked) |

### TEST1

| ID | Value | Tier | Product / test lines | Wave | Finding |
|---|---|---|---|---|---|
| TEST1-01 | A | normal | 0 / -6000 | 2 | Rewrite the top door-test files as whole-result tables, each gated by a full mutant comparison |
| TEST1-02 | A | normal | 0 / -1464 | 1 | Land the measured rewrite of test_multiroom_reconcile.py (3,090 to 1,626 lines) |
| TEST1-03 | A | normal | 0 / -1195 | = TUNE3-03 | Land the measured rewrite of the flat-spec evaluator tests (1,411 to 216 lines) |
| TEST1-04 | A | normal | 0 / -1126 | 1 | Land the measured rewrite of test_web_bluetooth_setup.py (2,155 to 1,029 lines) |
| TEST1-05 | A | normal | 0 / -1110 | 1 | Delete tree lints that guard only test code or words, with their own scanners and self-tests |
| TEST1-06 | B | normal | -506 / -699 | = DOCS-03 | Delete the unused compare-readings laptop tool and its tests |
| TEST1-07 | C | normal | 0 / -600 | 2 | Shrink the 6,254-line program_analysis test only after a full mutant run |
| TEST1-08 | B | strict | 0 / -350 | 2 | Turn the hearing-path tamper tests into rows of the table that already exists |
| TEST1-09 | B | normal | 20 / 10 | no work | Active-leader status says 'working' when the bond failed and the box plays solo |
| TEST1-10 | C | normal | 0 / -250 | 2 | Widen the horn-fit family table and drop its one-field copies |
| TEST1-11 | B | normal | 0 / -600 | 2 | Fold the two big shell-shim reconciler test files into whole-effect rows |
| TEST1-12 | B | normal | 0 / -265 | 1 | Delete tests that prove an old thing is gone or an old graph still passes |
| TEST1-13 | C | normal | 0 / 3 | 2 | Remove real waits from three tests; one patches the wrong constant (not second-checked) |

### TEST2

| ID | Value | Tier | Product / test lines | Wave | Finding |
|---|---|---|---|---|---|
| TEST2-01 | B | strict | -65 / -60 | 2 | The DSP writer lock asks 'am I in pytest?'; 14 call sites pass a folder that production ignores |
| TEST2-02 | A | normal | 0 / -558 | 1 | test_restart_broker tests its own retry helper; remove the thread that caused the flake |
| TEST2-03 | B | normal | 0 / -400 | 2 | One builder for the saved layouts typed by hand 43 times in 24 test files |
| TEST2-04 | B | normal | 0 / -426 | 1 | accessories_bridge: nine device tests each declare the same fake device again |
| TEST2-05 | B | normal | 0 / -405 | 1 | turntable: 13 retry tests differ only in command, reply and error type |
| TEST2-06 | C | normal | 0 / 0 | no work | History text in comments of the largest test files (decided before) |
| TEST2-07 | B | normal | 0 / -175 | 1 | wifi_guardian_script: the same self-tested retry pattern, for a bash start |
| TEST2-08 | C | normal | 0 / -155 | 1 | openai_session: every test opens its connection by hand |
| TEST2-09 | C | normal | -1 / -115 | 2 | Tests that pin how old tuning state is dropped, and the one line that does it |
| TEST2-10 | C | normal | 0 / -107 | 1 | aec_init tests a slow outputd that no longer exists, for 5.5 seconds |
| TEST2-11 | C | normal | 0 / -95 | 1 | usbgadget_script: 18 tests that are rows of two tables; two are exact repeats |
| TEST2-12 | C | normal | -4 / 0 | 2 | multiroom and bluetooth test files: use the TEST1 drafts; one dead product branch (not second-checked) |
| TEST2-13 | C | normal | 0 / -73 | 2 | A test for a measurement program shape that no code makes any more (not second-checked) |