# JTS — the Jasper Tech Speaker

JTS is the **J**asper **T**ech **S**peaker — the debut build from the
[Jasper Tech](https://www.youtube.com/@Jasper_Tech) YouTube channel.

A voice-controlled smart speaker on a Raspberry Pi running Raspberry Pi OS
Lite (Trixie, 64-bit), with [CamillaDSP](https://github.com/HEnquist/camilladsp)
for audio. It is a music streamer that is also a voice assistant. The voice
assistant uses one real-time speech-to-speech API that you choose:
Gemini Live, OpenAI Realtime, OpenAI Live or xAI Grok Voice Agent
(`jasper/voice/catalog.py` owns the list). This is a personal hobby project,
not a product.

## Before you install

- **No login, plain HTTP.** The management pages and the control API have no
  password. Any device on your network can read them and control the speaker.
  Put it only on a network you trust. See [SECURITY.md](SECURITY.md).
- **Your voice goes to the cloud.** The microphone audio of the voice session,
  plus about half a second from just before the wake word, goes to the
  provider you choose. The API key is yours, and the provider bills you.
- **Wake audio stays on the speaker.** Each wake word keeps about 6 seconds of
  microphone audio as a WAV file under `/var/lib/jasper/wake-events/`. This is
  always on; the oldest files go first when the total passes 128 MiB.
- [docs/privacy.md](docs/privacy.md) lists every outside service and every
  file kept on the speaker.

## Status

- Works: music from AirPlay 2, Spotify Connect, Bluetooth and USB audio from
  a computer; a wake word and a voice assistant; web setup pages.
- Echo cancel works only on the XVF3800 board and firmware named under
  [Hardware](#hardware). Other microphones work with no echo cancel.
- A Raspberry Pi Zero 2 W installs as a `streambox`: music and DSP, with no
  local wake word or microphone.
- Only the `main` branch is supported. There are no releases with support.
- The speaker does not update itself. You deploy new code from a laptop.
- There is no uninstall. To remove JTS, re-flash the SD card.
- Problems: see the [quickstart failure ladder](docs/quickstart.md#failure-ladder)
  and [common failure modes](docs/bringup.md#common-failure-modes).

## Set one up

- **Using Claude Code?** Open this repo and say *"I want to set up a JTS
  speaker"*. Claude follows the [`/onboard-pi`](.claude/commands/onboard-pi.md)
  skill.
- **Prefer to read the steps?** [docs/quickstart.md](docs/quickstart.md) is
  the same flow for a person.
- **Optional setup and troubleshooting** (amplifier gain, Home Assistant,
  USB audio input, XVF firmware notes): [docs/bringup.md](docs/bringup.md).

The setup docs use the hostname `jts`, so the speaker is `jts.local` on your
network. If you choose another hostname, use `<hostname>.local` instead.

---

## Hardware

| Part | What works |
|---|---|
| Computer | Raspberry Pi 5, 2 GB recommended (1 GB fits). A Pi Zero 2 W runs the `streambox` profile only. |
| SD card | microSD, 32 GB or larger. |
| Microphone | Seeed ReSpeaker XVF3800 USB, legacy square/circular board, on 6-channel firmware: chip echo cancel. On 2-channel firmware, the ReSpeaker Flex boards, or any other microphone: works with no echo cancel. |
| Measurement microphone | miniDSP UMIK-2, on a USB port of the speaker. Optional: only tuning needs it. |
| Output DAC | Apple USB-C to 3.5 mm adapter, HiFiBerry DAC8x, HiFiBerry DAC8x Studio or InnoMaker HiFi AMP Pro. Any other USB stereo DAC runs as a generic DAC. Fit one DAC only: two Apple adapters do not work as one output, and the speaker is silent until you remove one. |
| Amplifier and speakers | Your choice. |

The DAC registry is `REGISTRY` in
[`jasper/output/dac.py`](jasper/output/dac.py); it owns the
list. To add a DAC, add one `DacProfile` row there.

The microphone registry is [`jasper/mics/xvf3800.py`](jasper/mics/xvf3800.py);
the [microphone reference](jasper/mics/README.md) owns which board and
firmware gets echo cancel. On the Pi,
`sudo /opt/jasper/.venv/bin/jasper-xvf-firmware-update` flashes the
6-channel firmware that the registry selects for the detected board.

Wake-word licences: the default "Jarvis" model is MIT. The other openWakeWord
models that the installer downloads are CC BY-NC-SA 4.0, so they are for
non-commercial use only. See [LICENSE-third-party.md](LICENSE-third-party.md).

---

## How it works

Music: each source (shairport-sync, librespot, bluealsa-aplay, USB audio)
feeds `jasper-fanin`, which mixes the selected source with the assistant's
voice. CamillaDSP applies volume and filters. `jasper-outputd` is the only
writer to the DAC. `jasper-mux` picks the source: the latest source to start
wins, unless you pin one source in manual mode.

Voice: there is one input path, chosen from the hardware alone
([ADR-0458](docs/adr/0458-there-is-one-audio-input-path.md)). On a 6-channel
XVF3800 with a validated beam plan, the chip cancels the echo and
`jasper-aec-bridge` sends its beam to `jasper-voice` over local UDP. Any
other microphone goes to `jasper-voice` directly, with no echo cancel.
`jasper-voice` runs openWakeWord and Silero VAD, opens the provider session,
and sends the reply audio back into `jasper-fanin`, so it gets the same DSP
as music.

The settings pages are one Python server behind nginx (`jasper-web`); `PAGES`
in `jasper/web/__main__.py` lists them
([docs/web-ia.md](docs/web-ia.md), section 6). The measurement pages run in
`jasper-correction-web`.

Read further:
[docs/audio-paths.md](docs/audio-paths.md) (the audio path),
[jasper/mics/README.md](jasper/mics/README.md) (microphones and echo cancel),
[docs/extensibility.md](docs/extensibility.md) (extension points).

---

## Repository layout

```
jasper/            Product Python: daemons, wizards, CLIs, tool packs
  mux.py              Renderer arbitration (latest-source-wins)
  local_sources/      Music-source lifecycle: registry, renderer and session state
  volume/             Speaker volume: percent-to-dB curve, persisted level, reconcile, handoff
  camilla/            CamillaDSP client, config apply and emit, fader owner, volume floor and ceiling
  measurement_window/ The measurement window, the control hold and the voice lease
  voice/              Wake loop (wake → LLM → tools → TTS), its Config, provider adapters,
                      cues/ (pre-rendered cues played when a wake would otherwise fail silently)
  tools/              LLM tool packs and the tool registry
  web/                Setup wizards (primitives in web/_common.py, shell in web/chrome.py)
  control/            jasper-control: /state, management and automation HTTP API, health
  cli/                jasper-doctor, jasper-aec-*, measurement and setup CLIs
  platform/           Shared I/O, paths, math, logs, systemd and IPC clients
  identity/           Speaker name, room, mDNS hostname, stable peer id
  net/                HTTP guardrails, mDNS/Avahi, Wi-Fi repair
  aec/                Input-path reconciler and the chip-AEC bridge
  chip_aec/           Chip-AEC alignment, policy, health and commission records
  route/              Audio runtime plan, route policy, ring readiness, latency mode, Snapcast rings
  fanin/              Python helpers for jasper-fanin: coupling, ring config, route health
  output/             DAC registry, HAT EEPROM, output topology, speaker layout
  audio_hardware/     Output probe, topology runtime and audio-hardware reconcilers
  multiroom/          Speaker grouping (bonds): leader, followers, snapcast config
  grouping/           Grouping facts: config reader, snapcast FIFO path, member config, effective role
  transit/            Transit providers: registry, subway, bus, bike-share, geocoding
  peering/            Multi-speaker wake arbitration: one speaker answers
  usbsink/            USB gadget (UAC2) audio source and mic relay helpers
  accessories/        HID accessory bridge: volume knobs and remotes to HTTP calls
  bluetooth/          Bluetooth adapter, scan, pair, connect and per-class handlers
  sound/              Preference-EQ: profile and settings
  bass_extension/     Dynamic bass extension DSP
  active_speaker/     The speaker tuning engine, one package for each step: declaration,
                        graph, plan, tune, takes, capture, crossover, drivers, bass,
                        rear, room, diagnosis, rounds, run
  audio_measurement/  The measurement kernel: stimulus, mic, response, geometry, charts, program_analysis
  mics/               Mic family profiles, input presence, mute persistence
  xvf/                XVF3800 USB vendor-control interface
  turntable/          USB turntable controller
  skills/             Agent Skills (jts-tuning)
  data/               Model pricing table, transit station list
rust/              jasper-fanin (mixer), jasper-outputd (final output owner),
                     and the shared crates: jasper-ring, jasper-pcm (format),
                     jasper-resampler, jasper-tts-protocol (the assistant mixer),
                     jasper-daemon, jasper-env
c/                 jts-ring-ioplug: ALSA shared-memory ring plugin
deploy/            install.sh + lib/install/, systemd units, nginx confs,
                     ALSA templates, web assets (app.css)
scripts/           Laptop-side operator tools (deploy, logs, diagnostics)
tests/             Hardware-free pytest suite, with the folders of jasper/ plus
                     install/, repo/ (guards of the repository) and js/;
                     voice_eval/ makes paid calls
docs/              Operator manuals, ADRs, designs
LICENSES/          Apache-2.0 plus vendored third-party license texts
.claude/           Repo-scoped Claude Code commands (onboard-pi, reviews)
.github/           Community files, CI, PR template, CODEOWNERS, dependabot
```

---

## Deploy and debug

From your laptop, after the first install:

```sh
bash scripts/deploy-to-pi.sh                      # the only deploy path
bash scripts/fetch-pi-logs.sh                     # pull journals to ./logs/
bash scripts/pi-run-diagnostic.sh -- <command>    # bounded Pi-side probe
bash scripts/tail-pi-logs.sh                      # live tail all units
```

On the speaker:

```sh
sudo /opt/jasper/.venv/bin/jasper-doctor --probe  # codified smoke tests
curl -s http://<hostname>.local:8780/state        # jasper-control's own posture
```

`http://<hostname>.local/system/` shows the deployed build.
[docs/README.md](docs/README.md) indexes the current references.
To change the code, read [.github/CONTRIBUTING.md](.github/CONTRIBUTING.md)
and [AGENTS.md](AGENTS.md).
