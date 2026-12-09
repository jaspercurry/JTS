# ADR-0454: The measurement gate ends at the declared first bounce

- **Date:** 2026-12-09
- **Status:** Accepted. Supersedes no ADR: the reflection detector, its classification ledger and
  the gate disclosure came from issues #1966, #1969, #1983 and #2103, before this series. Clarifies
  [ADR-0366](0366-one-pose-model-a-level-found-at-the-pose-and-a-band-stated-from-it.md) §3:
  "the reflection search bound (`SEARCH_T_MAX_MS`)" is now the gate itself, not a search ceiling.
- **Context:** The gate window ended at the earlier of a detected reflection and the search bound.
  The cleanup plan assumed the detector never changed a reading. That was false: it fired on 36 of
  738 banked curve gate records in the September jts3 campaigns.
- **Decision:**
  1. The gate window ends at the search bound: the declared geometry's first bounce, or 7 ms when
     no room is declared (`gating.search_bound_ms`).
  2. The detector, the ledger and the disclosure document are deleted.
  3. A gapped capture is the capture-overrun fault's concern, not the gate's.
- **Evidence** (replay of the banked rounds):
  - None of the 36 firings is a confirmable room reflection. 18 are on capture-overrun takes, all
    unselected; the detected time moves by up to 2 ms when the same take is analysed again. 12 are
    woofer arrivals 0.96 to 1.69 ms after the direct sound, earlier than any room path of that rig
    (the earliest, the wall behind the speaker, is 2.91 ms, ADR-0427). 6 are summed takes at 4.3 ms
    that match no modelled path.
  - The detector stayed quiet on 702 records while the 2.91 ms back-wall bounce sat inside every
    7 ms window. On a smooth woofer model it misses a reflection at -12 dB or weaker. It fires on
    ringing with no reflection: a Q 2 resonance at 400 Hz gives a 1.44 ms window.
  - When it fired, 88% to 100% of the woofer passband fell below the trusted floor. On the 13 July
    woofer captures (a real, repeating arrival at 1.28 ms) the old gate pushed the fit into 2020 to
    2825 Hz with three Q 8 cuts (-10.5, -10.5, -7.5 dB). The search-bound gate gives 367 to 2077 Hz
    with two mild cuts (-3.9 dB at 422 Hz, -3.4 dB at 1004 Hz); its comb in the newly trusted band
    is 4.1 dB peak to peak, inside the 3.5 to 5.4 dB that clean September takes show.
  - None of the 493 banked campaigns declared a room: every take ran on the 7 ms default. For that
    rig a declared geometry gives a 2.91 ms gate and an 860 Hz trusted floor.
  - Where the detector did not fire, the old and new gates are identical.
- **Consequences:**
  - A take the detector used to shorten now reads the search-bound window.
  - The operator declares the rig with `jasper-declare-geometry set` to get a gate from known
    distances.
  - The geometry model holds the room's walls, floor and ceiling only. An arrival from a surface
    under the speaker or from the cabinet itself (seen at 1.0 to 1.7 ms on the woofer) comes before
    the declared first bounce, so it is inside the gate. The old detector ended the window at it on
    some takes and not on others. To keep it out of a reading, remove the surface.
  - Old banked rounds with `floor_source: measured_reflection` still load; the field is display only.
  - Open measurement questions, for a real session: what the woofer's 1.25 ms (0°) / 1.6 ms (20°)
    arrival is (move the mic 10 to 15 cm in height; absorb or move the surface under the speaker:
    if the delay moves, it is external); what the 4.3 ms arrival on summed takes is; whether the
    2.91 ms back-wall bounce shows in the energy-time curve once the rig is declared.
  - Rejected: keeping only the rule "a detected reflection ends the window". It brings back the
    pose-dependent loss of 88% to 100% of the woofer passband and still misses the back wall.
