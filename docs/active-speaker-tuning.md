# Active speaker tuning: layers and rules

For a tuning session, start with `jts-tune docs skill` (the
[tuning Skill](../jasper/skills/jts-tuning/SKILL.md), ADR-0463). It teaches the
work. This page holds the rules that the code follows and the reason for each.
Code owns the numbers, `--help` owns the calls, and the
[ADR index](adr/README.md) owns the decisions.

No campaign is fixed. A missing optional analysis limits a claim; it does not
stop a trial that is otherwise allowed.

## The layers

| Layer | Job | Evidence |
|---|---|---|
| 1a. Driver linearization | Shape each driver in its useful band | Takes of one driver, with their gate, calibration and spots |
| 1b. Crossover | Filters, trims, delay and polarity, so that the drivers sum as intended | Complex takes of each driver and of the sum, in one geometry |
| 2. Bass | Extend the bass, or add a subwoofer | What the extension or the room question needs |
| 3. Room | Reduce the repeatable error of the room | Ungated takes across the seat |
| 4. Preference | The balance that the listener likes | Listening |

- The numbers are not a work order and not the signal order.
  [stereo_prefix.py](../jasper/camilla/stereo_prefix.py) puts room and preference
  before the driver split.
- The speaker layers travel with the speaker. The room layer belongs to one room
  and one placement
  ([ADR-0259](adr/0259-room-correction-and-bass-extension-are-layers-of-the-one-tuning-toolbox.md)).
- A direct-sound take and an average over the seat answer different questions.
  One never stands in for the other.
- A flat curve on the axis does not prove a flat sound power or good sound off
  the axis.
- Shape belongs in filters. Level belongs in the trim. Then a comparison shows
  what changed.

## Who decides

The outside model picks the question, the analysis and the values. The person
places the microphone, starts each batch that makes sound, and decides whether to
go on or to adopt a tune. Code reads the values, composes the graph, holds the
physical limits and reports. A value that a person enters by hand is as good as a
fitted one. A measured response can inform a tune; it never becomes a second
store of settings. `jts-tune schema` prints what a document may hold.

## Declared driver facts

### One declared low limit

The maker's minimum crossover frequency, and the slope that goes with it, are
declared facts. Each consumer derives its bound from that declaration. No
consumer stores a second copy of the limit.

- The slope and the low limit are two facts. A cutoff is not a brick wall.
- A corner at the declared limit is allowed when the slope condition is met. It
  needs no extra margin.
- An estimate stays an estimate. Never write it as a datasheet fact, and never
  guess a missing source from the value.

[driver_protection.py](../jasper/active_speaker/declaration/driver_protection.py)
and [ADR-0227](adr/0227-owner-rulings-the-prose-pass-surfaced.md) own the current
rule.

### Before a driver plays a test signal

Routing, the protective filters, the declared limits and the test level must
agree. When a required protection fact is missing, new test sound is refused. The
normal playback graph that works keeps working, and the preview stays useful.

Research fills in values that the person can see and correct. It does not allow
playback, and it never replaces the person's enclosure, driver type, loading or
pad without a word.

## Layer 1a: the driver fit

[drivers/fit.py](../jasper/active_speaker/drivers/fit.py) proposes driver filters
from the measured response and the envelope below. It is one tool. It does not
limit what an outside model may write.

When a change of delay, polarity or crossover follows, look at the present
filters first: they can compensate the old sum, which hides the fault or corrects
it twice. [ADR-0203](adr/0203-the-incumbent-tune-retires-recommissioning-is-structure-first.md)
has the measured case.

### The correction envelope

[drivers/envelope.py](../jasper/active_speaker/drivers/envelope.py) owns how deep
the fitter may correct at each frequency. The smallest of its terms wins:
microphone trust, agreement between repeats, and an optional exclusion of
features that differ between spots.

- Agreement between repeats shows variation. It does not show an error that every
  repeat has.
- A response that changes with level can be nonlinear. An inverse filter does not
  repair that.
- A dip from interference, or a feature that changes with angle, can get worse
  elsewhere when it is boosted on one axis. The fitter leaves a feature that moves
  with angle alone
  ([ADR-0430](adr/0430-features-that-move-with-angle-stay-uncorrected.md)).
- The driver class and the spread between spots inform the outside model. They do
  not limit the fit. A class is a guess about behaviour, not a measurement.
- Feature classification is optional. The fitter does not read it, and a trial
  without it is legal.

