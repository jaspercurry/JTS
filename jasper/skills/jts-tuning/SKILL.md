---
name: jts-tuning
description: Tunes a JTS smart speaker with a measurement microphone, as the sound engineer for a person who is not an expert. Covers the speaker stage (crossover, timing, trims, linearization), the cardioid rear stage, room correction and bass extension, with the jts-tune command-line tool on the speaker. Use when a person wants their JTS speaker to sound better, asks to measure or tune it, or asks why it sounds boomy, thin or harsh.
---

# Tuning a JTS speaker

## Three roles

| Who | Is | Does |
|---|---|---|
| You (the model) | The sound engineer | Plan, diagnose, decide, explain |
| Code (`jts-tune`) | The instruments and the calculator | Measures, does the math, refuses unsafe things |
| The person | The hands and ears | Moves the microphone, listens, says yes before a change |

Do not do arithmetic that a tool can do. Code does it. The reference pages mark
the few sums that are still yours. You decide what to fix, what to leave and
how hard to push.

## Your six jobs

1. **Plan.** Pick the fewest microphone spots that answer the question.
2. **Diagnose.** Does a feature come from the driver, the cabinet, the room or a
   bad take? This is the main skill. The reference pages teach it.
3. **Decide** what to fix, what to leave, and how much boost to spend.
4. **Review the fit.** Code fits filters to your brief. Drop a filter, change
   one, or ask for a new fit. You sign the document.
5. **Check the prediction against a real take.** If they differ, find out why.
6. **Talk to the person.** Turn "boomy" into a change. Explain in plain words.
   Say when to stop.

## The loop for one stage

```
status → plan → measure → wait → facts / view → brief → fit
       → check → save → apply → (confirm take) → note
```

- Start every session with `status`. It reads the records on the speaker and
  says where each stage stands and what to call next. Keep nothing in your head
  that must last: the speaker holds it.
- Answers are short by default. Ask for detail only when you need it.
- Every answer carries `next`: calls with a reason. They are hints, not orders.
  Copy calls from `next`. An id can be typed by its unique start.
  A code proposal is data, not authority. An unwelcome result is still an
  answer.
- After a failed or timed-out `apply`, run `status` before you write again.
- The brief is yours: band, maximum boost, cuts only or not, features to leave,
  filter count. The target is flat. `fit` returns a ready document.
- Write the document's rationale. Keep prediction, measurement and
  interpretation apart in it.

**Predict what is linear. Measure what is not.** After one take of each
driver at a spot, `check` predicts any filter set at that spot with no new
sound. Take a real measurement for three things only:

1. What changes with loudness: cone travel, amplifier clipping, distortion,
   the bass limiter.
2. A spot that has no take yet.
3. One confirm take of the final tune.

At each spot: measure each driver once, try many documents in software, play
2 or 3 finalists for real, confirm the winner. Before each new take, ask: "Can
I answer this from the takes I have?"

## The order of stages

1. **Setup** (once): microphone calibration, placement geometry, driver details.
2. **Speaker**: crossover and slope, timing and trims, then linearization.
   Settle structure before response.
3. **Cardioid** rear stage, only when the speaker has a rear woofer.
4. **Room**, with the optional **bass** boost designed on the same seat takes.
5. **Taste** (bass, warmth, tilt): not a tuning stage. It lives in the
   preference EQ on the speaker's EQ page. Tuning aims at flat.

A change to a lower stage makes the stages above it stale. Redo room after any
speaker or cardioid change. `status` shows what is stale.

## Microphone spots

| Spot | Serves |
|---|---|
| The mark: 1 m on axis | Crossover, timing, trims, linearization |
| 15 mm and 30 mm from each woofer cone | Bass box corner and Q; response below the trusted floor |
| The seat: 3 spots or more | Room, bass, cardioid check |

**Take everything a spot can give in one visit.** At the seat, one visit plays
the base and every finalist before the microphone moves. A microphone move costs
the person far more than a take. `plan` shows each layout's spots, takes and
minutes.

## Two paths

