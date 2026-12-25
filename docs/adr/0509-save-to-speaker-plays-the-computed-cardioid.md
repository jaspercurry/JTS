# ADR-0509: "Save to speaker" plays the computed cardioid when the cabinet sizes are known

- **Date:** 2026-12-25
- **Status:** Accepted. Supersedes in part
  [ADR-0436](0436-the-cardioid-default-one-pair-take-then-one-seat-trial-against-the-rear-off-base.md) §4:
  "So on a first build the base is rear off".
- **Context:** A person who builds a cardioid speaker gave its layout and drivers on `/sound/speaker/`,
  and "Save to speaker" then left the rear woofer muted. To hear a cardioid they needed three
  `jts-tune` commands. The recipe of [ADR-0479](0479-the-cardioid-is-computed-from-the-cabinet.md) needs no
  microphone, only the cabinet's outside width, height and depth and the toe-in. But the declared
  geometry took no cabinet size without two heights and a microphone distance, which are facts of a
  measurement. Found by the whole-codebase review of 2026-12-25 (FLOWS-01, FLOWS-06).
- **Decision:**
  1. **The declared tune holds the computed rear stage.** On a cardioid layout, `candidate_from_design_draft`
     adds the recipe of the declared cabinet, with no brief and no take. It is the one builder of the
     declared tune, so the page's save, a run's base and `apply --reset all` on a lost tune agree.
  2. **A gap never refuses a save.** When the geometry is absent, lacks a size or cannot be read, the rear
     woofer stays muted, and the page names the missing sizes. The page says if the cardioid is on, and
     that it is computed, not measured.
  3. **The cabinet is declared without the microphone facts.** The two heights and the distance are
     optional. Without them no first bounce is derived, and a run asks for them as before.
  4. **The seat trial's rear-off reference is always a saved copy** with `rear_muted: true`
     ([ADR-0483](0483-rear-off-is-the-same-rear-document-muted-and-charged-as-if-it-plays.md)), on a first build too.
  5. **A pair with nothing applied keeps the rear muted.** Each later proof of a paired graph reads its
     rear stage from the applied record alone.
- **Consequences:** The declared tune's fingerprint now moves when a cabinet size, the toe-in or the
  number of sides changes. An applied tune does not change by itself: the page and `status` disclose
  `rear_basis_stale`. Hearing and driver limits do not move: the save goes through the same graph proof,
  limiters and headroom charge as `fit rear`, and the recipe's charge is 0 dB for cabinets up to 3 m.
  The numbers are from a model until a real cabinet is measured (#6407 items 1 to 4).
  Rejected: a separate "Turn on the cardioid" button (one more step for the default that a cardioid
  layout asks for), and a refused save when a size is missing (it blocks the front woofer and the tweeter).
