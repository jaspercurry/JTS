# Measurement: valid takes, floors, spread, microphone spots

## Before the first take

Read the speaker's declared design first. A horn's high-frequency fall can call
for correction; the same curve on a dome can have another cause. The driver
type is context, not a diagnosis.

Get the placement from the person before the first run: cabinet back to wall,
cabinet depth, nearest side wall, toe-in and, for a rear woofer, cabinet width
and cabinet height. For a run at the mark, get also the speaker height, the
microphone height, speaker to microphone and the ceiling height: its gate ends
at the earliest declared bounce. A seat take has no gate and does not use them,
so do not ask the owner of a normal speaker for them. A missing wall is not
counted (`not_counted`): the trusted band can then look better than it is.

On an active speaker, ask for the driver facts only the person can read off
a datasheet: the tweeter's type, the maker's minimum crossover and slope, each driver's
sensitivity at 2.83 V / 1 m. A 4 ohm driver rated at 1 W / 1 m: add 3 dB.
A pad's attenuation is entered apart. The tweeter's type must be saved on the
speaker page before the datasheet research is pasted: with no type, the page
refuses a low minimum crossover. Ask for the
woofer-to-tweeter spacing (acoustic centre to acoustic centre), the timing's
parallax correction: the speaker page's "2. Driver details" has its field.
A normal speaker needs none of this. A reset of the speaker setup clears the
placement: enter every field again before the next run.

Absolute SPL needs a valid microphone calibration at the capture gain it was
made for. Without one, say that the level is relative.

## Is the take valid?

Check validity before you read any acoustic difference: clipping, level,
channel mapping, calibration, the code's keep-or-drop verdict and its number.
An invalid take is a tool error, not a bad speaker. An unavailable number is
unknown, not zero and not a defect.

- Do not pool takes from different spots, levels, tunes or calibrations.
- Compare two answers only when their `schema` and `parameters` agree.
  Compare timing only within one recording.
- A band that an answer could not grade is not graded. It did not pass.
- After an interruption, say which physical conditions must be set up again.
  A new placement or a retake needs a new action from the person; trials in a
  row at one held spot share one start.
- To confirm a reading, take two and compare. Take a third only when they
  disagree.
- A retake that cannot change the answer is wasted sound.
- A failure whose answer names no cause: read
  `sudo /opt/jasper/.venv/bin/jasper-doctor --probe --json` before you guess.

## The gate and the trusted floor

A take at the mark is gated: cut before the first reflection arrives. The gate
length sets the lowest frequency the take can resolve. In a normal room the
first bounce comes after 5 to 6 ms, so a gated take is trusted only from a few
hundred hertz. The answer shows each take's gate and trusted floor.

- Nothing below the trusted floor supports a claim about the speaker.
- More repeats do not remove the room. They reduce random error only.
- Below the trusted floor, use the near-field takes for the woofer, or say the
  band is unverified.
- Seat takes are not gated. They keep the room on purpose.

## Four kinds of uncertainty

Keep them apart. Never pool them into one number.

| Kind | What it is | What it tells you |
|---|---|---|
| Repeat spread | Takes with the microphone held still | Random noise of one reading |
| Spot spread | Differences across spots | Which features belong to one spot (the room, interference) |
| Re-placement error | Move the microphone and put it back | How exactly the person can repeat a spot |
| Systematic error | Calibration, gate, geometry, model | What no repeat can reveal |

How to use them:

- A change smaller than the repeat spread is not a result. Widen the filter,
  drop it, take a useful repeat, or stop and state the limit.
- A filter correction smaller than the repeat spread is fitting noise.
- A feature that holds at every spot belongs to the speaker. A feature that
  moves with the spot or with the gate is interference or the room.
- Read whether a threshold in an answer came from a measurement or from a code
  default. They are different evidence.
- Missing repeat evidence is a limit to name, not a reason to invent precision.

## Distortion and level

- A harmonic that the take could not measure is unknown, not low distortion.
- One level shows behaviour at that level only. Bass, distortion and limiting
  change with level.
- A short sweep does not show heat compression in a long loud passage.
- The level that was asked for is not proof of the drive that played.

## Where the person puts the microphone

Tell the person exactly where, in words they can follow. Give them the
measurement page link that `measure` returns; it prompts each spot, and the
person presses its button when the microphone is there.

**The mark (on axis).** Microphone at the declared distance and height.
Ask for quiet. With the microphone arm, the run owns the arm: never start a
second walker beside it.

**Near field (each woofer).** Turn off the fridge and the air conditioner.
Put the capsule on the dust-cap axis, its tip level with a ruler laid across
the surround, at the distances `plan` names. A near-field take is reference
evidence for the woofer and its box only.

**One side of a pair.** On a speaker with two sides, a near-field take and a
woofer pair take (`rear/pair`) name the side: `--side left` or `--side right`.
Only that cabinet plays; put the microphone at that cabinet. Without a side, a
pair refuses a driver's pose, and a pair take plays both cabinets into one
reading.

**The seat.** Where the person listens. Spread the seat spots around it.
Three seat spots 0.3 m apart act almost as one point below about 150 Hz, so their
agreement there is weak evidence. When a boost depends on that agreement,
vary height and distance too, or ask `plan` for a bigger seat layout.

## Layers

A take plays the stage being tuned and every stage below it, nothing above.
One exception: a speaker trial plays the whole tune, with the rear, bass and
room layers on; read its features that way. Read the layers each take played
before you assign a feature to the driver, the room or the bass. The preference
EQ never plays in a tuning take.

## Predict or measure

A filter is linear math. With one take of each driver at a spot, `check`
predicts any filter set at that spot. A predicted result is still unmeasured:
only a take through the tune shows its sound. Label each number in the
rationale as predicted or measured. When a confirm take differs from the
prediction by more than the repeat spread, find out why before you go on: a
level effect, a moved microphone, or a layer that played differently.

When several things changed together, their separate causes are unknown. A
losing tune stays banked; its useful parts can go into a new document, which is
unmeasured until it plays.
