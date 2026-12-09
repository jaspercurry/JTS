# Third-party Licenses and Notices

This is the JTS attribution inventory. It covers third-party code,
generated assets, model/data files, firmware, and install-time
components that are checked into this repo, hosted by JTS, or
downloaded by JTS scripts.

Verified on 2026-12-09 against each row's upstream licence file, model
card, or vendor licence page. A row that says "not verified" names why.

This is not a full SBOM. JTS ships source only and the installer builds
on the Pi (ADR-0348); package-manager transitive dependencies need an
automated inventory before anyone redistributes a binary or Pi image.
Trademark notes below are naming notes, not legal advice.

## In-repo and JTS-hosted Assets

| Component | Files/artifacts | Upstream | License/status | Notes/action |
|---|---|---|---|---|
| PipeWire `spa_dll` clock-tracking math | `rust/jasper-clock/src/lib.rs`; preserved notice in `LICENSES/PipeWire-spa-dll-MIT.txt` | <https://gitlab.freedesktop.org/pipewire/pipewire/-/blob/fd60e04525f3a04d90bf50085222e0cc9139b4a4/spa/include/spa/utils/dll.h> (checked through the GitHub mirror at the same commit) | MIT, copyright © 2019 Wim Taymans (SPDX header of `dll.h` at commit `fd60e04525f3a04d90bf50085222e0cc9139b4a4`). | JTS ports the small `spa_dll` control law into Rust; it does not bundle or link PipeWire. Keep the MIT notice with any binary that contains `jasper-fanin` or `jasper-outputd`. |
| XVF3800 host-control implementation | `jasper/xvf/xvf_host.py` | JTS, written from XMOS-published XVF3800 control-command documentation | Apache-2.0 (JTS project license) | Implements only the commands JTS needs. Do not vendor the ReSpeaker Python demo helper: its repository has no licence file. |
| `usb_turntable` controller | `jasper/turntable/vendor/` (checked in; commit pinned in `UPSTREAM.json`) | <https://github.com/jaspercurry/USB-Turntable> | Apache-2.0 (the vendored `LICENSE` and `NOTICE.md`) | Same author as JTS. Only the Python controller is vendored; the vendor's Windows demo that `NOTICE.md` names has no redistribution licence and is not in this repo. |
| NYC MTA subway station data | `jasper/data/mta_stations.csv` (checked in), refreshed by `scripts/refresh-mta-stations.sh` | <https://data.ny.gov/Transportation/Subway-Stations/39hk-dx4f>; terms: OPEN-NY Terms of Use (<https://data.ny.gov/download/77gx-ii52/application/pdf>) | OPEN-NY Terms of Use: non-exclusive, revocable licence; no attribution, share-alike, or pre-approval duty; commercial re-use not prohibited. Dataset attribution field: Metropolitan Transportation Authority. | The MTA logo and name are trademarks; do not use them as branding. |
| Figtree web font | `deploy/assets/fonts/figtree-*.woff2`, `deploy/assets/fonts/OFL-Figtree.txt` (checked in) | <https://github.com/erikdkennedy/figtree> | SIL Open Font License 1.1 | Redistribution allowed with the OFL text (present). Vendored so `jts.local` does not call Google Fonts. |
| Outfit web font | `deploy/assets/fonts/outfit-*.woff2`, `deploy/assets/fonts/OFL-Outfit.txt` (checked in) | <https://github.com/Outfitio/Outfit-Fonts> | SIL Open Font License 1.1 | Redistribution allowed with the OFL text (present). |
| cuelume earcon recipes | `jasper/voice/earcons.py` (sound designs only); MIT text at `jasper/voice/CUELUME_LICENSE` | <https://github.com/Danilaa1/cuelume> | MIT, copyright (c) 2026 Daniel Belyi | JTS reimplemented the "chime"/"sparkle" designs in Python; the Python is JTS's own. All cue audio is synthesized at runtime; no sound files are shipped. |
| DTLN-aec converted ONNX models (being removed) | JTS release `dtln-models-v1`, fetched by `deploy/lib/install/model-staging.sh` through `jasper/aec_engines/dtln_models.py`; notice in `jasper/aec_engines/DTLN_LICENSE` | <https://github.com/breizhn/DTLN-aec> | MIT, copyright 2020 Nils L. Westhausen | JTS redistributes the converted models on its GitHub release with the MIT text attached. Keep `DTLN_LICENSE` with any copy. |
| WebRTC AEC3 source mirror (being removed) | `jasper_aec3/` wrapper (Apache-2.0); source archive mirrored on the JTS `build-deps-v1` release; notices in `LICENSES/WebRTC-AEC3-v2.1-NOTICES.txt` | <https://gitlab.freedesktop.org/pulseaudio/webrtc-audio-processing> (commit `846fe90a289f58b7c9303a635142aa2c7caa93e5`) | BSD-3-Clause plus bundled permissive notices and the WebRTC patent grant, per the checked-in notice bundle. Not re-verified: gitlab.freedesktop.org refuses automated fetches. | The mirror is source redistribution by JTS; the byte-exact archive keeps its own notice files. |

