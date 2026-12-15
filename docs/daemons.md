# Daemons and units

This is a map of every unit JTS runs: who it is, who owns it, where it listens. The unit file owns each value; this page only points. If a value differs, the unit file wins.

## Long-running daemons

Class is the unit's restart class (see [Restart classes](#restart-classes)). Runs as `root` means the unit file has no `User=` line.

| Unit | Does | Code | Listens on | Runs as | Class |
|---|---|---|---|---|---|
| [`bt-agent.service`](../deploy/systemd/bt-agent.service) | Bluetooth no-code pairing agent | `jasper.bluetooth.no_code_agent` | see unit | root | `default` |
| [`jasper-aec-bridge.service`](../deploy/systemd/jasper-aec-bridge.service) | XVF mic beam to voice daemon (†) | `jasper.cli.aec_bridge` | none (sends UDP 9876) | root | `default`; own `StartLimitIntervalSec`, `StartLimitBurst` |
| [`jasper-bluetooth-web.service`](../deploy/systemd/jasper-bluetooth-web.service) | Bluetooth control page | `jasper.web.bluetooth_setup` | 127.0.0.1:8769 (socket) | jasper-web | `default` |
| [`jasper-camilla-crossover.service`](../deploy/systemd/jasper-camilla-crossover.service) | Second CamillaDSP, endpoint crossover | CamillaDSP (`/opt/camilladsp/camilladsp`) | 127.0.0.1:1235 | root | `default`; own `RestartSec`, `StartLimitIntervalSec`, `StartLimitBurst` |
| [`jasper-camilla.service`](../deploy/systemd/jasper-camilla.service) | Main CamillaDSP, always on | CamillaDSP (`/opt/camilladsp/camilladsp`) | 127.0.0.1:1234 | root | `default`; own `RestartSec`, `StartLimitIntervalSec`, `StartLimitBurst` |
| [`jasper-chat-web.service`](../deploy/systemd/jasper-chat-web.service) | Conversation history page | `jasper.web.chat_setup` | 127.0.0.1:8787 (socket) | jasper-web | `default` |
| [`jasper-control.service`](../deploy/systemd/jasper-control.service) | HTTP control API and restart broker | `jasper.control.server` | 0.0.0.0:8780 (code default); `/run/jasper-control/restart.sock` | jasper-control | `default` |
| [`jasper-correction-web.service`](../deploy/systemd/jasper-correction-web.service) | Room correction wizard | `jasper.web.correction_setup` | 127.0.0.1:8770 (socket) | jasper-web | `default` |
| [`jasper-fanin.service`](../deploy/systemd/jasper-fanin.service) | Sums renderer lanes into one music stream | Rust `rust/jasper-fanin` | `/run/jasper-fanin/control.sock`, `/run/jasper-fanin/tts.sock` | root | `core` |
| [`jasper-input.service`](../deploy/systemd/jasper-input.service) | HID buttons and accessory mics | `jasper.accessories.bridge` | see unit | jasper-input | `default` |
| [`jasper-mux.service`](../deploy/systemd/jasper-mux.service) | Picks the active audio source | `jasper.mux` | `/run/jasper-mux/control.sock` | jasper-mux | `default` |
| [`jasper-outputd.service`](../deploy/systemd/jasper-outputd.service) | Owns the final output device | Rust `rust/jasper-outputd` | `/run/jasper-outputd/control.sock` | root | `core` |
| [`jasper-snapclient.service`](../deploy/systemd/jasper-snapclient.service) | Snapcast client for multi-room | Snapcast `snapclient` | none | root | `default`; own `RestartSec` |
| [`jasper-snapserver.service`](../deploy/systemd/jasper-snapserver.service) | Snapcast server for multi-room | Snapcast `snapserver` | port 1704 stream, 1780 JSON-RPC (from code) | root | `default` |
| [`jasper-system-web.service`](../deploy/systemd/jasper-system-web.service) | System dashboard | `jasper.web.system_setup` | 127.0.0.1:8772 (socket) | jasper-web | `default` |
| [`jasper-usb-hcd-recover.service`](../deploy/systemd/jasper-usb-hcd-recover.service) | Rebinds a dead USB host controller | shell `deploy/bin/jasper-usb-hcd-recover` | see unit | root | `default` |
| [`jasper-usbmic.service`](../deploy/systemd/jasper-usbmic.service) | Sends the mic to a USB host (†) | `jasper.usbsink.mic_relay` | see unit | jasper-usbmic | `default` |
| [`jasper-usbnet-dhcp.service`](../deploy/systemd/jasper-usbnet-dhcp.service) | DHCP on the USB network | dnsmasq | see unit | root | `default` |
| [`jasper-usbsink-volume.service`](../deploy/systemd/jasper-usbsink-volume.service) | Watches USB host volume | `jasper.cli.usbsink_volume_main` | see unit | root | `default` |
| [`jasper-voice.service`](../deploy/systemd/jasper-voice.service) | Wake word, live LLM, tools (†) | `jasper.voice.daemon_main` | `/run/jasper/voice.sock`; UDP 9876 mic in | jasper-voice | `default` |
| [`jasper-web-streambox.service`](../deploy/systemd/jasper-web-streambox.service) | Setup wizards, streambox set (‡) | `jasper.web` | 127.0.0.1: 8765, 8767, 8768, 8773, 8775, 8777-8779, 8783-8786 (socket) | root | `default` |
| [`jasper-web.service`](../deploy/systemd/jasper-web.service) | Setup wizards, full speaker (‡) | `jasper.web` | 127.0.0.1: 8765, 8767, 8768, 8773-8775, 8777-8779, 8783-8786 (socket) | jasper-web | `default` |
| [`librespot.service`](../deploy/systemd/librespot.service) | Spotify Connect renderer | librespot (`/usr/bin/librespot`) | see unit | pi | `default` |
| [`nqptp.service`](../deploy/systemd/nqptp.service) | PTP clock for AirPlay 2 | nqptp (`/usr/local/bin/nqptp`) | see unit | root | `default` |
| [`shairport-sync.service`](../deploy/systemd/shairport-sync.service) | AirPlay 2 renderer | shairport-sync (`/usr/local/bin/shairport-sync`) | see unit | shairport-sync | `default` |

