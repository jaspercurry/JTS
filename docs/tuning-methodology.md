# Tuning methodology — optional science reference

`jts-tune status --detail` gives the reading order in its
`reading_order` field. Read the sections here that answer the current question.
This is one useful method, not a required order or a campaign controller. The
[doctrine](measurement-loop-doctrine.md) owns authority and layer rules; tool
help owns schemas and physical limits. `00-adjudications.md` establishes the
research sources and their adjudications.

## 0. Declarations and measurement scope

Read the speaker's declared design before interpreting its response. A horn's
raw high-frequency fall can call for compensation; the same curve on a dome
can have another cause. Driver class is context, not a diagnosis by itself.

| Input | Owner or evidence | Use |
|---|---|---|
| Driver sensitivity, protection floor, required slope | `DriverSpec` and declared design | Initial level estimate and protected crossover |
| Excitation band, level, duration | `excitation_safety_plan.py` | Physical protection |
| Mic calibration and capture gain | Take calibration record | SPL and magnitude interpretation |
| Gate window | Per-take gate disclosure | Frequency range the capture can resolve |
| Rig geometry | `jts-tune setup geometry set|show`, or the placement form on `/sound/speaker/` | Reflection-path estimate and its source |
| Repeat spread | The round's own mark takes (ADR-0341) | Random measurement uncertainty |

Geometry is useful when available: speaker acoustic-centre height, mic height,
distance, and the optional ceiling height, cabinet-back gap, cabinet depth,
toe-in and side wall; the earliest bounce they describe sets the derived floor
(ADR-0427). `jts-tune setup geometry set --help` lists
units. Derived floors must use each capture's own distance. An absent declaration
is unknown, not zero. Driver centre spacings are declared with the speaker;
waveguide coverage may exist only in operator notes; label that source instead
of pretending the schema measured it.

For speaker linearization, measure the base plus the deliberate candidate layer.
Exclude previous correction from the initial baseline and exclude room/preference
layers from all linearization captures. Room work later holds the accepted
speaker tune fixed and still excludes preference EQ. The played graph is the
proof; a saved household profile need not be flat.

## 1. Prove the measurement setup

Before sound, use the established protected measurement path and the selected
speaker's declared caps. Each run finds its own level with a probe at its first
spot (ADR-0403 §4). A mic sensitivity quoted at maximum capture gain is valid only with
that capture control at the matching setting. Absolute SPL is unavailable when
its calibration cannot be established.

Inspect take validity, channel mapping, timeline anchor, clipping, level, and
calibration before reading acoustic differences. An invalid capture is an error,
not a poor speaker result. A repeated coordinate can price the noise floor of a
comparison. `jasper-round-views repeat` reads it within and between rounds.

Keep uncertainty kinds distinct:

- **In-capture repeat spread:** random variation during one held take.
- **Pose spread:** response differences across positions; not a repeated
  estimate of one response.
- **Re-placement error:** variation after moving and returning the mic.
- **Systematic error:** calibration, gate, geometry, and model assumptions.

Do not pool these into one sigma or call repeatability absolute accuracy. Read
`thresholds.source`: a banked measurement and a code assumption are different
evidence. A small improvement inside repeat spread is uncertain; the LLM may
finish, measure a useful repeat, or try a different intervention.

## 2. Base and solo measurements

The base contains declared routing/topology, crossover, required protection,
trims, and applicable alignment. `jts-tune setup profile` shows its durable
apply alternative; use a scoped temporary graph for measurement.

A solo capture answers a driver question. A summed capture answers how branches
combine. Store magnitude and phase when available. Do not infer a summed delay
or polarity effect by adding driver magnitudes: the complex responses must be
summed. Even identical solo magnitudes can produce a different total response.

Use named measurement programs and inspect their pose/capture cost. One pose
batch can measure baseline and several candidates before asking the human to
move. The human must deliberately start that batch. A fixture or an offline
forward model does not perform it.

## 3. Declared crossover and useful geometry

Crossover design is declared and compiled through the supported design path.
A candidate batch holds crossover and topology fixed. Do not use that contract
to sneak in a new corner with old protection limits.

For a different base design, consider declared protection first, then off-axis
response and driver spacing. Directivity is how output changes with angle.
`directivity <round-dir> --set <set-id>` compares each bearing with 0°/0°.
Missing vertical poses cannot establish vertical behavior. Use the round's
speed of sound for wavelength and path delay. Geometry estimates guide tests;
they are not acoustic proof or a veto on safe experiments.

## 4. Time alignment

Delay errors can look like response errors near the crossover. Summed EQ fitted
to an old alignment can compensate that error; changing alignment then changes
what those filters are correcting. `0203-the-incumbent-tune-retires-recommissioning-is-structure-first.md`
establishes that a structural recommissioning retires the incumbent tune.
Per-driver evidence can still be useful. Compare actual layer/phase composition
before reusing it.