### Vendored Web Font Provenance

Fetched from the Google Fonts CSS API URL used by the static design
reference:
<https://fonts.googleapis.com/css2?family=Figtree:wght@400;500;600&family=Outfit:wght@500;600;700&display=swap>.

Google Fonts serves these families as variable WOFF2 subsets; each
checked-in subset covers all requested weights for that family and
script range. The local files below match the listed
`fonts.gstatic.com` sources byte for byte.

| Local file | Source URL | SHA-256 |
|---|---|---|
| `deploy/assets/fonts/figtree-latin-ext.woff2` | <https://fonts.gstatic.com/s/figtree/v9/_Xms-HUzqDCFdgfMm4q9DaRvziissg.woff2> | `f153aa07c1b16fbb12391c2512860c97819a0a9fd014f338b2b3f12496479d13` |
| `deploy/assets/fonts/figtree-latin.woff2` | <https://fonts.gstatic.com/s/figtree/v9/_Xms-HUzqDCFdgfMm4S9DaRvzig.woff2> | `8330490a01c60c196eae00b823de8102275aaa5862e7b76a7af21b8745338928` |
| `deploy/assets/fonts/outfit-latin-ext.woff2` | <https://fonts.gstatic.com/s/outfit/v15/QGYvz_MVcBeNP4NJuktqUYLkn8BJ.woff2> | `9e38b3f1575daba3435ef09d33a202585ed5bd204bd0a8c744955c750c2b9091` |
| `deploy/assets/fonts/outfit-latin.woff2` | <https://fonts.gstatic.com/s/outfit/v15/QGYvz_MVcBeNP4NJtEtqUYLknw.woff2> | `92684e4acde79ef07758cd09380b7e01e9824d8b061eddeda046f78c166d7b12` |

## Wake-word, Voice, and Firmware Downloads

None of these files is checked into this repo. The installer or a
JTS tool downloads each one from its upstream onto the speaker.

