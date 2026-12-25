# Jasper bringup: optional setup and troubleshooting

The install is in [docs/quickstart.md](quickstart.md). It is the one install
path. This file holds what the quickstart does not: unattended deploys,
amplifier gain, optional inputs, the XVF firmware details, and
troubleshooting.

The examples use `jts.local`. Use your own `<hostname>.local`.

---

## Passwordless sudo for unattended deploys

`bash scripts/deploy-to-pi.sh` is the only deploy path. It checks
`sudo -n true` before upload. With passwordless sudo it runs unattended (also
for AI-agent sessions). Without it, you must run every deploy from an
interactive terminal and type the sudo password at each privileged step.
The scripts never add sudoers rules for you.

For a speaker on your own home network, passwordless sudo is the normal
choice ([SECURITY.md](../SECURITY.md) assumes a trusted household network).
Do this once on each Pi:

```sh
ssh pi@jts.local
# then, on the Pi:
echo "pi ALL=(ALL) NOPASSWD:ALL" | sudo tee /etc/sudoers.d/010_pi-nopasswd >/dev/null
sudo chmod 440 /etc/sudoers.d/010_pi-nopasswd
sudo visudo -cf /etc/sudoers.d/010_pi-nopasswd   # must print: parsed OK
exit
```

Check from your computer:

```sh
ssh pi@jts.local 'sudo -n true && echo PASSWORDLESS_SUDO_OK'
```

To undo it: `sudo rm /etc/sudoers.d/010_pi-nopasswd`.

---

## Set the amplifier gain (full speaker)

The Apple dongle's `Headphone` control is a fixed analog ceiling that
`jasper-dac-init` holds at 100% at boot. The user volume is one value set by
the remotes, the voice tools and the HTTP API (see
[audio-paths.md](audio-paths.md)).

On the Pi, set a quiet user volume:

```sh
curl -s -X POST -H 'Content-Type: application/json' \
    -d '{"db": -30.0}' http://localhost:8780/volume/set
```

Play something over AirPlay. Turn the **amplifier's gain knob** until this
level is just audible. Full user volume (0 dB) is then your loudest
comfortable level.

---

## Connect Home Assistant (optional)

Open `http://jts.local/assistant/ha/`.

1. **Find Home Assistant.** The page searches the LAN for
   `_home-assistant._tcp`. If Home Assistant is on another subnet, type its
   URL.
2. **Paste a long-lived access token.** In Home Assistant, open
   `<HA URL>/profile/security`, create a token, and paste it. The page checks
   it against `GET /api/` before it saves. For an `https://` URL with a
   self-signed certificate, tick the self-signed option (only for a Home
   Assistant on your own LAN).
3. **Connected.** The page shows the Home Assistant name and version.

JTS sends requests through Home Assistant's own conversation pipeline, so
your sentence triggers, scripts, scenes, areas and aliases work as they are.
The token is stored in `/var/lib/jasper-intsecrets/home_assistant.env` (mode
0640, group `jasper-intsecrets`). Do not write that file by hand.

---

## Enable USB audio input (optional)

Plug a computer into the Pi 5's USB-C port and JTS shows up as a USB audio
output on that computer. The computer's volume slider drives JTS volume, and
AirPlay or Spotify take over from it and give it back like any source. Off by
default.

The same USB-C port also carries a management network link after install:
plug a computer in and `http://<JASPER_HOSTNAME>/` works even with Wi-Fi off,
with or without USB audio input. There is no fixed IP address for it. A
Pi Zero with a USB output DAC uses its only data port for the DAC, so both
are unavailable there; the Sources page shows what this speaker supports.

### Hardware

