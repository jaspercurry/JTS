# Cardioid rear stage

## What the rear woofer does

Near a wall, the rear woofer does two jobs. In its cancellation band it plays
the front signal inverted and late, which lowers what the box sends to the
wall. Below that band it adds bass in phase, and the wall becomes part of the
speaker.

The goal: less reflected energy and a filled wall dip at the seat, with the
band above the rear stage unchanged. A delay-and-invert pair loses output at
low frequency, 6 dB per octave, and that costs headroom.

The rear stage also refuses on its own limits (gain, Q, filter count,
geometry). Treat those as limits: read the answer, and change the document.

## The pattern ratio

`T` is the measured time by which the rear woofer's sound arrives late at the
mark (the pair take's arrival gap). The pattern ratio `r` is the rear's
effective lateness over `T`.

| `r` | Pattern | Null at | Low-frequency level sent straight back |
|---|---|---|---|
| 1 | Cardioid | 180° | None |
| about 0.58 | Supercardioid | about 125° | about −11 dB |
| about 0.33 | Hypercardioid | about 110° | about −6 dB |
| 0 | Dipole | 90° | 0 dB |

The null is where cos θ = −`r`. The useful band tops out near
1 / (2·(1+`r`)·`T`).

The trade is yours to weigh:

- `r` = 1 sends nothing straight back, so in theory it removes the wall bounce
  best, and it keeps a little more low output.
- A lower `r` raises the top of the useful band and sends less sound into the
  room overall.
- Measured at one seat on one cabinet: the best result sat at `r` = 0.65;
  0.65 down to 0.2 were within 0.3 dB of each other; only the true cardioid
  was clearly worse (+0.7 dB roughness).

Theory favours 1, but at the one measured seat the true cardioid was the
worst, so start near 0.6 and let the seat takes decide: sweep `r` from 1.0 to
0.3 with every filter held, and expect a broad optimum. The rear also combs the
front response near 1 / (`T` + delay): a shorter delay moves that dip up and
makes it smaller.

## How exact it must be

| Null depth | Level error alone | Timing error alone, at 150 Hz |
|---|---|---|
| 10 dB | 2.4 dB | 337 µs |
| 15 dB | 1.4 dB | 189 µs |
| 20 dB | 0.8 dB | 106 µs |

Compare the spread of `T` with this table before you promise a depth.

## Where to judge it

- A seat dip is a front-wall dip only when the wall geometry is declared.
  Otherwise the facts say why, and the dip proves no wall hole.

- Judge at the seat, with the cabinet at its wall. With the microphone close
  (0.6 to 0.8 m) or the cabinet mid-room, good tunes showed almost nothing. A
  near microphone is a workshop tool.
- Never judge the null close behind the cabinet. At 0.1 m behind, the rear
  woofer is 12.7 dB louder than the front, and a perfect cardioid dips only
  2.3 dB there. Proof of the pattern itself needs open space, the cabinet
  turned, the microphone 2 m or more away.
- Compare tunes within one round. The wall dip's depth moved by up to 5 dB
  between rounds at one spot while its frequency held.
- Prefer roughness (the curve against its own one-octave trend, 80 to 350 Hz)
  to dip depth. Roughness repeated to ±0.2 dB over two hours; dip depth only to
  ±1.4 dB. A dip depth is relative: compare tunes, never read it as absolute.
- Example at a seat 2 m away, cabinet 0.2 m from the wall: the fair "off" had
  a wall dip of −11 to −13 dB near 134 Hz and 5.6 to 5.8 dB roughness; good
  rear tunes brought them to about −3 dB and 2.9 dB.

## What a prediction must show before a document is worth playing

Read level beside every shape. A rear document that is only quieter everywhere
gains nothing.

- 30 to 100 Hz: at or above rear-muted plus the in-phase lift. Do not spend it.
- 200 to 300 Hz: within about ±1 dB. Leakage or over-cancellation shows here
  first.
- 350 Hz to 5 kHz: within about 0.4 dB of rear-muted. The rear document has no
  front level lever: its direct path is all-pass only (ADR-0480).
- Distance from an ideal gradient pair: hardware cardioids read below about
  −6 dB at every bearing. A reading of −2 to −4 dB with a long delay is fill;
  with a delay shorter than `T` it is a supercardioid, which the seat preferred.

**Recipe: read a prediction as a trial.** Program headroom is the headroom a
document spends; it plays as a cut ahead of every driver. A trial plays each
document at its own program headroom spend. Subtract the rise of the document's
spend over the rear-off reference's. When two tunes' direct all-passes differ, their
early-to-late changes have different zeros: compare the absolute values each
one carries.

## The computed document

Code computes the rear document from the cabinet's width, height and depth and
its toe-in (`jasper/active_speaker/rear_recipe.py`, ADR-0479). The contract's
`seed` is that document. When an input is undeclared, `seed` names it: declare
it on the speaker page.

## Listening: a fair "off"

A rear-muted copy is not a fair "off": the rear stage also changes the bass at
the seat, so the ear hears tone and level, not the pattern. Make an "off" tune
with the rear muted and front filters that put its predicted curve on the
cardioid tune's from 30 to 350 Hz at the main seat. Play both in one round.
Keep the pair when their low bass and band levels agree within about 1 dB at
each seat spot.

## The default visit

One pair take at the mark (front alone, rear alone, both, on one clock). Check
the seed with no sound. Then one seat visit: the base and the seed at each
seat spot. When the seed wins, the same seat takes serve the room and bass stages:
no new seat visit. Refit the room after any rear change.