The microphone and driver tables in that file are first guesses. A calibration
file for the microphone's own serial number reduces its error; a class label does
not. The `reference`, `consumer` and `phone` tiers set the trust of the default
fitter. They are not permission to experiment.

### The top octave of a horn

A response that falls at the top can be normal for a horn with constant coverage.
The driver type suggests that; only a take shows it. `_hf_continuation_stage`
sizes its correction from the measured deficit and the depth that the envelope
leaves.

It uses cuts only. It lowers the band below, and the trims then level the
branches, so the top octave rises relative to the rest. No volume ceiling rises.
The cost is maximum loudness, not normal listening level. State the cost and any
deficit that is left.

Above the frequency that the microphone supports, the correction is held or
tapered. That part is a model, not a measurement, and supports no claim that the
speaker is flat there.

### Anchored give-back (the trim)

A trim change must use the level frame of the trim that it changes. Each branch
starts from its raw measured trim and adds its own level change, before against
after, over `branch_level_bands_hz`, read with `solve_branch_trims`. One shift for
both then keeps every trim at 0 dB or below.

The level change of a filter over the driver's own core band is another number.
To mix the two frames can leave the branches unequal while the arithmetic looks
right. A branch can end hotter than before and still be within the limit. The
solver only proposes. The trim in a tune is the one that a document pins
([ADR-0466](adr/0466-driver-level-trims-have-one-solver-and-the-solver-never-writes.md)).

## Layer 1b: the blend belongs to the sum

The electrical crossover is not the acoustic one. Each branch is the mounted
driver, its filters, gain, polarity and travel time together. The speaker plays
their complex sum, so the level curve of one driver cannot name the cause of a dip
that two drivers make. A tone can set a level; it cannot show the response of a
crossover.

Three kinds of change reach the crossover region:

1. A filter on one driver changes that driver. Its own fit cannot decide how two
   branches interfere.
2. A blend filter acts on the measured sum.
   [blend_prescription.py](../jasper/active_speaker/crossover/blend_prescription.py)
   takes cuts only.
3. Trim, delay, polarity and the crossover itself change how the drivers combine.
   A dip from cancellation can need one of these, not a filter.

Name the part that a result changed. One blend trial that failed does not prove
that nothing can change the feature. To follow the predicted sum over the
crossover band is one claim; a flat speaker over its whole band is another. A
predicted sum needs takes that belong together, and stays a prediction until a
take tests it.

## Timing and geometry

Capture uses a microphone wired to the speaker
([ADR-0222](adr/0222-the-relay-is-deleted-the-wired-microphone-is-the-only-capture-path.md)).
A USB microphone and a DAC on one computer do not share a sample clock, and a
calibration file does not give them one. A claim about phase or delay needs its
own timing evidence.

Keep the geometry fixed when you compare branches or tunes: a moved microphone
changes travel time and level. Repeats at one spot and takes at several spots
answer different questions, and more of one does not replace the other.
[plan/programs.py](../jasper/active_speaker/plan/programs.py) owns the programs.

## Level control and SNR

A short probe finds a level that the microphone can take. It is not the signal to
noise ratio (SNR) of the sweep. A broadband reading does not prove the SNR of a
narrow band. More microphone gain does not help, because the room noise rises with
the signal. A longer sweep can help, within the declared level and length.

[snr_policy.py](../jasper/audio_measurement/response/snr_policy.py) owns these
rules:

- Both sides of an SNR subtraction use one domain and one unit. A raw band level
  goes with the raw room noise of that band. A deconvolved level needs noise that
  had the same deconvolution; with raw noise, the answer changes with the length
  and the span of the sweep.
- Deconvolution divides the drive level out. A deconvolved number cannot prove
  that a raw level was reached.
- A band level is the power summed over the band. The mean power of an FFT bin
  changes with the number of bins and cannot replace it.
- A window over a sweep weights some frequencies more than others. Choose it for
  the claim.

[quality_model.py](../jasper/audio_measurement/response/quality_model.py) owns the
thresholds. A level or a trim needs less SNR than a deep null or an alignment. A
null of depth D needs about D plus the noise margin; with less, report a depth
that is capped, not an alignment that is proved. Judge the bands that the claim
uses, keep a band without evidence unknown, and keep the good bands. A verdict for
one decision does not forbid other uses of the same take.

## Measurement validity: gating and the low-frequency floor

