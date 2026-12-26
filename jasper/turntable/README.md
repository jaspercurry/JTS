# USB turntable

[`jts_turntable.py`](jts_turntable.py) moves the measurement arm of the lab
speaker. A person or a measurement walk starts each move. No voice tool, daemon or
schedule does.

The adapter owns the power check, the travel limit, the confirmations and one
retry. The `usb_turntable` package under [`vendor/`](vendor/) owns USB discovery,
the serial protocol and the timeouts. It has no other dependency.
[`vendor/UPSTREAM.json`](vendor/UPSTREAM.json) records its commit;
[`LICENSE`](vendor/LICENSE) and [`NOTICE.md`](vendor/NOTICE.md) travel with it.

## Setup

```sh
cd /home/pi/jts/jasper/turntable
python3 jts_turntable.py --help
python3 jts_turntable.py detect
```

If access to the serial port is denied, run `sudo usermod -aG dialout "$USER"` once
and log in again. Do not run a root service for it. If `detect` lists more than one
device, name one: `--port /dev/serial/by-id/<controller>` before the command.

## Commands

| Command | Moves the arm | Retry | Gate |
|---|---|---|---|
| `detect` | no | none | none |
| `power` | no | none | none |
| `probe` | no | one | none |
| `offset` | no | one | none |
| `left N`, `right N` | yes | none | power, travel limit |
| `home` | yes, to the saved zero | none | power |
| `position N` | yes, home and then to N | one | power, N from -45 to +45, `--confirm-rig-clear`, `--confirm-zero-valid` |
| `set-zero` | no, but it destroys the saved zero | none | `--confirm-redefine-zero` |
| `stop` | asks the arm to stop | none | none |

Seen from above, vendor left is clockwise and vendor right is counterclockwise.
`left` increases the `offset` reading and `right` decreases it. `position` uses the
other sign: a negative angle is left, a positive angle is right.

**Retry.** A heartbeat byte can land inside a response and raise the vendor's
plain `ProtocolError`. The command then runs again, whole, in a new serial session;
`position` goes home again first. An answer with `"retried": true` had this. A more
specific error (a rejected command, a timeout, a move that was not confirmed) is a
real result and is never retried.

**Power.** Low voltage, a capped frequency, throttling, heat or an unreadable
status blocks a move. Flags since boot are shown but do not block. Correct the
supply first. For one deliberate manual test, put `--allow-power-risk` before the
command.

## What the zero and the offset prove

`offset` reports where the controller believes the arm is, counted from its saved
zero. It does not prove that the zero is still the acoustic axis. After a power
cycle the controller can take the arm's present position as its new zero: `offset`
then reads `0.00`, and a full sweep measures the wrong axis with no error. Only a
person at the rig can confirm the zero, and must do so after each power cycle.
Within one session, an `offset` that is not zero after `home` means that something
moved.

**`set-zero` destroys the saved acoustic zero, and there is no undo.** It writes the
present position as the new zero, so each later `position` is wrong unless the arm
sits exactly on the axis. Never call it from an automated flow: stop and get a
person. The vendor's own command (`python3 -m usb_turntable set-zero`, or `zero`)
does the same with no confirmation at all. Never use it as a way around.

## The travel limit

The arm may go from -45 to +45 degrees from the saved zero. Past that it hits the
rig and winds up its own cable. The observed hard stop on the left is near -52
degrees; never aim for it. No flag, variable or setting widens the limit. It is one
constant, `TRAVEL_ENVELOPE_DEGREES`, and only the owner approves a change to it.

`left` and `right` read the offset, work out where the move ends, and refuse a move
that ends outside. From outside the limit, a move may end inside the limit (it can
cross the zero), or on the same side of the zero and nearer to it. The largest move
back is the present offset (without its sign) plus 45 degrees. A larger one would
swing through and out on the other side, and is refused. `home` and `stop` are not
limited.

The limit counts from the believed zero. It stops a wrong command, not a wrong zero.

## Measurement positions

```sh
python3 jts_turntable.py position -20 --confirm-rig-clear --confirm-zero-valid
python3 jts_turntable.py position 0 --confirm-rig-clear --confirm-zero-valid
```

- `--confirm-rig-clear`: the full path of the arm is clear.
- `--confirm-zero-valid`: a person confirmed the zero on the axis since the last
  power-on. A `0.00` from `offset` is not enough.

Start a measurement only after `"ok": true`. A good smoke test is
`0, -10, -20, 0, +10, +20, 0`. Always end at `0`.

## Results

The output is JSON; `--json` makes it one line. The exit code is `0` for success,
`1` for a failure or a refusal, and `2` for a bad argument or a missing
`--confirm-redefine-zero`. A move succeeds only when the controller acknowledged it
and reported its end.

| Refusal | Meaning |
|---|---|
| `"reason": "travel_envelope_exceeded"` | The move would end outside the limit. The answer gives the offset, the predicted end and the direction that still recovers |
| `"reason": "travel_offset_unreadable"` | The offset could not be read, so the move was not sent |
| `"code": "port_busy"` | Another call holds the port; `holder` names it |

**`stop` is not an emergency stop.** It is a request over the serial port, and
opening the port can delay it or lose it. **A software timeout does not stop the
arm.** A failure after the acknowledgement can come after the arm moved. Keep a
hardware power switch in reach, and look at the arm before the next command.

## Hot-plug stop

Lab only: no install stages it, and a deploy leaves it in place. When a CH340 serial
device (`1a86:7523`) appears, udev starts one job. The job checks for the product
`MT320RUBL40ProV3` and sends `stop`. Any other CH340 device gets no stop and no move.
There is no timer and no resident process.

Install:

```sh
sudo install -m 0644 /home/pi/jts/deploy/lab/turntable/jasper-turntable-autostop@.service /etc/systemd/system/
sudo install -m 0644 /home/pi/jts/deploy/lab/turntable/99-jasper-turntable-autostop.rules /etc/udev/rules.d/
sudo systemctl daemon-reload && sudo udevadm control --reload-rules
```

Remove:

```sh
sudo rm -f /etc/systemd/system/jasper-turntable-autostop@.service /etc/udev/rules.d/99-jasper-turntable-autostop.rules
sudo systemctl daemon-reload && sudo udevadm control --reload-rules
```

Read its events with
`journalctl -u 'jasper-turntable-autostop@*.service' --no-pager`. Each name starts
with `turntable_autostop.`: `stopped` is a success; `retry`, `exhausted`, `rejected`
(not a valid port) and `ignored` (not the turntable) are the rest.

## Troubleshooting

- **No device:** connect the USB cable again, then read `lsusb` and
  `ls -l /dev/serial/by-id/`.
- **A move is blocked:** run `power` and read `current_flags`. Improve the supply,
  the cable or the powered hub.
- **A controller error or a timeout:** look at the arm. Send the command again only
  when you know where the arm is and the path is clear.
- **The arm must stop now:** run `stop`. If anything is at risk, cut the power:
  `stop` can arrive late or not at all.
