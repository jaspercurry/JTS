# ADR-0527: outputd has one park record, and its start gate is an empty marker

- **Date:** 2026-12-26
- **Status:** Accepted. Supersedes (partial)
  [ADR-0409](0409-outputds-stop-hook-only-records-the-park.md): the stop hook writes a marker, not a
  record. Applies decision 7 of [ADR-0487](0487-one-resiliency-protocol.md) to outputd.
- **Context:** ADR-0487 asks for one park record with one schema, one directory and one reader. outputd
  had two for one stop on exit 78. Its stop hook wrote `key=value` text to
  `/run/jasper-outputd-failure-reconcile.park`, and the sweep of `jasper-recover` then wrote
  `/run/jasper-park/jasper-outputd.service.json`. Each had its own reader and its own doctor row. The
  first file is also the start gate of the unit (`ConditionPathExists=!`). That gate is necessary: it
  stops a start through a dependency before systemd counts it toward `StartLimitAction=reboot`.
- **Decision:**
  1. The park record of outputd is the record that `jasper-recover` writes, as for each other unit.
     `jasper.platform.park_record` reads it.
  2. The gate file keeps its path and is an empty marker. The stop hook writes it on exit 78, as a new
     file each time. No code reads its content.
  3. Only a hardware pass opens the gate, after its repair and only for the marker that it found at its
     start. The `--changed` check of the pass runs it while the marker exists.
  4. `jasper-unpark` takes no arguments. It shows the record and starts the hardware pass.
- **Consequences:** The copy of the last ended park (`.last`), its reader, and the outputd reason codes
  for a parked, a stale and an earlier park are deleted. `event=recovery.recovered` in the journal says
  that a park ended and how long it was. The record comes up to 3 minutes after the stop, because the
  sweep writes it. A hardware pass or an install can run `reset-failed` on the parked unit, which then
  reads `inactive`. So the sweep records outputd while the marker exists and the unit is `inactive`, and
  the doctor fails the unit at once when it is failed, or when the marker exists and it does not run.
  outputd cannot reach READY while the marker exists, so its `ExecStartPost=` and the installer step that
  removed an old marker are deleted too. Rejected: `OnFailure=jasper-recover@` on outputd, for a prompt
  record. That hook is for a unit with a class action (ADR-0487 decision 2), and it would run at each
  crash that the restart burst absorbs. Rejected: the JSON record as the gate. A record of a crash would
  then stop the retry of the sweep.