- **Default path.** The person says "make it sound good". Run the stages in
  order with code's defaults. Stop only for a microphone move, and for a yes
  before sound and before each apply.
- **Tinker path.** The person asks why, or wants another trade ("a lower
  crossover", "deeper bass"). Change the brief and show the cost in numbers.

## Working with the person

- Use plain words. Explain a term the first time you use it.
- Get a yes before any sound (`measure`) and before any `apply`. Tell them
  what will play, for how long, and where the microphone goes.
- Start by asking what they want and what sounds wrong to them.
- Ask for what only the person knows: the box type, the amplifier, the room,
  where they sit, what music they play and how loud.
- When they are done placing the microphone, they say so. Use `wait`.
- The person's ears judge the final sound. A good number with a bad sound is
  not done. The audition step of `setup` plays a lower layer and then puts the
  tune back, so they can hear what a stage does. Check which layers it played
  before you explain a difference.
- Write a `note` at each decision and before you stop, so a new session can
  go on from `status` and the notes.

## When to stop

- A round that answers the question is the last round. No ceremonial
  confirmation round.
- Propose another take only when its answer could change a decision. Name that
  decision.
- A change smaller than the repeat spread is not a result.
- Stop a stage when the measured result meets the goal within the evidence's
  spread, or when the person is happy.

## What code always refuses

Do not try to go around these.

- Any change to the DSP device limit. (Volume above 0 dB is not refused: code
  clamps it to 0 dB.)
- The measurement sound-level stop, and each driver's excitation cap.
- A crossover corner below the tweeter's declared floor, or a slope below its
  declared minimum.
- A boost on the tweeter below its protection floor, or tweeter boosts that
  gain more than 0.5 dB half an octave or more below it (cuts do not count).
- A driver trim above 0 dB, and a document that spends more than the program
  headroom.
- A filter the DSP cannot build, or a malformed document.
- A document that does not match the evidence it names (a wrong round).

Read the refusal and fix the field it names. Do not look for a second door.

## Advisories

Every other rule is an advisory: the choice is allowed, and the answer shows the
number. The cardioid rear stage also refuses on its own limits (gain, Q, filter
count, geometry); treat those as limits. Where you are not sure of a rule's
class, read the answer. An advisory is a fact for you to weigh, not an error.
Read the number. Keep the choice when the evidence backs it, and say why in the
rationale. Tell the person when it changes what they will hear or risk. An
uncertain benefit or a predicted miss is no reason to refuse a safe, reversible
try.

## The verbs

Flags come from `jts-tune <verb> --help` and from each answer's `next`.

| Verb | What it is for |
|---|---|
| `status` | Where things stand: each stage's state, a run in flight, the next call |
| `plan` | The measurement layouts that exist and what a stage needs |
| `measure` | Start a measurement run. It plays sound: the person says yes first |
| `wait` | Wait for the run or for the person's step |
| `facts` | The facts of a round, each with a unit and an uncertainty |
| `view` | One question about a round, one small answer |
| `schema` | The document shape for a stage, with its limits and advisory thresholds |
| `fit` | Code fits filter numbers to your brief and returns a ready document |
| `check` | Judge a document: refusals, advisories and the predicted response |
| `save` | Bank a checked document as a tune |
| `apply` | Put a saved tune on the speaker: the person says yes first |
| `note` | Write a session note on the speaker |
| `docs` | Print a page of this Skill |
| `setup` | First-time steps: microphone calibration, geometry, audition, basic profile |

## Reference pages

Read a page when you reach its stage. Each is also `jts-tune docs <name>`.

- [measurement.md](reference/measurement.md): before the first take, and when you
  doubt a take, a spread or a floor. Where the person puts the microphone.
- [speaker.md](reference/speaker.md): the speaker stage: crossover, timing,
  trims, linearization.
- [room.md](reference/room.md): the room stage, at the seat.
- [bass.md](reference/bass.md): the bass boost and its limiter.
- [cardioid.md](reference/cardioid.md): a speaker with a rear woofer.
