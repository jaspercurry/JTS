# ADR-0501: A clean stop of CamillaDSP or outputd is started again

- **Date:** 2026-12-25
- **Status:** Accepted. Amends (partial) [ADR-0487](0487-one-resiliency-protocol.md) decision 2 (the
  sweep starts `failed` units only) and decision 4 (the list of deliberate parks).
- **Context:** Some owners stop a core unit on purpose for a moment: a fan-in restart stops CamillaDSP,
  a topology save stops outputd, and an install stops both. If the owner dies before its start, the
  unit is `inactive`. It is not `failed`, so `Restart=` and the sweep of ADR-0487 do not see it, and the
  music stays off until a reboot, a hardware event or the next source change. Issue #3639 is this fault:
  a recover script was killed between its stop and its restore. A start of outputd alone is not enough:
  a topology save that dies leaves a muted graph in CamillaDSP's memory.
- **Decision:**
  1. The sweep of `jasper-recover` also looks at `jasper-outputd` and `jasper-camilla`. When one is
     enabled and has been `inactive` for 180 s, the sweep restarts CamillaDSP one time per pass. The
     `Wants=` of that unit start outputd and the hardware reconcile, the topology gate runs again, and
     the graph is loaded from the statefile.
  2. These stops stay stopped, and each names what ends it: a refusal of the topology gate
     (ADR-0283), outputd's exit-78 park record (ADR-0409), and no recognized DAC (the hardware
     reconcile stops outputd and writes the `fake` backend; udev brings it back). A disabled unit is
     also left alone. While an install runs, the sweep does nothing: no `failed` unit is started either.
  3. No park record is written, because the unit did not fail. The line is
     `event=recovery.retry unit=<unit> from=stopped`, or `recovery.retry_refused`.
- **Consequences:** The music comes back 3 to 7 minutes after such a stop. A killed install is not
  healed: only fan-in, CamillaDSP and outputd come back. mux, the renderers and voice, which the install
  also stops, stay off until something else starts them: the next deploy or a reboot. A person who stops
  one of these units to look at the box must stop `jasper-recover.timer` first. ADR-0349 rejected a
  watcher for CamillaDSP "stopped", and that stands: its case was the gate's refusal, which only the
  doctor reports, and its cost was a second watcher. This rule adds a case to the sweep that exists.
  fan-in is not in the list: nothing stops it alone, and CamillaDSP's `Wants=` starts it. The renderers,
  mux and voice are not in the list either: they have owners that turn them off for good. Rejected:
  `Upholds=` (it restarts a deliberate park, ADR-0487), and a start in each owner's exception path (a
  killed process runs none).
