# jasper-fanin

The JTS mixer. It captures one lane per music source (snd-aloop
substreams, plus the USB gadget directly), mixes in assistant speech and
cues, and publishes one stream for CamillaDSP into Ring A, the shared-memory
ring that is the only fan-in → CamillaDSP transport
([ADR-0100](../../docs/adr/0100-one-audio-transport.md)). It opens no ALSA
playback device. A box that the ring cannot serve parks; there is no fallback.
See [audio-paths.md](../../docs/audio-paths.md) for the whole path.

## Build

```sh
cd rust/jasper-fanin
cargo build --release
```

`rust/` is one Cargo workspace, so the binary lands at
`rust/target/release/jasper-fanin`. A deploy builds it on the Pi and installs
it as `/opt/jasper/bin/jasper-fanin`.

The build needs the ALSA headers (`libasound2-dev` on Debian).

## Test

```sh
cargo test
```

Unit tests that need no hardware. The systemd unit, the ALSA aliases and the
doctor checks are tested by pytest: `tests/fanin/` and
`tests/cli/test_doctor_audio_runtime_*.py`.

## Control

`/run/jasper-fanin/control.sock` takes `STATUS`, `SELECT <label>` and `NONE`.
jasper-mux sends the lane commands; fan-in only gates lanes and owns no source
or volume policy. The mixer starts in `NONE`. Mux opens a lane after it has
prepared the volume.

## Run manually (for local dev)

```sh
# systemd removes this folder when the unit stops.
sudo mkdir -p /run/jasper-fanin
cargo run --release

# With debug logging:
JASPER_FANIN_LOG_LEVEL=debug cargo run --release
```
