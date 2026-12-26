# ADR-0521: Fan-in steers the clock of each loopback lane to the DAC rate

- **Date:** 2026-12-25
- **Status:** Accepted

## Context

Spotify, AirPlay, Bluetooth and the measurement tones reach fan-in through snd-aloop lanes
([ADR-0281](0281-renderer-ingress-is-aloop-lanes-plus-usb-direct-capture.md)). Both ends of a lane
move on the tick of the kernel. Fan-in reads at the rate of the DAC. The two clocks were 52 to 73 ppm
apart on the speakers with logs, so each lane filled up, playing or idle, and fan-in dropped 3328
frames (69 ms) of it every 16 to 22 minutes. The drop was the only correction.

## Decision

**Fan-in measures the fill of each loopback lane and sets the rate of the lane so that the fill stays
at 1100 frames (23 ms).** Every 10 seconds, for each lane that it reads:

```
PCM Rate Shift 100000 = 100000 + round((mean fill - 1100) / 16)
```

- The audio thread only adds the fill that it already reads to a sum. The `fanin-output-clock` thread
  writes the control.
- The rule is proportional only. The fill is already the integral of the rate error, so an integral
  term would add a second one. 16 frames for one step give a time constant of 33 seconds.
- **Nothing else may write this control.** Fan-in writes at each interval without a compare, so an old
  value or a value from a person lasts for 10 seconds at most.
- The catch-up drop stays, for a stall of the audio thread and for a lane that fan-in cannot steer.
- If the control does not open or a write fails, the lane runs as before this decision. Fan-in logs
  `event=fanin.lane_clock.unavailable` once for each lane, STATUS gives `lane_clock.rate_shift: null`,
  and the next interval tries again.

## What the kernel does

Read in `sound/drivers/aloop.c`, `rpi-6.12.y`:

- There is one control for each device and subdevice, from 80000 to 120000 in steps of 1. The driver
  makes them when it makes the card, for all subdevices.
- One step is 10 ppm. A higher value makes the lane slower.
- Both ends of a cable read the element of the capture end: device 1, subdevice N.
- A write to a lane that runs takes effect at the next period of each end. It changes the step size
  from there on. The position does not jump, so there is no click.
- A start, and the end of a pause, load the value again. Nothing sets it back to 100000.

## What each event does

| Event | Effect |
|---|---|
| A source starts, stops or pauses | None. Fan-in holds the capture end open and the lane moves at the same rate with or without a writer, so an idle lane is steered too. A lane that is not steered while idle would drift, and could drop in the first minutes of music. |
| The DAC changes or goes away | Fan-in reads faster than real time while nothing holds it back, and the lanes run dry. They fill again within seconds of the new DAC. The rule then finds the new rate in about two minutes. |
| The output takes the Snapcast clock | The reads follow that clock, and the rule follows the reads. |
| Fan-in stops | It writes 100000. |
| Fan-in crashes | The last value stays. The next fan-in replaces it 10 seconds after its start. |

## Consequences

- In a model with the integer arithmetic of the kernel, a DAC from -150 to +150 ppm, no writer or
  writer periods of 352 to 2048 frames, and a 37 ms stall of the audio thread now and then, two hours
  had no drop and no short read. The value stayed within a few steps. With 64 frames for one step the
  loop dropped at 120 ppm.
- The default buffer bounds the value to 99931 to 100187. The value changes only how fast the lane takes
  frames from its writer. Fan-in still reads each frame once and in order, so the lane itself changes no
  pitch. shairport-sync follows the lane rate with its own correction.
- Fan-in raises `JASPER_FANIN_INPUT_BUFFER_FRAMES` to the catch-up high-water, 3584 frames, when it is
  lower, and logs that (the default is 4096). A smaller buffer does not hold the target and a stall. Below about 1400 frames the
  rule never reaches its target, and the lane overruns more often than without the rule.
- The delay of a lane is now constant, about 23 ms. Before, it moved between 5 and 75 ms. The AirPlay
  offset ([ADR-0205](0205-the-airplay-offset-ledger-is-four-terms-not-three.md)) still has no term for
  it.
- This is a loop for each crossing from the kernel tick to the DAC. The one loop of
  [ADR-0124](0124-one-rate-loop-and-the-summer-never-merges-with-the-reference-publisher.md), between
  the Snapcast server and the DAC, does not change. USB keeps its own servo
  ([ADR-0516](0516-the-usb-clock-servo-has-one-clamped-accumulator.md)).
- Rejected: a resampler for each lane, as USB has. It costs CPU for each lane, and the kernel already
  has the control.
- Rejected: a write of 100000 for each lane with no source. The lane still moves then.
