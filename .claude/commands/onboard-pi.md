---
description: |
  Set up a JTS speaker or Streambox on a Raspberry Pi from scratch —
  the complete journey from "I have hardware in front of me" through
  a working profile-appropriate speaker. Use whenever the user says any
  natural-language
  variant of: "set this up", "install JTS", "set up a Pi", "I bought
  a new Pi", "help me get started", "flash my SD card", "I have a
  new speaker", or mentions Raspberry Pi Imager. Also handles
  multi-Pi households — if there's already a JTS speaker on the
  LAN, probes for it before the user picks a hostname in Imager
  and suggests a non-colliding alternative.
---

# Onboard a JTS Raspberry Pi speaker

[docs/quickstart.md](../../docs/quickstart.md) is the install path. Follow it
step by step. Troubleshooting is in
[docs/bringup.md, Common failure modes](../../docs/bringup.md#common-failure-modes).
Do not keep a second copy of those steps here. This file has only what an
agent adds: what to check before asking, host name collisions, and how to
pace the person.

## How to talk to the person

- **One question per turn.** Never dump a checklist. Confirm each step
  before you go on.
- **Check before you ask.** If a command can answer it, run the command.
- **Do not paste the quickstart.** Read it yourself and give one step at a
  time.
- If a script prints a remediation block, show it word for word.

## 1. Where is the person?

Before you ask anything, run these on the person's computer:

```sh
# Other JTS speakers on the LAN (macOS; on Linux use avahi-browse)
dns-sd -B _jasper-control._tcp 2>/dev/null & sleep 3 && kill $! 2>/dev/null
avahi-browse -tr _jasper-control._tcp 2>/dev/null

# Raspberry Pi Imager installed?
ls "/Applications/Raspberry Pi Imager.app" 2>/dev/null   # macOS
which rpi-imager 2>/dev/null                              # Linux

# An SSH key for --adopt?
ls ~/.ssh/id_ed25519.pub ~/.ssh/id_rsa.pub ~/.ssh/id_ecdsa.pub 2>/dev/null

# Anything at the default hostname already?
ping -c 1 -W 2 jts.local 2>/dev/null
```

Then ask one question: do they have the hardware and Imager ready, or are
they starting from nothing? If you found a speaker on the LAN, say so and ask
whether they are adding a speaker or replacing that one.

If the Pi is already booted, read `/proc/device-tree/model` instead of asking
which model it is. Do not set `JASPER_INSTALL_PROFILE`; the installer picks
the profile and reports it. If hardware is missing, do not block: they can
run `/onboard-pi` again when it arrives. Nothing is saved yet.

## 2. Host name

At the Imager **Hostname** screen (quickstart §1), the name must not be in use
on the LAN. If step 1 found a speaker, never let them pick its name: Avahi
silently renames the new one to `<name>-2.local` and every URL breaks. Suggest
a free name (`kitchen`, `bedroom`). Make the rule clear: a hostname `kitchen`
means `kitchen.local` in every later command and URL.

Walk Imager one screen per turn. Keep beginners on username `pi` and password
SSH; public-key SSH and other usernames are advanced.

## 3. Wait for the Pi

After they power it on, poll instead of asking again:

```sh
for i in $(seq 1 24); do
    if ping -c 1 -W 2 <hostname>.local >/dev/null 2>&1; then
        echo "reachable after ~$((i*5))s"
        break
    fi
    sleep 5
done
```

Still no answer after two minutes: go down the "I can't reach" ladder in
bringup's Common failure modes, one rung at a time.

## 4. Onboard

Run quickstart §3 (`bash scripts/onboard.sh <hostname>.local --adopt`). If you
found no SSH key in step 1, run the `ssh-keygen` line from the quickstart
first. If you only have the Pi's IP, add
`--speaker-hostname <hostname>.local`.

Stream the output. The script prints `==>` headers and
`event=onboard.<phase> status=<s>` lines; explain each phase as it runs. The
first install is long, much longer on a Pi Zero 2 W.

## 5. Configure

Walk quickstart §4 one page at a time, speaker layout first. For a full
speaker, then walk §5 (microphone echo cancel). A microphone with no echo
cancel is not a blocker. If the banner says no output DAC was found, that is
a hardware next step, not a failed install.

## Done

- **Full:** a speaker layout is saved, a voice key is pasted, and the speaker
  has answered the wake word once.
- **Streambox:** a speaker layout is saved, `/system/` opens and at least one
  music source is on at `/sources/`. No voice or wake test.

Tell them that later Claude Code sessions in this checkout read
`CLAUDE.local.md` and know which Pi to use. A second speaker gets its own
checkout, or `bash scripts/use <hostname>.local` switches this one.
