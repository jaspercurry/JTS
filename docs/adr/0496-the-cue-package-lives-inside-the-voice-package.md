# ADR-0496: The cue package lives inside the voice package

- **Date:** 2026-12-16
- **Status:** Accepted
- **Context:** `jasper/cues/` was a top-level package. It imports the voice
  package five ways at module level: the voice config and the provider catalog
  (to build the cue TTS backend), the earcon recipe, the assistant loudness
  measure and the TTS playout. The voice package imports it back: the daemon,
  the wake loop and the assistant output use the cue manager and the registry,
  and the provider catalog names the cue generator classes. So `cues` and
  `voice` were a two-way package pair, and the layers contract could not rank
  `cues`. There is no lower owner for the five facts that `cues` reads: the
  config, the catalog, the loudness measure, the playout and the earcons are
  the core of the voice package. Every other importer of `cues` (the doctor,
  the AEC bridge entry point, one control handler) is ranked above `voice`.
- **Decision:** The cue package is a sub-package of voice:
  `jasper/voice/cues/` (`cli.py`, `factory.py`, `generator.py`, `manager.py`,
  `park.py`, `registry.py`), moved whole. Its init file holds a docstring only
  (ADR-0494). The `jasper-cues` command keeps its name. This replaces the
  `cues` line of the ADR-0489 package map: `cues` is no longer a top-level
  package. The cue registry that AGENTS.md non-negotiable 6 names is now
  `jasper/voice/cues/registry.py`; the rule itself does not change. The owner
  approved the fold on 2026-12-16.
- **Consequences:** The two-way package pair `cues`–`voice` is gone
  (6 pairs before, 5 after), and the layers
  contract's not-ranked list holds only the tuning engine (`active_speaker`,
  `sound`). The function-local import of the cue factory
  in `voice/assistant_loudness.py` stays function-local: hoisted, it fails at
  import time, because the factory imports the voice config and the cue
  manager, and both import the loudness module. A package ranked below `voice` cannot play a cue by import: the
  AEC bridge's park cue stays at the bridge's entry point, above `voice`. The
  content hash of every registered cue is the same before and after the move,
  so an install renders no cue again. Rejected: move the config, the catalog,
  the loudness measure, the playout and the earcons down under `cues` (the
  core of voice would sit in the wrong owner); move only part of `cues` up
  (two of the five imports stay); inject the five facts into `cues` (five
  injection points for one caller).