† Parked on a streambox: jasper-voice, jasper-aec-bridge, jasper-usbmic (and the oneshots jasper-aec-init and jasper-aec-reconcile). See `park_streambox_brain_units` in [`systemd-units.sh`](../deploy/lib/install/systemd-units.sh).
‡ A streambox runs jasper-web-streambox and its socket instead of jasper-web (no port 8774).

Web pages listen on loopback only. nginx (`:80`, [`nginx-jasper.conf`](../deploy/nginx-jasper.conf), [`nginx-jasper-streambox.conf`](../deploy/nginx-jasper-streambox.conf)) is the front door.

## Timers, paths, sockets and one-shot jobs

| Unit | Trigger | Does |
|---|---|---|
| [`jasper-accessory-reconcile.service`](../deploy/systemd/jasper-accessory-reconcile.service) | path unit below, and boot | Reconcile paired accessories |
| [`jasper-accessory-reconcile.path`](../deploy/systemd/jasper-accessory-reconcile.path) | file `/var/lib/jasper/accessory-reconcile.request` exists | Starts the accessory reconcile |
| [`jasper-aec-commission.service`](../deploy/systemd/jasper-aec-commission.service) | on demand | Re-measure chip-AEC alignment (audible) |
| [`jasper-aec-init.service`](../deploy/systemd/jasper-aec-init.service) | boot; `OnFailure=` aec-reconcile | Restore chip-AEC alignment, silent |
| [`jasper-aec-reconcile.service`](../deploy/systemd/jasper-aec-reconcile.service) | boot; udev, sound control add or remove | Reconcile mic and chip-AEC state |
| [`jasper-audio-hardware-reconcile.service`](../deploy/systemd/jasper-audio-hardware-reconcile.service) | boot; udev, sound control change | Reconcile the output DAC role |
| [`jasper-bootloop-guard.service`](../deploy/systemd/jasper-bootloop-guard.service) | boot | Disarm reboot-on-limit in a boot loop |
| [`jasper-dac-init.service`](../deploy/systemd/jasper-dac-init.service) | boot | Pin the DAC mixer controls |
| [`jasper-doctor-json.service`](../deploy/systemd/jasper-doctor-json.service) | on demand | Write doctor JSON for the dashboard |
| [`jasper-fanin-coupling-auto.service`](../deploy/systemd/jasper-fanin-coupling-auto.service) | boot | Converge fan-in ring coupling |
| [`jasper-grouping-reconcile-trailing.service`](../deploy/systemd/jasper-grouping-reconcile-trailing.service) | on demand | Delayed grouping reconcile after a burst |
| [`jasper-grouping-reconcile.service`](../deploy/systemd/jasper-grouping-reconcile.service) | boot | Reconcile multi-room grouping |
| [`jasper-identity-reconcile.service`](../deploy/systemd/jasper-identity-reconcile.service) | boot; timer below | Snapshot the mDNS identity |
| [`jasper-identity-reconcile.timer`](../deploy/systemd/jasper-identity-reconcile.timer) | 45 s after boot, then every 5 min | Starts the identity reconcile |
| [`jasper-recover.service`](../deploy/systemd/jasper-recover.service) | timer below | Start failed units again |
| [`jasper-recover.timer`](../deploy/systemd/jasper-recover.timer) | 5 min after boot, then every 3 min | Starts the recover sweep |
| [`jasper-recover@.service`](../deploy/systemd/jasper-recover@.service) | `OnFailure=` of jasper-camilla, jasper-voice, jasper-aec-bridge | Record the park; capture ALSA evidence (camilla) or play the park cue (voice, bridge) |
| [`jasper-source-intent-reconcile.service`](../deploy/systemd/jasper-source-intent-reconcile.service) | boot; udev, Bluetooth adapter add | Reconcile local-source intent |
| [`jasper-usb-network-plan.service`](../deploy/systemd/jasper-usb-network-plan.service) | boot | Gate the USB network address plan |
| [`jasper-usbgadget.service`](../deploy/systemd/jasper-usbgadget.service) | boot | Compose the USB gadget |
| [`jasper-usbmic-apply.service`](../deploy/systemd/jasper-usbmic-apply.service) | on demand | Apply the wanted USB mic shape |
| [`jasper-usbsink-name-index.service`](../deploy/systemd/jasper-usbsink-name-index.service) | on demand | Rebuild the USB gadget module index |
| [`jasper-usbsink.service`](../deploy/systemd/jasper-usbsink.service) | boot | USB audio input readiness marker |
| [`jasper-wifi-guardian.service`](../deploy/systemd/jasper-wifi-guardian.service) | boot | Recreate a lost Wi-Fi profile |
| [`jasper-wifi-recover.service`](../deploy/systemd/jasper-wifi-recover.service) | timer below | Recover Wi-Fi after a drop |
| [`jasper-wifi-recover.timer`](../deploy/systemd/jasper-wifi-recover.timer) | 2 min after boot, then every 3 min | Starts the Wi-Fi recover |
| [`jasper-wifi-scan-repair.service`](../deploy/systemd/jasper-wifi-scan-repair.service) | on demand | Repair Pi 5 Wi-Fi scan suppression |
| [`jasper-wiim-remote-ce.service`](../deploy/systemd/jasper-wiim-remote-ce.service) | on demand | Reserve BLE time for the WiiM remote mic |
| [`jasper-xvf-firmware-update.service`](../deploy/systemd/jasper-xvf-firmware-update.service) | on demand | Update XVF3800 mic firmware |
| [`jasper-bluetooth-web.socket`](../deploy/systemd/jasper-bluetooth-web.socket) | connect to 127.0.0.1:8769 | Starts jasper-bluetooth-web |
| [`jasper-chat-web.socket`](../deploy/systemd/jasper-chat-web.socket) | connect to 127.0.0.1:8787 | Starts jasper-chat-web |
| [`jasper-correction-web.socket`](../deploy/systemd/jasper-correction-web.socket) | connect to 127.0.0.1:8770 | Starts jasper-correction-web |
| [`jasper-system-web.socket`](../deploy/systemd/jasper-system-web.socket) | connect to 127.0.0.1:8772 | Starts jasper-system-web |
| [`jasper-web-streambox.socket`](../deploy/systemd/jasper-web-streambox.socket) | connect to a wizard port (12 ports) | Starts jasper-web-streambox |
| [`jasper-web.socket`](../deploy/systemd/jasper-web.socket) | connect to a wizard port (13 ports) | Starts jasper-web |

