# Cardioid rear stage

The rear woofer plays the front woofer's signal inverted, late and band-limited,
so less sound goes to the wall behind the speaker from about 100 Hz to 400 Hz.
That shrinks the dip the wall's bounce puts at the seat. Below the band the two
woofers play in phase: this is not cardioid bass. One rear document drives the
rear stage of every side; a stereo pair plays both rear woofers from it.

## The flow

1. With the person, declare five numbers: the cabinet's outside width, height
   and depth, its toe-in, and the gap from its back to the wall
   (`setup geometry set --cabinet-width-mm …`; `set` replaces the whole file).
2. `fit rear --out <document.json>` computes the document (ADR-0479): no round,
   no microphone. It prints each number and where it came from.
3. `check`, `save`, then `apply` with the person's yes.
4. The person listens; then measure at the seat, rear on against a fair "off".

## The pattern factor `r`

| `r` | Pattern | Null at | Low-frequency level sent straight back |
|---|---|---|---|
| 1 | Cardioid | 180° | None |
| about 0.58 | Supercardioid | about 125° | about −11 dB |
| about 0.33 | Hypercardioid | about 110° | about −6 dB |
| 0 | Dipole | 90° | 0 dB |

The null is where cos θ = −`r`. The default aims it at the wall bounce that
reaches the seat: `r` = cos(toe-in + seat angle), at least 0.5. A brief field
(`r`, `path_m`, `handover_hz`, `top_hz`, `level_db`) replaces one number.

## The advisories, and what to tell the person

- `rear_wall_dip_below_band`: the wall dip is below the band. Move the cabinet
  closer to the wall than the number says, or lower the hand-over.
- `rear_band_top_low`: a large cabinet has a lower top; the null stops there.
- `rear_cabinet_is_a_tower`: the path model is for bookshelf shapes.
- `rear_pattern_factor_held`: toe-in plus seat angle is past 60°; `r` is 0.5.

## How exact it must be

| Null depth | Level error alone | Timing error alone, at 150 Hz |
|---|---|---|
| 10 dB | 2.4 dB | 337 µs |
| 15 dB | 1.4 dB | 189 µs |
| 20 dB | 0.8 dB | 106 µs |

## Where to judge it, and a fair "off"

- A seat dip is a wall dip only when the wall geometry is declared.
- Judge at the seat, with the cabinet at its wall. A near microphone or a
  cabinet mid-room showed almost nothing. Never judge close behind the cabinet:
  at 0.1 m a perfect cardioid dips only 2.3 dB.
- Compare within one round: the wall dip's depth moved up to 5 dB between
  rounds. Prefer roughness (the curve against its one-octave trend, 80 to
  350 Hz): it repeated to ±0.2 dB, dip depth only to ±1.4 dB.
- A rear-muted copy also changes the bass, so the ear hears tone, not pattern.
  For a fair "off", match its curve to the rear-on curve from 30 to 350 Hz at
  the seat (within about 1 dB) and play both in one round.

Limits: only the wall behind is helped. Every number of the recipe is from a
model until a real cabinet is measured in open space. Refit the room after any
rear change.
