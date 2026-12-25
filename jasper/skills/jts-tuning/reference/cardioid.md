# Cardioid rear stage

The rear woofer plays the front's signal inverted, late and band-limited, so
less sound goes to the wall behind from about 100 Hz to 400 Hz and the wall's
dip at the seat shrinks. Below the band both woofers play in phase: this is not
cardioid bass. One rear document drives the rear stage of every side. Only the
wall behind is helped. Each recipe number is from a model until a real cabinet
is measured in open space (ADR-0479).

## The flow

On a cardioid layout "Save to speaker" on `/sound/speaker/` plays steps 1 to 3
by itself when the person typed the cabinet's sizes there, and says that the
cardioid is on (ADR-0509). `status` then shows the rear stage as applied: go to
step 4 or 5. Without the sizes the rear woofer stays muted.

1. With the person, declare the cabinet's outside width, height and depth, its
   toe-in, and the gap from its back to the wall. `setup geometry set`
   replaces the whole file, so give every field again
   (`setup geometry set --speaker-height-m … --mic-height-m … --distance-m …
   --cabinet-width-mm … --cabinet-height-mm … --cabinet-depth-mm …
   --cabinet-back-wall-mm … --toe-in-degrees …`).
2. `fit rear --out <document.json>` computes the document with no round or
   microphone, and prints each number and its source. A `--brief` field
   (`path_m`, `r`, `handover_hz`, `top_hz`, `level_db`) replaces that number.
3. `check <document.json>`, `save <document.json>`, then `apply <tune>` (the
   person's yes).
4. Optional, once per cabinet design, never per room: the open-space take.
   Put the cabinet 1 m or more from every wall and declare those gaps. With two
   sides, name one: `measure --program rear/pair --side left` (`measurement.md`,
   "One side of a pair"). `fit rear --round <pair round> --out <document.json>`
   then takes the path from the rear's arrival gap and the level (0 dB or
   lower) from the rear over the front. Check, save and apply it as in step 3.
   Put the cabinet back and declare its real place again. Advisories:
   `rear_take_not_open_space`, `rear_take_gap_unread`,
   `rear_measured_path_differs`.
5. The seat trial: `save` a copy of the document with `rear_muted: true`
   (rear off, ADR-0483), then `measure --tune <rear-off tune>`. It plays the
   applied tune and the copy at the seat spots (`rear/seat`), bass and room off.
6. Then the room stage and its bass boost (`docs room`, `docs bass`). The seat
   round feeds the room fit: `fit room --round <seat round> --set <rear-on set>`.

## The pattern factor `r`

| `r` | Pattern | Null at | Low-frequency level sent straight back |
|---|---|---|---|
| 1 | Cardioid | 180° | None |
| about 0.58 | Supercardioid | about 125° | about −11 dB |
| about 0.33 | Hypercardioid | about 110° | about −6 dB |
| 0 | Dipole | 90° | 0 dB |

The null is where cos θ = −`r`; the default aims it at the wall bounce that
reaches the seat. `rear_pattern_factor_held`: too wide an angle; `r` is held
at 0.5.

## The advisories: what to tell the person

- `rear_wall_dip_below_band`: move the cabinet closer to the wall than the
  number says, or lower the hand-over. `rear_band_top_low`: a large cabinet has
  a lower top. `rear_cabinet_is_a_tower`: the path model is for bookshelf shapes.
- `rear_basis_stale` (in `status`): a cabinet size, the toe-in or the number of
  sides changed since `fit rear`. Run `fit rear` again; no microphone is needed.

## How exact it must be

| Null depth | Level error alone | Timing error alone, at 150 Hz |
|---|---|---|
| 10 dB | 2.4 dB | 337 µs |
| 15 dB | 1.4 dB | 189 µs |
| 20 dB | 0.8 dB | 106 µs |

## Where to judge it

- Judge at the seat, cabinet at its wall; a seat dip is a wall dip only when
  the wall is declared. A near microphone or a mid-room cabinet shows almost
  nothing. Never judge 0.1 m behind: a perfect cardioid dips only 2.3 dB there.
- Compare within one round: the wall dip's depth moves up to 5 dB between
  rounds. Prefer roughness (the curve against its one-octave trend, 80 to
  350 Hz): it repeats to ±0.2 dB, dip depth only to ±1.4 dB.
- Rear off mutes the rear's bass branch too, so off has less bass below the
  hand-over. Judge the pattern from the hand-over to the top, and tell the
  person that off changes the bass tone.