1. **Read packet `alignment` / `alignment_verdict` (ADR-0319).** MEASURE can replace
   emitted protection with the crossover; lateral solos can retain protection.
   Read `phase_composition`: `crossover_composed`, `protection_retained`, or
   unknown. A retained protection phase can bias a predicted alignment.
2. **Compute a hypothesis.** `delay-landscape` complex-sums banked branches over
   a bounded delay grid. `τ = Δpath/c` gives a geometric scale; at 343 m/s,
   1 mm is about 2.915 µs. Use code for the calculation and the take's own `c`.
3. **Test the prediction.** Author candidate variants with the residual delay
   changes and compare real captures with `jts-tune measure --tune <FP>`. A predicted
   optimum stays unmeasured until its summed graph has played.

Read branch levels before blaming a shallow reverse null on timing. With a
branch level gap Δ dB, cancellation relative to the louder branch is limited by
`−20 log10(1 − 10^(−Δ/20))`. It is about 3.3 dB for a 10 dB gap. This is a
level ceiling, with a different reference from a measured shoulder-based depth.
The graph's actual levels and repeated summed captures are stronger evidence
than datasheet sensitivity alone.

`delay_sweep.py` owns usable/robust null depth bars. When a computed optimum and
a measured sum disagree, report the difference and consider an in-phase delay
grid with a repeated coordinate. Do not claim a predicted delay was confirmed.
Nor must every resolved small change be adopted: judge its value for the goal.

The alignment door uses µs and `(D_woofer − D_tweeter)`; a positive value delays
the tweeter. Read `jts-tune schema alignment --round <dir>`
for its alignment basis and lobe bound. A one-period shift can yield a similar null; an honest
basis and suitable summed evidence distinguish it.

## 5. Level match and candidate trims

Sensitivity-derived trims are initial estimates. They may describe the maker's
cabinet or waveguide rather than this speaker. Read whether the base trim was
measured, declared, or pinned. A pin is carried intent, not a new measurement.

Candidate trims are part of the candidate graph. Keep a reused filter chain's
level context explicit: copy the intended role trim when it is part of the
intervention, or refit against the new trim. The driver document's
`pinned_trim_db` provides this pin. Do not substitute a shared baseline trim for
different candidates and then claim their full configurations were compared.

## 6. Linearize per driver

Is this a speaker feature the filter can control? `classify-features`,
`jasper-round-views sweep --scope round|take` and `distortion` give distinct
evidence. Run useful views before writing the prescription; a view files beside
the round and never changes the evidence the prescription answers. Unavailable classification is not a negative verdict.

| Observation | Useful interpretation or next test |
|---|---|
| Feature moves with pose or gate | Interference may dominate; compare a held-pose candidate and another relevant pose |
| Broad stable peak with modest excess group delay | A cut is a plausible experiment |
| Deep dip with excess group-delay or position dependence | Boost may spend headroom without recovering output; inspect a bounded probe or placement change |
| Predicted boost exceeds measured gain-back | Check level dependence, limiting, and the evidence frame |
| Distortion rises at a changed level | Inspect per-order validity and overlap before attributing a nonlinear cause |
| High-Q correction is smaller than repeat spread | Widen/drop it, collect a useful repeat, or end with uncertainty disclosed |

These are hypotheses, not automatic verdicts. Unknown benefit and an ideal
flatness miss cannot veto a protected reversible test. Driver bands, composed
boost/headroom, and emitter limits still apply. A summed blend deficit cannot
identify a driver to boost; the supported driver door owns that experiment.

### 6a. Gate and harmonic traps

A time gate limits frequency resolution. The trusted floor is approximately
`2.5/T` Hz for gate duration `T` in seconds; `gating.py` owns the exact rules.
The reflection-path floor and the gate's validity floor answer different
questions. Read `entanglement_floor_source` and its uncertainty before claiming
speaker-only evidence. More repeats do not remove a systematic room contribution.

A gate sweep varies the analysis window over the impulses the takes kept. It
costs no new sound, but a take that kept no impulse refuses `take_curves_not_banked`,
and no window makes an invalid capture valid.

ESS harmonic extraction separates orders in time. The window may overlap a
neighboring order or extend past available samples. Read per-order status,
window, and contamination disclosure; unavailable orders are not zero distortion.
A single level does not establish level independence, and a short sweep does not
measure sustained thermal compression.

## 7. Compare measured results

Read realized effect, target error, and repeatability separately. If realization
matches but the target still fails, re-commanding the same correction harder does
not solve the target problem.