| Component | Where JTS uses it | Upstream | License/status | Notes/action |
|---|---|---|---|---|
| Jarvis wake model (default) | `jarvis_v2.onnx` to `/var/lib/jasper/wake/`; registry entry `jarvis_v2` in `jasper/service_state/wake_models.py`; fetched by `stage_wake_models` in `deploy/lib/install/model-staging.sh` | <https://github.com/fwartner/home-assistant-wakewords-collection/tree/8bcd2f20bb7b76c351b2eff871fa1ce873fe9be2/en/jarvis> | MIT, copyright (c) 2023 Florian Wartner (repository `LICENSE`). Training data not verified: the model card lists openWakeWord training-notebook settings but names no dataset, and that notebook's negative-feature set is CC BY-NC-SA 4.0. | Commercial use and redistribution allowed by the MIT grant; keep the MIT notice with any copy. "Jarvis" is the name of a film character (J.A.R.V.I.S.). |
| openWakeWord stock wake models | `hey_jarvis` (also the compiled-in fallback when no wake model is set, staged fail-fast), `alexa`, `hey_mycroft`, `hey_rhasspy`, `timer`, `weather`: v0.5.1 release `.onnx` assets listed in `OPENWAKEWORD_ASSETS`, fetched by `stage_openwakeword_assets` in `deploy/lib/install/model-staging.sh` | <https://github.com/dscripka/openWakeWord> (README "License" section) | CC BY-NC-SA 4.0: the upstream README puts all of its pre-trained models under this licence because of training data with unknown or restrictive licensing. | **Non-commercial use only.** Redistribution must keep attribution and the same licence. "Alexa" is an Amazon trademark; "Mycroft" is the name of Mycroft AI's assistant. |
| openWakeWord feature models | `melspectrogram.onnx`, `embedding_model.onnx` (v0.5.1 release assets, staged as required; every wake model above runs on them) | <https://github.com/dscripka/openWakeWord> | Not verified: upstream says the embedding backbone is Google's Apache-2.0 TFHub speech-embedding module, re-implemented by openWakeWord, but does not say whether these released files fall under its Apache-2.0 code licence or its CC BY-NC-SA 4.0 model licence. | Treat as CC BY-NC-SA 4.0 until upstream says otherwise. |
| Silero VAD | `silero_vad.onnx` (openWakeWord v0.5.1 release copy, staged as required; used by `jasper/service_state/vad.py`) | <https://github.com/snakers4/silero-vad> | MIT, copyright (c) 2020-present Silero Team | Commercial use and redistribution allowed; keep the MIT notice with any copy. |
| openWakeWord runtime | `openwakeword` Python package (`pyproject.toml`) | <https://github.com/dscripka/openWakeWord> | Apache-2.0 (code) | Covered by package metadata; listed here because its model licence differs. |
| ReSpeaker XVF3800 USB 6-channel firmware | `respeaker_xvf3800_usb_dfu_firmware_6chl_v2.0.8.bin`, downloaded on the speaker by `jasper-xvf-firmware-update` (`jasper/cli/xvf_firmware_update.py`; URL in `jasper/mics/xvf3800.py`) when the user asks for a firmware update | <https://github.com/respeaker/reSpeaker_XVF3800_USB_4MIC_ARRAY> | Not verified: the Seeed repository has no licence file. The firmware is built from XMOS `sw_xvf3800`; the XMOS VocalFusion XVF3800 licence (<https://www.xmos.com/?p=296939>) forbids standalone distribution and limits use to XMOS devices. | Do not redistribute the blob; let the device download it from upstream. |
| ReSpeaker Flex USB 6-channel firmware | `respeaker_flex_usb_l16k6ch_v1.0.1.bin`, `respeaker_flex_usb_c16k6ch_v1.0.1.bin`, downloaded the same way | <https://github.com/respeaker/reSpeaker_Flex> | Not verified: same as the XVF3800 row (no licence file; XMOS VocalFusion terms). | Do not redistribute the blobs. |

## Installed and Build-time Components

These are not vendored in this repository, but JTS install flows
download, build, or link them. They need notices in any redistributed
Pi image or packaged binary that contains them.

