# ADR-0450: The XVF3800 chip is the only echo canceller

- **Date:** 2026-12-08
- **Status:** Accepted
- **Context:** Chip AEC armed only when the output DAC was on an approved list
  (`jasper/chip_aec/policy.py`, designed in
  `docs/historical/chip-aec-dac-portability-2026-06.md`) and a delay constant K
  was banked or shipped. Every other 6-channel XVF ran software AEC3 as the
  ADR-0101 disclosure, and a `xvf_chip_aec_testing` profile existed only to
  pass the DAC gate. That kept a second echo canceller, its build and its
  status vocabulary alive for boxes the owner never runs. The owner ruled that
  the chip is the only canceller.
- **Decision:** A 6-channel XVF3800 with a validated beam plan always runs
  chip AEC; the output DAC never gates it. `jasper-aec-init` takes the
  per-unit banked K, else the shipped hardware-class row, else
  `CHIP_AEC_SYS_DELAY_DEFAULT`; on the default the chip is armed and the
  alignment record is `disclosed_stale` with the action to run
  `jasper-aec-commission`. An unproven delay is a disclosure, never a park and
  never another engine. While outputd has not loaded its declaration
  (`outputd_env_stale`) aec-init leaves the chip bypassed and the mic stays on
  the chip beam lane, disclosed, with no echo cancel. The bridge start in the
  same reconcile pass re-runs the failed init unit through its `Wants=`; when
  that run also fails, the chip stays bypassed until a later trigger: a udev
  event, an audio-hardware pass, an install, a boot, or `OnFailure=` when the
  init unit fails outside a reconcile pass. A chip bring-up fault with the mic
  present (aec-init, the bridge, or the outputd restart fails) degrades to the
  direct mic under a `fault` record; it never parks. A 2-channel XVF, an XVF
  with no beam plan, or any other microphone runs direct with no echo cancel,
  disclosed. `auto` never resolves to software AEC3. Software AEC3, DTLN and
  their build are deleted by the PRs that follow. The remote keeps its own
  microphone.
- **Consequences:** Supersedes in part ADR-0101 (its "chip-AEC-or-disclose"
  is now "chip on the default delay, disclosed", not a software fallback),
  ADR-0170 (the `xvf_chip_aec_testing` profile is gone), and ADR-0132 (its
  AEC3 and DTLN wake legs go with their engines in the follow-up PRs). The
  `chip_aec_bringup_failed` park code is gone: only an absent mic parks
  (ADR-0340), so no cue is needed for a chip fault. Doctor warns on
  `disclosed_stale`; a bridge that should run and does not still fails. Echo
  cancel quality on a DAC whose K was never measured is unproven until
  `jasper-aec-commission` runs: the default is causal only when that DAC's
  output plus acoustic latency is at least the reference queue plus USB-out
  latency minus 37 samples. Open items: nothing at runtime measures real
  cancellation, and the same-pass re-run of a bypassed init is systemd
  semantics not yet proven on hardware. Rejected: keeping software AEC3 as the
  fallback for unapproved DACs (a second canceller to build and test for
  hardware nobody runs).