The Skill's
[measurement page](../jasper/skills/jts-tuning/reference/measurement.md) teaches how
to read a gated take, repeats and spots.
[gating.py](../jasper/audio_measurement/response/gating.py) owns the values:

- The window ends at the first bounce that the declared rig predicts, or at 7 ms
  when no room is declared. JTS does not search the impulse for a reflection. An
  early horn or baffle feature inside the window stays in the reading.
- For a window of T seconds, `1/T` is the nominal floor and `2.5/T` is the floor
  that a level curve can be trusted from. Never swap them. The floor of one take
  can be above the lower edge of a grading table.
- Data below the floor cannot support a claim that the direct sound is flat. That
  limits the claim. It does not ask for a near-field splice, and it does not stop a
  safe trial.
- A near-field reading is not a free-field response. It does not show the baffle,
  a valid splice or the timing between drivers. A splice of near and far takes stays
  a laptop aid over banked takes, for level only
  ([ADR-0366](adr/0366-one-pose-model-a-level-found-at-the-pose-and-a-band-stated-from-it.md)).

## Tune states and apply

| State | Meaning |
|---|---|
| Working crossover | Values in the form. A change does not change the sound |
| Candidate | A named set of values. It can be judged, or played for a take |
| Applied crossover | The lasting tune, confirmed by reading the running graph |

A page or a report must never mix these states. A silent preview loads no graph and
allows no sound. A take plays a candidate, records it and restores normal playback;
that does not adopt it.

An apply names one candidate and says what it replaces. Under the DSP writer lock,
the code reads that candidate, composes its graph, proves the graph and loads
exactly that configuration. A prescription records the evidence packet that it was
judged against. New evidence makes a new packet and never rewrites an old take.
Parts of an earlier candidate can be used again, but the new combination is not
measured until it plays.

Apply ends when the running graph reads back as the one that was loaded. That
checks the graph, not the sound. A new take is a separate experiment, and no
earlier analysis is a permit for it. An apply that fails restores the graph from
before; a restore that fails is reported and logged as failed, never as a success.

A record names the take, the graph that played and the tune in use at that time.
When an old record lacks a field, only the claims that need it fall away. A
calculation that succeeds proves neither a take nor a restore. A review says what
changed, which evidence supports it, and whether each number is requested,
measured, predicted, applied or unknown. It names the driver and the next action
of the person, not an internal phase.

## Ownership

- The [measurement door](../jasper/active_speaker/capture/door.py) holds the fader
  and the graph for a run
  ([ADR-0510](adr/0510-one-owner-holds-the-fader-and-the-graph-during-a-measurement.md)).
- [TuningSession](../jasper/active_speaker/capture/session.py) has one verb,
  `measure`. Its [four seams](../jasper/active_speaker/capture/seams.py) give it the
  graph, the volume, the records and the playback.
- [capture/playback.py](../jasper/active_speaker/capture/playback.py) admits each
  sweep and plays it: the file is read once, checked against its recorded identity,
  and those same bytes play.
- The command line and the web pages are adapters. Analysis and candidate tools own
  their results outside the run.

## Research basis

- [Linkwitz: crossovers](https://www.linkwitzlab.com/crossovers.htm)
- AES E-Library work on crossover networks for noncoincident drivers and on
  crossover filter design optimized for a listening window (cited by title; the
  AES library is paywalled and its URLs are unstable).
- [Rane Note 160: Linkwitz–Riley crossovers and lobing error](https://www.ranecommercial.com/legacy/note160.html)
- [KLIPPEL: transfer-function measurement](https://www.klippel.de/manuals/frequencyresponse-distortion/trf/trf.html)
- [KLIPPEL: loudspeaker directivity measurement](https://klippel.de/training/attachments/training8/Training_8_Measurement_of_Loudspeaker_Directivity_en.pdf)
- [D. B. Keele Jr.: Low-Frequency Loudspeaker Assessment by Nearfield
  Sound-Pressure Measurement](https://pearl-hifi.com/06_Lit_Archive/14_Books_Tech_Papers/Keele_D_B/LF_Near-field_Measurement.pdf)
- [ARTA Application Note 4: Loudspeaker Free-Field Response](https://www.artalabs.hr/AppNotes/AN4-FreeField-Rev03eng.pdf)
- [REW: making measurements](https://www.roomeqwizard.com/help/help_en-GB/html/makingmeasurements.html)
- [Dirac Live technical overview](https://www.dirac.com/wp-content/uploads/2024/06/Dirac-Live-a-technical-overview-white-paper.pdf)