| Component | Where JTS uses it | Upstream | License/status | Notes/action |
|---|---|---|---|---|
| Rust dependencies for first-party audio binaries | Exact target-active graphs in `rust/Cargo.lock` | crates.io packages named by the lockfile | Each package's license expression, as `cargo metadata --locked --filter-platform aarch64-unknown-linux-gnu` in `rust/` reports it | `deploy/install.sh` builds `jasper-fanin` and `jasper-outputd` on the Pi from this lockfile; JTS redistributes no binary. Before redistributing one, list the graph with that command and copy each crate's license and notice files. |
| Rust standard library / panic runtime / compiler-builtins | Statically incorporated by Debian's `rustc` into `jasper-fanin` and `jasper-outputd` | <https://packages.debian.org/trixie/rustc> | Debian rustc copyright inventory (`/usr/share/doc/rustc/copyright`) plus the Apache-2.0 text it references | Both files are on the Pi that builds the daemons; preserve them with any redistributed binary. |
| alsa-lib | `jasper-fanin`, `jasper-outputd`, and `libasound_module_pcm_jts_ring.so` dynamically link `libasound.so.2` (Debian `libasound2`) | <https://github.com/alsa-project/alsa-lib> | LGPL-2.1 | Linked dynamically; no build copies it. |
| pybind11 2.13.6 (being removed with AEC3) | Build dependency in `jasper_aec3/pyproject.toml`; headers compiled into the AEC3 bindings | <https://github.com/pybind/pybind11/tree/v2.13.6> | BSD-3-Clause, copyright 2016 Wenzel Jakob; text in `LICENSES/pybind11-2.13.6-BSD-3-Clause.txt` | Keep the notice with a binary containing either binding. |
| Abseil C++ (being removed with AEC3) | Debian `libabsl` linked by the optional WebRTC v2 binding | <https://github.com/abseil/abseil-cpp> | Apache-2.0 | Debian package notices still apply to an image. |
| CamillaDSP v4.1.3 | `camilladsp` release binary, downloaded by `deploy/lib/install/dsp-runtime.sh` | <https://github.com/HEnquist/camilladsp> | GPL-3.0 | Run as a separate process. An image that ships the binary must ship its licence and offer its source. |
| CamillaGUI backend v4.1.0 | Release bundle downloaded by `deploy/lib/install/dsp-runtime.sh` | <https://github.com/HEnquist/camillagui-backend> | GPL-3.0 | Same duties as CamillaDSP for an image. |
| pycamilladsp | `camilladsp` Python package from a pinned upstream git archive (`pyproject.toml`) | <https://github.com/HEnquist/pycamilladsp> | GPL-3.0 | JTS (Apache-2.0) imports it. The source repo does not ship it; an image or bundle that ships both must meet GPL-3.0 for the combination. |
| raspotify / librespot | raspotify `.deb` downloaded by `deploy/lib/install/renderers.sh` for `/usr/bin/librespot` | <https://github.com/dtcooper/raspotify>, <https://github.com/librespot-org/librespot> | MIT (both) | Keep both MIT notices in an image. The `.deb` also carries the Rust crates librespot links. |
| shairport-sync | Source archive mirrored on the JTS `build-deps-v1` release, built by `deploy/lib/install/renderers.sh` | <https://github.com/mikebrady/shairport-sync> | MIT for Shairport Sync; bundled `alac`, `tinysvcmdns`, and `tinyhttp` files carry their own permissive licences (upstream `LICENSES` file) | The mirror is source redistribution by JTS; the byte-exact archive keeps the upstream notices. Linked OS libraries (OpenSSL, FFmpeg, and others) need their own notices in an image. |
| nqptp | Source archive mirrored on the JTS `build-deps-v1` release, built by `deploy/lib/install/renderers.sh` | <https://github.com/mikebrady/nqptp> | GPL-2.0 | The mirror is complete upstream source with its `LICENSE`. An image with the built binary must offer its source. |
| bluez-alsa | Debian `bluez-alsa-utils` package installed by `deploy/lib/install/deps.sh` | <https://github.com/arkq/bluez-alsa> | MIT | Debian package notices apply in an image. The Bluetooth agent is JTS's own `jasper-bluetooth-agent`. |

## Follow-up Checklist

- Resolve every "not verified" row before shipping that component in a
  redistributed image.
- Copy required MIT/BSD/Apache notices or full licence texts into a
  notice bundle before publishing binaries or images.
- Add an automated dependency inventory for Python, Rust, firmware, and
  OS-package transitive dependencies before publishing binary images.
- Keep this file listed in the [documentation index](docs/README.md) so future
  attribution fixes land in one canonical place.
