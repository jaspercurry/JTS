# JTS QUICKSTART

From "I just bought a Pi" to a working JTS speaker. This is the one install
path. Much of the wait is the speaker building software by itself; the first
install takes much longer on a Pi Zero 2 W than on a Pi 5.

> [!TIP]
> **Using Claude Code?** Say *"set up a Pi"*. Claude loads the
> [`/onboard-pi`](../.claude/commands/onboard-pi.md) skill and walks you
> through these same steps one at a time.

This guide supports two hardware paths:

- **Full speaker:** Raspberry Pi 5 (2 GB recommended) plus the microphone,
  DAC, amplifier and speaker hardware from [README.md](../README.md#hardware).
- **Streambox:** Raspberry Pi Zero 2 W, a 5 V supply, a supported output DAC,
  amplifier, speakers, and the adapters for the Pi's USB data port. It plays
  music and does DSP, grouping and management, but has no local microphone.

Both paths need a microSD card of 32 GB or more. The installer detects the
board, saves the resolved `full` or `streambox` profile, and reports it when it
finishes. Do not set `JASPER_INSTALL_PROFILE` yourself.

You also need a laptop or desktop and a 2.4 GHz Wi-Fi network. Put the Pi on
the **same Wi-Fi network as your computer**; the computer finds it by its
local hostname.

**Hostname.** The examples use `jts`, so the address is `jts.local`. If you
pick another name in Imager (for example `kitchen`), use `kitchen.local`
everywhere this guide says `jts.local`.

**Optional, and what costs money:**

- **Voice assistant:** you need an API key from Google, OpenAI or xAI. The
  provider bills you for each conversation.
- **Transit:** works only in New York City. Subway and Citi Bike need no key;
  bus needs a free MTA BusTime key; Citi Bike also covers Jersey City and
  Hoboken.
- **Spotify voice control:** you need your own free Spotify developer app
  (its Client ID).

---

## 1. Flash the Pi

Use **Raspberry Pi Imager 2.0.6 or later** from
[raspberrypi.com/software](https://www.raspberrypi.com/software/) (check
**Raspberry Pi Imager -> About**). Older 2.0.x releases break OS customisation
on Trixie when public-key SSH is selected.

1. Insert the microSD card into your computer.
2. In Imager choose:
   - **Device**: the Raspberry Pi model you have
   - **OS**: **Raspberry Pi OS -> Raspberry Pi OS (Other) -> Raspberry Pi OS
     Lite (64-bit)**
   - **Storage**: your SD card
3. When Imager asks to customise the OS, choose **Edit Settings** or **Yes**.
4. Fill in the customisation screens:
   - **Hostname**: `jts`, or another simple name.
   - **Localisation**: your **Capital city** (this also sets the Wi-Fi
     country), then confirm **Time zone** and **Keyboard layout**.
   - **User**: username `pi` and a password. Write the password down.
     Other usernames are advanced (`--user` / `PI_USER`) and only
     onboarding and deploy support them.
   - **Wi-Fi**: the same network your computer is on, and its password.
   - **Remote Access / SSH**: on, with **password authentication**.
   - **Raspberry Pi Connect**: off. JTS does not use it.
   - **Interfaces & Features**: leave the defaults.
5. Save and write the card. Imager usually ejects it when done; remove it.

---

## 2. Boot the Pi

1. Put the SD card into the Pi.
2. Connect the hardware:
   - **Full speaker:** the Apple USB-C dongle in a USB-A port, with its 3.5 mm
     plug in the amplifier input (the dongle does not show up as a sound card
     when its jack is empty); the ReSpeaker XVF3800 in another USB port; the
     amplifier on its own supply; the speakers on the amplifier.
   - **Streambox:** its output DAC, amplifier and speakers. No microphone.
3. Power on the Pi. It joins Wi-Fi in 45-90 seconds (longer on the first
   boot).
4. From your computer:

   ```sh
   ping jts.local
   ```

   No answer after two minutes? See the [failure ladder](#failure-ladder).

---

## 3. Onboard

Install [uv](https://docs.astral.sh/uv/) on your computer (the deploy
exports the Python lock file with it). Then, on your computer:

```sh
git clone https://github.com/jaspercurry/JTS.git
cd JTS
bash scripts/onboard.sh jts.local --adopt
```

`--adopt` asks for the Pi password once and installs your computer's SSH key
for later deploys. If the script says you have no SSH key, run the command it
prints:

```sh
ssh-keygen -t ed25519 -C "$(whoami)@$(hostname -s)-jts"
```

then run the same `onboard.sh` command again. You do not need to re-flash.

The onboarder:

1. **probe** — checks that the Pi answers on the network
2. **auth** — installs your SSH key (with `--adopt`)
3. **persist** — writes `~/.ssh/config`, `.env.local` and `CLAUDE.local.md`
   so this checkout remembers the Pi
4. **install** — copies the repo to the Pi and runs `deploy/install.sh`. If
   the Pi needs a sudo password, the script asks for it through SSH and does
   not store it.
5. **validate** — runs `jasper-doctor` and shows the result

At the end it prints the next pages to open.

To deploy a later change from this checkout, use
`bash scripts/deploy-to-pi.sh`. It is the only deploy path.

---

## 4. Configure (one-time)

Open these pages from a device on the same Wi-Fi.

- **`http://jts.local/sound/speaker/`** — required first. Pick Normal speaker (a
  finished speaker) or Active speaker (JTS is the crossover), then one speaker or
  a pair. A normal speaker plays when you save the layout. An active speaker
  plays after you fill in its drivers and press **Save to speaker**.
- **`http://jts.local/assistant/voice/`** — required for the assistant. Pick
  Gemini Live, OpenAI Realtime, OpenAI Live or Grok and paste your API key
  (paid; see above).
- **`http://jts.local/sources/`** — turn music sources on or off.
- **`http://jts.local/sound/`** — sound and output hardware.
- **`http://jts.local/assistant/weather/`** — optional. Set your home location
  here.
- **`http://jts.local/assistant/transit/`** — optional, New York City only.
- **`http://jts.local/spotify/`** — optional. Paste the Client ID of your own
  Spotify developer app, then sign in each account. The default sign-in mode
  goes through a static page that the JTS project hosts on GitHub Pages; the
  manual mode uses no outside page.
- **`http://jts.local/sound/pair/`** — optional. Group speakers.
- **`http://jts.local/speaker/`** — optional. Rename the speaker as it shows in
  AirPlay, Spotify Connect, Bluetooth and USB Audio.
- **`http://jts.local/bluetooth/`** — optional. Open a five-minute pairing
  window for a phone.
- **`http://jts.local/system/`** — the dashboard: status, mic mute, software
  version, Wi-Fi.

**Full** speakers listen for a wake word with their own microphone.
**Streambox** speakers have no wake word; the assistant works push-to-talk
while a remote with a microphone is paired
([ADR-0217](adr/0217-a-streambox-runs-the-assistant-only-while-a-mic-bearing-remote-is-paired.md)).

If the banner says audio is parked because no output DAC was found, connect a
supported DAC and open `/sound/`. The install did not fail.

Optional: make it sound better. Plug a miniDSP UMIK-2 into the speaker, open
`/sound/speaker/`, **Tuning**, and copy a program's prompt into Claude Code or
Codex.

---

## 5. Microphone echo cancel (full speaker)

Echo cancel lets the speaker hear you while it plays music. It works on the
ReSpeaker XVF3800 USB 4-Mic Array (the legacy square/circular board) as soon
as it runs the 6-channel firmware, on a default delay. One alignment run then
measures the delay for your DAC. A 2-channel XVF, a ReSpeaker Flex, or
any other microphone also works, with no echo cancel ([ADR-0458](adr/0458-there-is-one-audio-input-path.md)).

1. Open `http://jts.local/assistant/wake/`. If the microphone firmware card
   offers an update, start it. JTS downloads the hash-checked firmware for the
   detected board and flashes it (about a minute). From a shell on the Pi the
   same tool is `sudo /opt/jasper/.venv/bin/jasper-xvf-firmware-update`.
2. On the same page, start the alignment. It plays audible sweeps for about
   two minutes: keep the room quiet and nothing else playing. From a shell:
   `sudo /opt/jasper/.venv/bin/jasper-aec-commission`.
3. On the same page the firmware card must say the firmware is current, and the
   alignment line must say **Aligned.** The echo title is then "Using microphone
   hardware echo cancellation". A microphone with no echo cancel shows "Using
   direct microphone input".

Never send `SAVE_CONFIGURATION` to the XVF3800: it can brick the chip.

Then say **"Jarvis"**, wait for the chirp, and ask *"What time is it?"*. To
pick another wake word, use the same page. The default Jarvis model is MIT
licensed; the stock openWakeWord models are non-commercial
([LICENSE-third-party.md](../LICENSE-third-party.md)).

---

## Multi-Pi households

A second speaker is a second checkout with its own `.env.local`:

```sh
git clone https://github.com/jaspercurry/JTS.git JTS-kitchen
cd JTS-kitchen
bash scripts/onboard.sh kitchen.local --adopt
```

Pick a hostname that no other speaker uses. To keep one checkout and switch
its target after both speakers are onboarded:

```sh
bash scripts/use kitchen.local
```

That rewrites `.env.local` and `CLAUDE.local.md` only.

---

## FAQ

**Where does state live?** On the Pi: `/etc/jasper/jasper.env` and the
page-owned files under `/var/lib/jasper/`. On your computer: `.env.local` and
`CLAUDE.local.md` in the checkout (both gitignored). `PI_HOST` is the SSH
target; `JASPER_HOSTNAME` is the speaker's name. See [AGENTS.md](../AGENTS.md).

**Does this need Claude Code?** No. Every step is plain bash.

**How do I uninstall JTS?** There is no uninstall script. Re-flash the SD card.

**Where are USB audio input and Home Assistant?** In
[docs/bringup.md](bringup.md).

---

## Failure ladder

All troubleshooting lives in one place:
[docs/bringup.md, Common failure modes](bringup.md#common-failure-modes). It
starts with "I can't reach `<hostname>.local`" and the other install
failures, then covers wake, voice and playback.
