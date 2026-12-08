# ADR-0452: The path door refuses a graph file it cannot read

- **Date:** 2026-12-08
- **Status:** Accepted. Supersedes in part
  [ADR-0313](0313-the-camilla-controller-refuses-a-graph-that-breaks-the-hearing-ceiling.md): its
  clause "an unreadable path is disclosed (`camilla.graph_admission_unreadable`, WARNING) and
  proceeds, because CamillaDSP's own load fails loudly there and a read race must not invent a
  verdict". The rest of ADR-0313 stands.
- **Context:** ADR-0313 let `CamillaController.set_config_file_path` hand CamillaDSP a file the
  door could not read, and `dsp_apply`'s validator did the same. CamillaDSP runs as root; the
  Python daemons run as `jasper-web` or `jasper-control` in group `jasper`. So the one case where
  the door cannot read and CamillaDSP can is the case where a graph with any limit, or none, loads
  unchecked (non-negotiable 1). Every caller hands the door an absolute path to a graph the calling
  process wrote or classified, in group-`jasper` folders, with atomic writes. Boot does not use the
  door: CamillaDSP reads its own statefile. The audit finding is MS-08 in the 2026-12-08 cleanup
  campaign's measurement-safety review.
- **Decision:** A graph file the door cannot read or decode does not load. `set_config_file_path`
  and `dsp_apply`'s apply gate refuse it with `VolumeLimitViolation`, code
  `volume_limit_missing`, through the same path as a missing or positive limit: `camilla.graph_refused`
  at ERROR, `False` to a best-effort caller, a raise otherwise.
- **Consequences:**
  - A refusal costs nothing on a healthy box: every real path is readable by the daemon that loads it.
  - A rollback to a prior graph that was deleted now ends as a refusal instead of a CamillaDSP load
    failure. The caller sees the same outcome (`rollback_succeeded=False`).
  - The door keeps the `camilla.graph_admission_unreadable` WARNING (path, error type), so a log
    tells an unreadable file from one with no limit; both carry code `volume_limit_missing`.
  - Rejected: a new refusal code for an unreadable file. The fact the door needs is the same, a limit
    it cannot prove, and one code keeps the callers' handling unchanged.
