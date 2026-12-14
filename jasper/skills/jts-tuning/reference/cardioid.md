# Cardioid rear stage

The rear woofer plays the front's signal inverted, late and band-limited, so
less sound goes to the wall behind from about 100 Hz to 400 Hz and the wall's
dip at the seat shrinks. Below the band both woofers play in phase: this is not
cardioid bass. One rear document drives every side's rear stage; a stereo pair
plays both rear woofers from it.

## The flow

1. With the person, declare five numbers: the cabinet's outside width, height
   and depth, its toe-in, and the gap from its back to the wall
   (`setup geometry set --cabinet-width-mm …`; `set` replaces the whole file).
2. `fit rear --out <document.json>` computes the document (ADR-0479) with no
   round or microphone, and prints each number and its source.
3. `check`, `save`, `apply` (the person's yes), then refit the room. They
   listen; then measure at the seat, rear on against a fair "off".

Optional, once per cabinet design and never per room: one `rear/pair` take with
the cabinet 1 m or more from every wall (declare the gaps) and the microphone on
axis in front. `fit rear --round <pair round> --out <document.json>` then takes
the path from the rear's arrival gap and the level (0 dB or lower) from the rear
over the front. Nearer a wall it only advises (`rear_take_not_open_space`); a
path more than 10 % off the model advises `rear_measured_path_differs`.

## The pattern factor `r`

| `r` | Pattern | Null at | Low-frequency level sent straight back |
|---|---|---|---|
| 1 | Cardioid | 180° | None |
| about 0.58 | Supercardioid | about 125° | about −11 dB |
| about 0.33 | Hypercardioid | about 110° | about −6 dB |
| 0 | Dipole | 90° | 0 dB |

The null is where cos θ = −`r`. The default, cos(toe-in + seat angle) held at
0.5 or more, aims it at the wall bounce that reaches the seat. A brief field
(`r`, `path_m`, `handover_hz`, `top_hz`, `level_db`) replaces one number.

## The advisories: what to tell the person

- `rear_wall_dip_below_band`: the wall dip is below the band. Move the cabinet
  closer to the wall than the number says, or lower the hand-over.
- `rear_band_top_low`: a large cabinet has a lower top. `rear_cabinet_is_a_tower`:
  the path model is for bookshelf shapes. Neither is an error.
- `rear_pattern_factor_held`: toe-in plus seat angle is past 60°; `r` is 0.5.
- `rear_basis_stale` (in `status`): a cabinet size or the toe-in changed since
  `fit rear`. Run `fit rear` again; no microphone is needed.

## How exact it must be

| Null depth | Level error alone | Timing error alone, at 150 Hz |
|---|---|---|
| 10 dB | 2.4 dB | 337 µs |
| 15 dB | 1.4 dB | 189 µs |
| 20 dB | 0.8 dB | 106 µs |

## Where to judge it, and a fair "off"

- Judge at the seat, cabinet at its wall; a seat dip is a wall dip only when
  the wall is declared. A near microphone or a mid-room cabinet showed almost
  nothing. Never judge 0.1 m behind: a perfect cardioid dips only 2.3 dB there.
- Compare within one round: the wall dip's depth moved up to 5 dB between
  rounds. Prefer roughness (the curve against its one-octave trend, 80 to
  350 Hz): it repeated to ±0.2 dB, dip depth only to ±1.4 dB.
- A rear-muted copy also changes the bass, so the ear hears tone, not pattern.
  For a fair "off", match its curve to the rear-on curve from 30 to 350 Hz at
  the seat (within about 1 dB) and play both in one round.
- Only the wall behind is helped. Each recipe number is from a model until a
  real cabinet is measured in open space.
