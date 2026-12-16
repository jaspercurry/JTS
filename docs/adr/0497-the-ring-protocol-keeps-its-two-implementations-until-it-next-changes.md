# ADR-0497: The ring protocol keeps its two implementations until it next changes

- **Date:** 2026-12-16
- **Status:** Accepted
- **Context:** The shared-memory ring protocol exists twice: a C core inside
  the ALSA plugin (`c/jts-ring-ioplug/jts_ring_shm.c`) and the Rust crate
  `rust/jasper-ring`. No ADR explained the two copies. The architecture review
  of 2026-12-14 (row A-8) proposed one implementation: the C plugin links the
  Rust crate through a C ABI. A spike (branch `claude/arch-a8-spike-one-ring`)
  proved that path: a 14-function C ABI over the Rust core; 11 protocol-core
  cases of the C test file pass against it on macOS and on Linux; C and Rust
  interoperate in both directions; one writer lock holds across both
  languages; no entry point can panic on caller input; the hot path allocates
  nothing. The spike also measured the gain and the cost. Gain: about 3,000 to
  3,400 lines less, of which production code is about 1,150 lines of C less
  and 400 lines of Rust more; the rest is C tests whose cases exist in Rust.
  History: the C core has not changed behaviour since 2026-08-20, and no
  commit ever fixed a drift between the two copies. Cost: Rust code would run
  inside the CamillaDSP process (the plugin grows from about 40 KB to about
  320 KB, and a Rust abort would take CamillaDSP down; the C core has no abort
  path); the installer's plugin build becomes cargo plus `cc`, with unknown
  build time and memory on the 415 MB board; writers gain the Rust
  stuck-reader demotion; the Rust warning lines need a sink inside the host
  process; every proof earned with the C core becomes disclosed-stale; the
  step needs a lab proof on every ring and a 24-hour soak.
- **Decision:** The two implementations stay. The one-implementation step is
  parked, not rejected. It is taken up again when the ring protocol next needs
  a change that must be made in both copies: that is the first time the two
  copies cost real work, and the owner decides then. The proven path is the
  spike's, in three parts: (1) the Rust writer gains the lock and the
  accessors the plugin needs; (2) an FFI crate, the plugin on handles, the
  installer build, a lab proof on every ring and a soak; (3) the C core and
  its tests go. The spike branch is kept as the reference; its pull request is
  closed without a merge. The owner decided this on 2026-12-16.
- **Consequences:** The repo keeps about 3,000 lines that a later step can
  delete. The C test file and the Rust tests stay the two pins of one
  protocol. Known differences between the copies stay; none is a live bug: the
  C writer has a lock and a heartbeat guard that the Rust writer lacks by
  design; the C writer has no stuck-reader demotion; C clears the owner pid
  with a load and a store where Rust uses a compare-and-swap.
  No renderer opens a ring device (renderers play to snd-aloop lanes; the
  plugin runs inside CamillaDSP, snapclient and the doctor's probes), so the
  ring-code comments that named a renderer as a ring's writer now name a
  writer; the writer lock they explain still guards those writers.
  Rejected: do the step now (the highest-risk step of the cleanup for about
  0.5 % of the code, with no drift to fix); reject it for good (the path is proven and the deletion is real).
