# ADR-0479: The cardioid is computed from the cabinet

- **Date:** 2026-12-14
- **Status:** Accepted. Supersedes
  [ADR-0425](0425-the-rear-seed-is-computed-from-the-declared-geometry.md) (the rear seed's rule).

Part of the plan on issue #6464. The owner said go on 2026-12-14; this ends the cardioid freeze of
issue #6400 (owner call 3).

## Context

A cardioid cabinet has a front woofer, an identical rear woofer and a tweeter. The rear woofer plays
a bass branch (in phase with the front) plus a cancellation branch (inverted, delayed, band-limited).
The aim is narrow: less sound toward the wall behind the speaker from about 100 Hz to 400 Hz, so the
dip that the wall's reflection makes at the seat is smaller. Below the band the two woofers play in
phase. This is not cardioid bass.

ADR-0425 computed a seed for the rear stage from the declared geometry. Its own Consequences record
that the seed sends more sound backward than forward from 160 Hz to 230 Hz. The research of
2026-12-14 ([report](../audits/2026-12-14-cardioid-from-the-cabinet-research.md)) found why, with
three models that agree (two point sources, the exact series for a source on a rigid sphere, and a
panel model of flow around a box, `scripts/cabinet-model/box-path.py`):

1. **The delay that matters is the acoustic path around the cabinet, not the cone spacing.** At low
   frequency the rear woofer's sound reaches the front as if it came from a point further back than
   the cabinet is deep. For a sphere the path is 1.5 diameters (exact). For a box the panel model
   gives `depth + 0.69 x sqrt(4 x width x height / pi)`, the same within 1 % at three panel sizes.
   A box 0.22 m deep, 0.20 m wide and 0.35 m high (15 L) has a path of 0.42 m: 1.23 ms. The seed
   used 0.6 x spacing / c, about half of that.
2. **The phase of the branch filters must be matched on the direct path.** A 4th-order
   Linkwitz-Riley low-pass and high-pass at one corner sum to a 2nd-order all-pass (Q 0.707). The
   seed put the filters on the rear woofer only. With the path of point 1 and no all-pass on the
   front, the sphere model gives -6, 2, 5 and 6 dB front over back at 150, 200, 250 and 300 Hz.
   With the all-pass twins it gives 18, 32, 21 and 14 dB.
3. **For a null behind, the rear woofer is never louder than the front.** The cabinet shades each
   woofer's sound on its far side. The seed read that shading at a front microphone as "the rear is
   low" and boosted the rear by up to 6 dB.
4. **The wall is not in the cancellation.** The filter that makes the null is a property of the
   cabinet. A front microphone in a room cannot read the path: with a wall 0.3 m behind, a true
   1.35 ms reads as 2.8 to 3.5 ms (model).
5. **The cabinet sets the top of the band.** The pair falls back to the level of one woofer near
   `c / (1.2 x path x (1 + r))`, where `r` is the pattern factor of decision 3.

## Decision

1. **Inputs.** The cabinet's outside width `W`, height `H` and depth `D`, and the toe-in, all from
   the declared geometry. `c` is 343 m/s. No microphone is necessary.
2. **Path.** `path = D + 0.69 x sqrt(4 x W x H / pi)`.
3. **Pattern factor.** `r = cos(toe-in + seat angle)`, held between 0.5 and 1.0. The seat angle
   defaults to 0 degrees for a speaker with one side and 30 degrees for a speaker with two. This
   points the null at the wall bounce that reaches the seat. `r` is an input of the brief; the
   default is computed.
4. **Band.** The hand-over is 100 Hz by default and is an input of the brief. The top is
   `min(400 Hz, c / (1.2 x path x (1 + r)))`.
5. **Rear woofer.** A bass branch: in phase, 4th-order Linkwitz-Riley low-pass at the hand-over.
   A cancellation branch: inverted, delayed by `r x path / c` (in whole samples), 4th-order
   Linkwitz-Riley high-pass at the hand-over and low-pass at the top, level 0 dB.
6. **Direct path.** The front woofer and the tweeter get the all-pass twin of each filter pair: one
   2nd-order all-pass (Q 0.707) at the hand-over and one at the top. Nothing else.
   ADR-0480 owns the document that carries this.
7. **The wall gives advice, not filters.** The wall's dip is near `c / (4 x (gap + D / 2))`. When
   that is below 1.2 x the hand-over, the tool says "move closer than X m, or lower the hand-over
   to Y Hz". A tower (`H` more than 2 x `W`) and a top below 250 Hz each get an advisory with the
   number. None of these refuses (ADR-0461).
8. **No shared level EQ.** In the band the pair is within about 1 to 3 dB of two woofers in phase
   (model). The room round plays with the stage on and sees the real level.
9. **One optional take.** A take of the woofer pair with the cabinet 1 m or more from every wall can
   replace the computed path and level with measured ones. It is taken once for a cabinet design,
   not once for a room. A take nearer a wall is not used for the path.
10. **One recipe.** The constants above live in one module. The seed's fixed ratio 0.6, its trim,
    its group-delay step and the declared cone spacing go.

## Consequences

- A person types five numbers (width, height, depth, gap to the wall, toe-in) and gets a cardioid
  that points the right way. The models give a median of about 15 dB front over back in the band
  from typed geometry. A path wrong by 10 % still gives 16 to 19 dB at the median over 120 to
  400 Hz; wrong by 20 %, 12 to 15 dB.
- The cabinet's size is a design input. With the null straight behind, a 15 L box tops out near
  340 Hz and an 8 L box near 420 Hz. Toe-in raises the top.
- The cardioid helps with the wall behind the speaker only. Floor, ceiling, side walls and room
  modes stay with placement and the room program.
- **Every dB here is from a model.** No measurement of a real cabinet has confirmed the 0.69 yet.
  The first open-space take on a real cabinet is that check (issue #6464, section 5). If it
  disagrees by more than about 10 %, the constant changes in the one module, and this ADR is
  superseded for that number.
- Rejected: a hand-over that follows the wall distance (ADR-0425's `c / (6 x D)`); it moved the
  band for a thing that does not change the null. A fit from a round in the room; the wall biases
  what it reads. A fixed supercardioid ratio; the right null direction depends on toe-in. A shared
  level EQ; a second owner of level beside the room program for 1 to 3 dB.