`level_deviation_db` is the band mean against the report's reference;
`max_ripple_db` is deviation from the band's own level. A trim changes level;
filters address shape. Read `graded_lo_hz` and `graded_hi_hz`, not nominal band
edges. `evaluable=false` means not graded, never passed.

Label predictions, measurements, and interpretation. If several parts changed
together, their individual causes are unresolved.

## 8. Voicing and listening

Subjective bass, warmth, or tilt belongs in preference EQ after speaker
linearization. Keep it out of every linearization baseline and candidate graph.
Room correction remains a separate higher layer. Do not fit speaker sound power
flat merely because the on-axis target is flat; narrowing directivity changes
those responses differently.

The human judges the final sound. To compare by ear, `jts-tune apply --reset <stage>`
plays the applied tune without that stage, and `jts-tune apply --undo` puts it back;
a second `--undo` toggles again. Each is a change on the speaker: the person says
yes before each call. `jts-tune status` names what plays.

## 9. Below the gate floor

A gated capture cannot establish response below its validity floor. Disclose the
unverified band. Nearfield or another supported measurement regime may answer
that question, with its own scope and limits. Repeating one in-room seat cannot
turn room modes into a speaker-only response; the room itself is measured at
the listening seats (§11). The toolbox has no electrical impedance instrument;
external data must retain its source.

## 10. Decide whether to continue

A sufficient first or current round can end the campaign. Otherwise state the
remaining question, choose a useful next experiment, and reuse the same tools.
There is no required three-round sequence, plateau termination, or last round
whose only purpose is to be final.

A restored losing candidate stays banked. Combine useful role/filter parts into
a child with source references and its own identity. Parent observations support
the hypothesis; the child remains unmeasured until tested as that combination.
When suitable evidence already measures the chosen candidate, adopt it explicitly
by fingerprint and state coverage limits. Improved acoustics require real
measurements; listening quality also needs the human's judgment.

For future executed evaluations, add actual mic placements/moves, Start actions,
recovery interventions, elapsed seconds, and input/output tokens to each
evaluation's result record, with links to measurements and final graph/volume
readback. Separate planned effort from observed effort; record unavailable
counts as unknown.
After a model upgrade, compare the same cases with one old workaround removed.
Judge evidence use, recovery, and resulting state; no tool sequence is required.

## 11. Room

Room correction is a layer of this toolbox, not a separate product.
`0259-room-correction-and-bass-extension-are-layers-of-the-one-tuning-toolbox.md`
establishes that room correction and bass extension share this toolbox.
The room is measured where it is heard. The room program defaults to
`room/seat`, the three `seat_express` poses; `--layout seat_cloud` uses the 11-pose
`seat_cloud` grid. `measurement_plans.json` owns these layouts and the default.
Each pose is one summed sweep (the base plays bass and room off,
ADR-0429), analyzed ungated so the reflections stay in. A seat take records its
kind, its offset from the head and its window; it is not a bearing at the mark,
and no gated reader treats it as one.
`0260-poses-are-flexible-and-categorized-and-bass-extension-has-no-nearfield-rung.md`
establishes the pose categories. A
close take is any pose at a short distance, read inside its own band
(`0366-one-pose-model-a-level-found-at-the-pose-and-a-band-stated-from-it.md`).

The seam is the ceiling: the applied candidate's trusted floor (2.5/T of the
gate it earned), clamped to the room boundary's bounds, with the shipped
default disclosed when no applied floor is readable.
`0256-the-room-ceiling-follows-the-applied-tunes-trusted-floor-and-room-correction-is-per-cabinet.md`
establishes this ceiling and per-cabinet correction boundary.
Above it the speaker stage has authority and the room layer does nothing.
Below it speaker, room and bass are read together across the cloud.

`jasper-round-views room --set <set-id>` writes one `room.json` document:

- `ceiling`: where the room layer stops, and which source set it.
- `median`: per frequency the median across positions (the trend), the
  spread (population sigma, the confidence) and each position's deviation,
  20 Hz to the ceiling.
- `persistence`: the peaks and dips each position shows against its own
  local level, clustered across the seats with the fraction of positions that
  carry each at an agreeing depth. A feature most positions share is the
  room's; one position's is that seat's.
- `limits`, `incumbent`, and `boundary`: correction bounds, the applied room
  set, and the boundary prior when room geometry is declared.

Deliberately not done here: nothing above the ceiling is graded or corrected
from the seats; the median is a trend, never a per-position target; a dip is not
boosted on this evidence alone, the room candidate kind decides; no room volume
or Schroeder estimate is derived.

## 12. Bass

The [Bass runbook](tuning-operator-runbook.md#bass) is the operator entry point.
`0431-the-bass-level-ladder-is-retired.md` retires its level ladder: the in-room round measures bass.
