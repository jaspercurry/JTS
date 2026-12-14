# ADR-0481: One rear document drives the rear stage of every side

- **Date:** 2026-12-14
- **Status:** Accepted. Supersedes (partial)
  [ADR-0318](0318-rear-calibration-separates-acoustic-targets-from-electrical-settings.md) line 12-13:
  "One document describes one cabinet. ... stereo has two documents."

Part of the cardioid plan (issue #6464).

## Context

A stereo cardioid speaker is two identical cabinets: two times (front woofer, rear woofer,
tweeter), six outputs. Such a layout saved, but every rear door accepted one mono cabinet only. So
both rear woofers stayed muted for ever.

The doors also gave different answers. The emitter refused a mono cabinet with a local subwoofer;
the program list offered the rear program there. The program list offered the rear program on a
stereo layout where only one side was a cabinet; the emitter refused it. No ADR gave a reason for
the subwoofer exclusion: it came with the first "exactly three outputs" shape check. The stage acts
on its cabinet's three channels only and passes every other channel through, so a subwoofer
channel changes nothing in it.

The cancellation is a property of the cabinet, not of the room (ADR-0479 context 4). The cabinets
of one speaker are the same.

## Decision

1. **One rear document drives the rear stage of every side.** The stage is compiled once per side
   from the same document, with that side's front woofer, rear woofer and tweeter
   (`rear_calibration.compile_rear_stages`). The stages run one after the other, in channel order.
   There is no per-side rear document.
2. **One predicate.** `speaker_layout.cardioid_cabinets` answers "is this a cardioid speaker":
   every main side is a cabinet. A subwoofer output is not a side and changes nothing. The emitter,
   the saved-topology reader (`output_contract.rear_cabinets`), the candidate door, the preview and
   the program list all ask it. A stereo layout where one side is not a cabinet is not a cardioid
   speaker.
3. **A local subwoofer is not a side, and it is on the direct path.** The direct path is every
   output that is not a rear woofer, so the subwoofer output takes the same all-pass sections as
   the front woofers, once (it rides the first cabinet's direct all-pass step). Without them, the
   worked cabinet's sections (100 Hz and 340 Hz, Q 0.707) turn the front woofer by -135 degrees at
   60 Hz and -183 degrees at 80 Hz against the subwoofer, and a sub crossover aligned without the
   stage sums to a dip of 8 to 30 dB.
4. **The graph verifier proves every side's stage**, recompiled from the saved document. A graph
   where one side's stage is missing or differs is refused.
5. **The headroom charge does not change.** It reads the emitted graph per output. The sides do not
   sum electrically, so two stages charge what one does. An all-pass has magnitude 1 and charges
   nothing.
6. **The On/Off comparison** mutes the rear stage of every side for Off and plays every side for On.
7. **Not here:** a take that plays one side alone (side solo). Those refusals stay.

## Consequences

- A stereo cardioid speaker with a rear document plays both rear woofers. Each rear woofer keeps
  the same per-driver chain as its front woofer: crossover, linearization, protection, limiter.
- A cardioid speaker with a local subwoofer plays its rear woofers, and the subwoofer keeps its
  phase relation to the front woofers.
- The graph for a document on a speaker with no subwoofer is byte-for-byte what it was.
- `layout_choices` still reports "cardioid" when any rear output exists. It echoes the operator's
  choice back to the setup page, which is a different question from "can the stage play".
- **Rejected for now: a document per side**, for rooms where the two cabinets sit differently
  against the wall. The wall is not in the cancellation. If a room ever needs it, it is a new
  decision.