The Pi 5's USB-C port carries both power and data, so you need a **USB-C/PWR
splitter**: one leg to the power supply, one leg to the computer. The tested
one is the 8086 Consultancy USB-C/PWR Splitter, with a USB-A-to-USB-C cable
for the data leg. Do not use a USB-C-to-USB-C data cable: it hits
[raspberrypi/linux#6289](https://github.com/raspberrypi/linux/issues/6289).

After this, the Pi 5's USB-C port cannot host USB devices (it stays in
peripheral mode). The USB-A ports do not change.

### Steps

1. **Data role.** `install.sh` already set peripheral mode. A role change
   needs a reboot; reboot only when the Sources page or `jasper-doctor` says
   so:

   ```sh
   ssh pi@jts.local 'grep dwc2,dr_mode=peripheral /boot/firmware/config.txt'
   # Expect: dtoverlay=dwc2,dr_mode=peripheral
   ssh pi@jts.local 'sudo reboot'
   ```

2. **Wire the splitter**: power supply to the power leg, the USB-A cable to
   the data leg.
3. **Turn it on.** Open `http://jts.local/sources/` and switch on **USB Audio
   Input**. Within a few seconds the gadget adds its audio function:

   ```sh
   ssh pi@jts.local 'ls /proc/asound/UAC2Gadget/'
   ssh pi@jts.local 'systemctl is-active jasper-usbsink jasper-usbgadget'
   # Expect: active / active
   ```

4. **Plug the computer in** and pick the speaker as the sound output (macOS:
   System Settings -> Sound -> Output, listed under the Speaker Name).
5. **Check with the doctor:**

   ```sh
   ssh pi@jts.local 'sudo /opt/jasper/.venv/bin/jasper-doctor --probe --all' | grep -i usbsink
   ```

### Failure modes

| Symptom | Likely cause | Fix |
|---|---|---|
| Toggle unavailable with a reboot note | The installer set a role that is not active in this boot | Reboot (re-run `bash scripts/deploy-to-pi.sh` first if needed) |
| Toggle unavailable because the DAC owns the port | A Pi Zero using its one data port for a USB DAC | Use a supported I²S DAC if you need USB input |
| Computer does not list the speaker | Data leg not connected, or the gadget did not add its audio function | `journalctl -u jasper-usbgadget` |
| Mac shows "Playback Inactive" as the name | The name patch did not apply. Audio still plays | `sudo systemctl restart jasper-usbgadget`; check the doctor's `usbsink name` row |
| Mac volume slider does nothing | The gadget has no `PCM Capture Volume` control | `journalctl -u jasper-mux -g volume_bridge` |

### Turn it off

Switch the toggle off in `/sources/`. The management network stays up. To
turn that off too:

```sh
ssh pi@jts.local "echo JASPER_USB_NETWORK=disabled | sudo tee -a /etc/jasper/jasper.env"
ssh pi@jts.local 'sudo systemctl restart jasper-usbgadget'
```

---

## XVF firmware: switch to 6-channel variant via DFU

