# ADR-0464: Driver timing has one estimator: the fit of the measured sum

- **Date:** 2026-12-10
- **Status:** Accepted

## Context

An active speaker needs one delay and one polarity for each crossover, so that the two drivers add in phase on the design axis. At the start of the tuning-toolbox rebuild (issue #6400) six pieces of code gave a delay for the same crossover:

1. a GCC-PHAT estimate from pairs of captures;
2. a search for the flattest predicted sum;
3. a fit of the predicted sum to the measured summed capture;
4. the saved timing of the applied tune;
5. a reverse-null landscape (a view);
6. a pin in the model's document.

A replay of one banked round gave six different numbers for one crossover, from about −400 µs to about +900 µs. Two of the six work in another time frame (each driver's own peak), so their number is not a DSP delay at all. An agent that reads the views cannot know which number is the delay.

The fit of the measured sum is the only one that measures what we want: how the two drivers add at the microphone. It had three limits:

- its band was fixed (about 1.2 kHz to 5 kHz) for every crossover;
- it did not run when a timing was saved;
- it kept only the spread of its repeats, not each repeat's result.

## Decision

1. **One estimator.** The fit of the measured sum is the estimator. In: each driver's response for each repeat, the summed capture, a band and a seed. Out: the delay with its repeat spread, the polarity with its margin, and the residual. Every measured delay that code shows or commits comes from it.
2. **The band comes from the crossover.** The fit band is the overlap band of the two drivers at the declared corner and slope, cut at each capture's trusted floor. There is no fixed band. When the cut band does not hold the corner frequency, there is no fit: the result is "needs a measurement", with the numbers.
3. **It always runs.** When a round has the captures, the fit runs, also when a timing is saved. The round keeps each repeat's delay and polarity. With a saved timing the fit does not replace it: the answer shows both, and their difference against the spread.
4. **Each other producer keeps one role or goes.**
   - The GCC-PHAT estimate is the seed of the search. Answers call it a seed.
   - The flattest-sum search is deleted. With no summed capture there is no estimate: the answer names the measurement to make.
   - The saved timing is the applied state.
   - The reverse-null landscape is a prediction view. Its axis is an offset, not a DSP delay, and it says so.
   - A pin in the document is the model's decision. It wins over every measured value.
5. **The commit rule has one owner.** With no pin and no saved timing, a fresh fit becomes the timing only when its polarity margin is above its repeat spread and it stays in the seed's lobe. For a document that pins another value, the same numbers are an advisory (ADR-0461), not a refusal.

## Consequences

- A speaker whose crossover is not near 2 kHz gets a fit in the band where both drivers play.
- On a new measurement the committed delay can differ from the old code's by the effect of the band. On the replayed round the change was about 10 µs.
- The hard limits do not move: a DSP delay stays within 0 to 20 ms at the candidate and at the emitter.
- The rear (cardioid) path shares the GCC-PHAT function. It stays byte-identical.
- One hardware session must show a fit whose margin is above its spread on a healthy speaker (the owner's list, issue #6407).
- A following change adds `jts-tune fit alignment` (the ready `alignment` section with these numbers), the advisory of decision 5 for a pin that differs from the fit, the label on the landscape view's axis, and makes the timing "next action" a hint.