Two slices hold memory limits for the audio and mic paths: [`jts-audio.slice`](../deploy/systemd/jts-audio.slice) and [`jts-mic.slice`](../deploy/systemd/jts-mic.slice).
Drop-ins for third-party units live in `deploy/systemd/<unit>.d/`: `NetworkManager`, `bluealsa`, `bluealsa-aplay`, `bluetooth`, `nginx` and `ssh`.

## Restart classes

[ADR-0487](adr/0487-one-resiliency-protocol.md) sets two classes and [ADR-0492](adr/0492-the-default-restart-class-takes-the-values-the-units-use.md) the default class's values. A class fixes four values; `Restart=` (whether a clean exit is a fault) stays each unit's own. Only `core` reboots at a spent burst; every other unit ends `failed`, and `jasper-recover` starts it again every 3 minutes.

| Class | RestartSec | StartLimitIntervalSec | StartLimitBurst | StartLimitAction |
|---|---|---|---|---|
| `core` | 5 | 300 | 5 | reboot |
| `default` | 5 | 600 | 20 | none |

`default; own X` names the values a unit sets apart from its class; the reason sits beside the value in the unit file. librespot also backs off (`RestartSteps=`, `RestartMaxDelaySec=`), which is outside the class values. `tests/test_restart_classes.py` holds every unit with `Restart=` to this roster. Units not listed above that restart:

| Unit | Class |
|---|---|
| [`bluealsa.service`](../deploy/systemd/bluealsa.service.d/jts-restart.conf) | `default` |
| [`bluealsa-aplay.service`](../deploy/systemd/bluealsa-aplay.service.d/jts-restart.conf) | `default` |
| [`jasper-usbmic-apply.service`](../deploy/systemd/jasper-usbmic-apply.service) | `default`; own `RestartSec`, `StartLimitIntervalSec`, `StartLimitBurst` |
| [`nginx.service`](../deploy/systemd/nginx.service.d/jts-recovery.conf) | `default` |