The normal way is the microphone step in the quickstart
([§5](quickstart.md#5-microphone-echo-cancel-full-speaker)): the firmware card
on `/assistant/wake/`, or on the Pi:

```sh
sudo /opt/jasper/.venv/bin/jasper-xvf-firmware-update
```

The tool picks the hash-pinned firmware for the detected board, checks its
SHA-256, stops the voice and AEC units, flashes the chip with `dfu-util`
through the chip's in-system DFU interface (no button combo), and restarts
`jasper-aec-reconcile`. The `dfu-util` line that `jasper-doctor` prints is the
command it runs. Then run `sudo /opt/jasper/.venv/bin/jasper-aec-commission`
at the speaker, with the room quiet.

> **Mic does not show up as a USB device at all?** If `lsusb` and
> `arecord -l` never list the XVF3800 (you see only an Espressif `303a:1001`
> "USB JTAG/serial debug unit", or nothing), you have a Flex / XIAO-ESP32S3
> board that shipped in I2S mode. Enter **Safe Mode** first: hold BOOT while
> you power the **XMOS USB-C port** (next to the 3.5 mm jack). When it shows
> up as `2886:001a` / card `Array`, run the update.

#### Why this step exists

The 6-channel bridge requires a matching XVF capture endpoint. It sends
channel 0, the beam plan's first beam, as the voice beam; `MIC_CHANNEL_INDEX`
(channel 1) paces its loop. Channels 2–5 carry raw mics 0–3, and channel 2
feeds the USB microphone's raw choice.

Two-channel firmware uses direct capture. Channels 0/1 depend on the
firmware geometry and chip profile: the production square chip-AEC plan
routes fixed ASR beams there. Six channels do not imply identical processed
outputs or a production chip beam plan. The
[microphone reference](../jasper/mics/README.md) owns that support boundary.

A Flex board takes its own linear or circular firmware. It has no production
chip beam plan, so it runs direct with no echo cancel, and commissioning does
not change that.

#### After the flash

`jasper-aec-reconcile` picks the path from the hardware alone
([ADR-0458](adr/0458-there-is-one-audio-input-path.md)). It also opens the
kernel ALSA mixer for the new capture channels 2-5 and stores that state:
after a 2- to 6-channel flash, those controls can start muted and
`alsactl restore` would keep them muted. `jasper-doctor`'s "XVF mixer state"
row flags that. To fix it by hand (Flex uses card `L16K6Ch`):

```sh
sudo amixer -c Array cset name='Headset Capture Switch' on,on,on,on,on,on
sudo amixer -c Array cset name='Headset Capture Volume' 60,60,60,60,60,60
sudo alsactl store
```

Neither the flash nor commissioning is a gate
([ADR-0101](adr/0101-proven-once-disclose-on-change.md)). Until an alignment is
banked the speaker still hears, and discloses what is missing. The doctor's
**Audio profile** row carries `reason=` and `action=`; do what `action=` says.
A failed unit drops the speaker to the chip's plain capture
([ADR-0450](adr/0450-the-xvf3800-chip-is-the-only-echo-canceller.md)). There
is no off switch: to back out a bad change, deploy the previous build with
`bash scripts/deploy-to-pi.sh`.

**Never call XVF `SAVE_CONFIGURATION`.** It can brick the chip
([upstream issue #8](https://github.com/respeaker/reSpeaker_XVF3800_USB_4MIC_ARRAY/issues/8)).
A bricked chip needs Safe Mode recovery.

---

## Common failure modes

This is the one troubleshooting page. Work down the symptom you see.

### "I can't reach `<hostname>.local`"

1. **Use the hostname you chose** in Imager.
2. **Same Wi-Fi.** Guest networks and phone hotspots often block local
   discovery.
3. **Wait two minutes.** The first boot takes longer.
4. **Imager version.** If it is older than 2.0.6, upgrade, re-flash, and try
   again.
5. **Find the Pi's IP** in your router's connected-device list, then:

   ```sh
   bash scripts/onboard.sh <ip-address> --adopt --speaker-hostname <hostname>.local
   ```

   Without `--speaker-hostname` the script asks the Pi for its hostname. It
   never uses the IP as the speaker name.

6. **ARP scan** for Raspberry Pi MAC prefixes:

   ```sh
   arp -a | grep -iE 'b8:27:eb|d8:3a:dd|dc:a6:32|2c:cf:67'
   ```

7. **USB-C gadget rescue** (Pi 5, when Wi-Fi never came up): power the Pi
   from the GPIO 5V/GND header, connect a **USB-A -> USB-C** cable from your
   computer to the Pi's USB-C port (USB-C to USB-C hits
   [raspberrypi/linux#6289](https://github.com/raspberrypi/linux/issues/6289);
   Apple Silicon Macs can hit
   [raspberrypi/linux#6569](https://github.com/raspberrypi/linux/issues/6569)).
   Raspberry Pi OS's rescue gadget answers at `10.12.194.1`:

   ```sh
   bash scripts/onboard.sh 10.12.194.1 --adopt --speaker-hostname <hostname>.local
   ```

### "Ping works but SSH or adoption fails"

Check that the Imager username is `pi`, the password is the one you set, and
SSH is on with password authentication. Then re-run
`bash scripts/onboard.sh <hostname>.local --adopt`. If you chose public-key
SSH in Imager, omit `--adopt`.

### "The Pi acts unconfigured"

The wrong card was written, the Pi joined another network, or an old Imager
dropped the settings. Look in your router's device list for your hostname or
`raspberrypi`, then onboard by IP with `--speaker-hostname` as above.

### "deploy says non-interactive sudo failed"

Nothing was copied yet. Run the same command from a terminal so it can ask for
the password, or set up
[passwordless sudo](#passwordless-sudo-for-unattended-deploys).

### "install.sh failed partway through"

Run the same command again; `install.sh` skips the steps already done. If it
fails at the same step again, pull the logs:

```sh
bash scripts/fetch-pi-logs.sh
ls logs/   # the latest journal is linked as *-latest.log
```

### "`jasper-doctor` shows warnings"

Open `http://jts.local/system/`; it shows the same checks with fixes. Or run
`sudo /opt/jasper/.venv/bin/jasper-doctor --probe` on the Pi.

- **AEC bridge service** warns that the XVF chip does not offer 6 capture
  channels: the speaker hears with no echo cancel. See
  [the firmware section](#xvf-firmware-switch-to-6-channel-variant-via-dfu).
- **voice config** says that no provider or no key is set: pick a provider and
  paste its key at `/assistant/voice/`.
- **Apple dongle** warns that there is no audio card: plug something into its
  3.5 mm jack. With the jack empty it does not show up as a sound card.

### "Jarvis" does nothing

- `sudo journalctl -u jasper-voice -f` shows wake events. No events means no
  microphone capture: check that `arecord -l` lists the microphone.
- For deeper microphone checks, run `bash scripts/xvf-interrogate.sh --host
  jts.local` from your computer. Output goes to `logs/`.

### Wake fires but there is no voice answer

- The provider key may be missing or wrong. Replace it at
  `/assistant/voice/`.
- The daily spend cap may be reached. `/assistant/voice/` shows it.

### Music plays but voice is silent (or the other way round)

Voice prompts and music meet in `jasper-fanin`, then go through CamillaDSP to
`jasper-outputd`, which owns the DAC. Check
`systemctl status jasper-fanin jasper-outputd` and
`journalctl -u jasper-voice -u jasper-fanin`. In a speaker group, the
doctor's grouping check reports a half-set voice lane.

### AirPlay senders see the speaker but cannot connect

`jasper-doctor` flags a `shairport-sync.conf` that does not use the
`shairport_substream` lane.

### The phone's volume slider does nothing

Look for `event=volume.observer_tick_failed` in
`journalctl -u jasper-mux -f`, and for a Bluetooth phone also
`event=source_event.adapter_unavailable`.

A Bluetooth phone's volume scales the level that you set on the speaker
([ADR-0503](adr/0503-bluetooth-volume-is-applied-by-the-one-master-fader.md)).
Set the speaker to 30 % while the phone is at 100 %: the phone at 50 % gives 15 %,
and back at 100 % gives 30 %. Set it to 30 % while the phone is at 50 %: the phone
at 100 % gives 60 %.
The slider can do nothing when:

- The phone has just connected. Its first press can do nothing. Press again.
- The speaker was at 0 % when the phone connected. Only a press up brings the
  sound back, so turn a phone that is at 100 % down first, then up.
- The phone is at 100 % and the speaker is too quiet, or someone set the speaker
  to 0 %. Set the speaker by voice or on the web page.

### More logs

From your computer:

```sh
bash scripts/fetch-pi-logs.sh   # journals and configs into ./logs/
bash scripts/tail-pi-logs.sh    # live tail of all units
```
