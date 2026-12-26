# ADR-0530: A take verdict has no capabilities list and no delay check

- **Date:** 2026-12-26
- **Status:** Accepted. Amends [ADR-0299](0299-one-evidence-manifest-per-run.md): the facts of a take
  no longer list its capabilities. [ADR-0395](0395-the-run-manifest-keeps-pointers.md) already keeps
  those facts on the take's record.
- **Context:** A take's stored verdict held two things that said nothing true and useful. One was
  `capabilities`, four yes-or-no values (`magnitude`, `mic_level`, `delay_estimate`, `level_solve`)
  that no code read. The other was the evidence key `delay_physically_plausible`. The run gave the
  check no delay bounds, so the key was true for every delay.
- **Decision:**
  1. `TakeVerdict` has no `capabilities`. The assessment keeps the two facts it needs, a solved level
     and a readable magnitude, as local values.
  2. The evidence has no `delay_physically_plausible`. The delay bounds of the declared preset limit
     the search of the timing fit (`program_analysis/summed_fit.py`). The verdict keeps
     `alignment_status` and `delay_us`, which are measured.
- **Consequences:**
  - The record of a new take has one key less and one evidence key less. No fault, next step, gain or
    charge changes.
  - Records on a speaker keep the old keys. No code reads them, and no identity of a take, a set
    or a round includes them.
  - The gains a verdict starts from come from the program that played, never from a separate argument.
  - Rejected: give the delay bounds to the assessment. Nothing would read the answer.
