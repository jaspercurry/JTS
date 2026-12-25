# jasper-fanin

Renderer fan-in for JTS. Reads one snd-aloop capture substream per
renderer, plus the USB gadget's own capture PCM when the USB direct lane
is on (`JASPER_FANIN_USB_DIRECT=enabled`), sums them sample-wise, mixes
in the assistant's speech, and publishes one stream for CamillaDSP into
Ring A — the SPSC shared-memory ring that is the only fan-in → CamillaDSP
transport
([ADR-0100](../../docs/adr/0100-one-audio-transport.md)). No ALSA
playback device is opened. A box the ring cannot serve parks; there is
no fallback.

## Build

```sh
cd rust/jasper-fanin
cargo build --release
```

The release binary lands at `target/release/jasper-fanin`. JTS's
`install.sh` builds and copies it to `/opt/jasper/bin/jasper-fanin`
during deploy.

Build dependencies on Trixie: `libasound2-dev`, `rustc`, `cargo`.
Build takes ~3-5 minutes on a Pi 5.

## Test

```sh
cargo test
```

Hardware-free unit tests only. Integration tests (the systemd unit
shape, the asoundrc references, the doctor checks) live in the Python
pytest suite under `tests/test_fanin_*.py` and
`tests/test_doctor_audio_runtime_*.py`.

## Status

The daemon answers `STATUS` on `/run/jasper-fanin/control.sock` and
feeds the systemd watchdog. jasper-mux selects the source over the same
socket: `SELECT <label>` or `NONE` picks the lane that plays, and
`MUTE <label>` or `UNMUTE <label>` silences one lane while it still
captures. Fan-in only gates lanes and does not own source or volume
policy. The mixer starts in `NONE`; mux opens a renderer lane only after
its volume handoff is prepared.

## Run manually (for local dev)

```sh
cargo run --release

# With debug logging:
JASPER_FANIN_LOG_LEVEL=debug cargo run --release
```
