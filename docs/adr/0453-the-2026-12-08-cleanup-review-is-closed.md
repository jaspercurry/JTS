# ADR-0453: The 2026-12-08 clean-up review is closed

- **Date:** 2026-12-09
- **Status:** Accepted. Supersedes in part
  [ADR-0185](0185-latency-is-monitored-and-adapted-never-certified.md): its
  "Measured, on demand" bullet. #6325 deleted `jasper-route-latency-harness`.
  Amends [ADR-0456](0456-live-talk-over-is-measured-before-it-flushes.md)
  decision 5: stage 2 landed on the owner's order (#6370) before the
  `barge.live_talkover` lines were read.
- **Context:** The review
  [`docs/audits/2026-12-08-cleanup-review.md`](../audits/2026-12-08-cleanup-review.md)
  was taken at `8e7cc62d8`. The owner asked for the whole plan to run and
  ruled on the open rows. By `610b1aba4`, 76 pull requests had merged (#6322
  and its revert #6350 among them): 1,443 files, +15,094 / −176,415 lines.
  The report's last section lists the rows that proved wrong. The rest of
  the work waits for a lab speaker, for hardware, or for the owner.
- **Decision:** The review is closed. These owner rulings stand:
  1. The XVF3800 is the one wake microphone, and its chip is the only echo
     canceller. Software AEC3, DTLN and their C++ build are deleted. Another
     microphone runs with no echo cancel. ADR-0450; #6320, #6334, #6349.
  2. There is one audio input path, picked from the hardware. ADR-0458;
     #6375, #6377.
  3. One reader answers "is echo cancel on":
     `AlignmentHealth.echo_cancelling` in `jasper/chip_aec/health.py`. #6382;
     the doctor reads the same record (#6386).
  4. The wake corpus recorder and the wake training tools are deleted
     (#6317). A custom wake model starts again from git history.
  5. OpenAI Live stays (#6350 reverts #6322). A cleanup that keeps the
     feature is allowed (#6376). The talk-over cut is on: ADR-0456 stage 2,
     #6370.
  6. The remote button keeps its own Bluetooth microphone (report row M-11).
  7. The dual Apple DAC stays; only its cruft goes (#6346, #6357).
  8. The system, chat and Bluetooth web servers fold into `jasper-web`
     (#6362, #6387; both wait for a lab proof).
  9. Multiroom (report rows P-15, P-17) is parked: its code stays and gets
     no work. The pair-sync page and its HTTPS and CA stack are deleted
     (#6319).
  10. Cardioid is out of scope: no cardioid file changed. The frozen file
      set, the open findings (A-01, A-02, A-09) and the notes for a
      measured method stay in the report's "Cardioid" section.
  11. The scope was deletion of cruft. Acoustic method changes (A-03, A-04,
      A-07 to A-10, S-09) wait for a later program.

  The campaign's other decisions have their own records: ADR-0451 (LAN
  trust), 0452 (path door), 0454 (gate), 0455 (mux volume), 0456 (Live
  talk-over), 0457 (old doc folders), 0459 (transit). What is left (held
  pull requests and the chain behind them, owner calls, hardware proofs,
  follow-ups) is on issue #6391, labelled `audit` and
  `audit-2026-12-08`, per ADR-0284.
- **Consequences:**
  - A delete of a selectable option first reads each speaker's stored
    choice. Two rows failed this check: Live (M-12) was the owner's stored
    provider, and the USB microphone export (M-13) is on and running on the
    owner's speaker.
  - No stored shape is migrated. Candidates banked before #6331 refuse, so
    the new cabinet's first tune starts from a fresh setup.
  - With the talk-over cut on, a false arm from echo can cut 0.25 to 0.55 s
    of an answer (ADR-0456 consequences). The owner judges it by ear. The
    first knob is to need two quiet output deltas, not one.
  - The report stays frozen. Its "Corrections found during the work"
    section is its one landing appendix (`docs/audits/README.md`).
  - Rejected: a live status column in the report, or in this ADR
    (ADR-0284).
