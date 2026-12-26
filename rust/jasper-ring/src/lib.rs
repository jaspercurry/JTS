// SPDX-FileCopyrightText: 2026 Jasper Curry
//
// SPDX-License-Identifier: Apache-2.0

//! SPSC ping-pong SHM frame ring: the Rust reader ([`RingReader`]), the Rust writer
//! ([`writer::RingWriter`]) and the shared header, seq and geometry logic.
//! `c/jts-ring-ioplug/` is the second implementation of the same protocol (ADR-0497).
//! [`layout`] owns the header numbers and the drift check between the two.
//!
//! # SHM contract v1 (`/dev/shm/jts-ring/*.ring`)
//!
//! One file per ring, deliberately NOT under a systemd `RuntimeDirectory`: the file
//! must survive a daemon restart. tmpfs loses it at a reboot; whichever side opens
//! first recreates it.
//!
//! `file_size = HEADER_BYTES + n_slots * slot_bytes`,
//! `slot_bytes = period_frames * channels * bytes_per_sample`. Validated with `fstat`
//! before use.
//!
//! ## Header ([`HEADER_BYTES`] = 128, all fields little-endian, 8-byte aligned)
//! | offset | field | type | semantics |
//! |---|---|---|---|
//! | 0  | magic | u32 | [`MAGIC`] `0x4A52494E` ("JRIN" LE). Written LAST during init, Release. Attach validity gate. |
//! | 4  | version | u32 | [`VERSION`] = 1 |
//! | 8  | rate | u32 | [`jasper_pcm::SAMPLE_RATE`] = 48000 |
//! | 12 | channels | u32 | 2..=8 ([`MAX_RING_CHANNELS`]) |
//! | 16 | sample_format | u32 | 1 = S16LE ([`SAMPLE_FORMAT_S16LE`]), 2 = S32LE ([`SAMPLE_FORMAT_S32LE`]) |
//! | 20 | period_frames | u32 | frames per slot |
//! | 24 | n_slots | u32 | 2 (min ping-pong)..=16 ([`MAX_N_SLOTS`]) |
//! | 28 | _pad | u32 | zero |
//! | 32 | writer_epoch | atomic u64 | ++ (Release) per writer attach; reader counts `epoch_resets` on change |
//! | 40 | write_seq | atomic u64 | total slots PUBLISHED, monotonic across epochs for the file's lifetime |
//! | 48 | read_seq | atomic u64 | total slots CONSUMED; reader owns it WHILE LIVE, the writer may advance it only on the free-run path (see below) |
//! | 56 | writer_pid | atomic u64 | 0 = detached; set on attach, cleared on clean close |
//! | 64 | writer_heartbeat_ns | atomic u64 | CLOCK_MONOTONIC ns, relaxed store per publish/wait tick |
//! | 72 | reader_pid | atomic u64 | 0 = detached |
//! | 80 | reader_heartbeat_ns | atomic u64 | relaxed store once per reader period (even on empty reads) |
//! | 88 | futex_word | u32 (reserved) | zero in v1 |
//! | 92..127 | reserved | bytes | zero |
//! | 128 | slots[0..n_slots] | payload | slot i at `128 + i*slot_bytes` |
//!
//! ## Ownership & transfer discipline (SPSC ping-pong)
//!
//! `slot_index(seq) = seq % n_slots`. Invariant:
//! `read_seq <= write_seq <= read_seq + n_slots`.
//!
//! **Writer publish** (slot `W = write_seq`; C `jts_ring_writer_publish` and
//! [`writer::RingWriter`] do the same):
//! 1. `R = load(read_seq, Acquire)`; require `W - R < n_slots` (space). The Acquire
//!    pairs with the reader's Release of `read_seq`, so the payload stores cannot be
//!    reordered before the reader has finished copying that slot out.
//! 2. memcpy payload into slot `W % n_slots` (plain stores).
//! 3. `store(write_seq, W+1, Release)`: a reader whose Acquire load observes
//!    `write_seq > W` observes the complete slot payload.
//!
//! **Writer free-run.** When the ring is full AND the reader is dead (`reader_pid == 0`
//! or heartbeat older than [`WRITER_LIVENESS_TIMEOUT_NS`]), the writer drops the OLDEST
//! slot: it does `store(read_seq, R+1, Release)` on the absent reader's behalf, then
//! publishes over the freed lap. This keeps occupancy bounded, so a readerless ring
//! cannot wedge the writer. The Rust writer also takes this path for a stuck reader
//! (see [`writer`]). It is the ONLY path on which a writer touches `read_seq`.
//!
//! **Reader consume** (NEVER blocks, [`RingReader::try_consume_slot`]):
//! 1. `W = load(write_seq, Acquire)`; `R = local read_seq`.
//! 2. `W - R > n_slots` -> `R = W`, `reader_resyncs++`.
//! 3. `W == R` -> [`SlotRead::Empty`] (caller emits silence).
//! 4. copy slot `R % n_slots` out (plain loads: the Acquire on `write_seq` ordered the
//!    payload before this read).
//! 5. `store(read_seq, R+1, Release)`: the copy-out cannot be reordered after the
//!    writer sees the slot free.
//!
//! **Torn-write safety:** while a reader is LIVE, a slot is only ever touched by one
//! side at a time (writer needs `W - R < n_slots`; reader needs `W > R`). A writer
//! crash mid-memcpy leaves `write_seq` unbumped, so the garbage slot is never readable.
//!
//! There is ONE narrow window where both sides may store `read_seq`: a reader whose
//! heartbeat went stale and which then resumes. If its stale local `R` satisfies
//! `W - R == n_slots` (so the `> n_slots` resync does NOT fire) while the writer is
//! mid-memcpy of that same slot, the reader copies out one torn slot. This is bounded
//! (at most one slot) and self-healing (the next Acquire load of `write_seq`
//! re-establishes ordering).
//!
//! ## Open transaction
//!
//! Every C or Rust opener first takes the persistent adjacent `<ring path>.open.lock`
//! flock (0660, bounded 500 ms acquisition; contention times out without touching the
//! ring). It holds the lock across existing-inode classification, the O_EXCL creator's
//! `ftruncate` + magic-last publish, conditional torn-inode reclaim, and a final
//! fd-versus-linked-path identity proof. Only under the lock, and only under the owned
//! `/dev/shm/jts-ring/` path, may an opener classify an inode whose size or magic did
//! not appear within 100 ms as crashed mid-init and unlink it. Otherwise a stale
//! reclaimer could delete a replacement another opener already initialized.

use std::fs::{File, Metadata, OpenOptions, Permissions};
use std::io;
use std::os::fd::AsRawFd;
use std::os::unix::fs::{MetadataExt, OpenOptionsExt, PermissionsExt};
use std::sync::atomic::{AtomicU64, Ordering};
use std::time::Duration;

pub mod layout;
pub mod writer;

/// Geometry/header faults cannot recover on restart.
pub fn ring_open_error_is_config_class(error: &io::Error) -> bool {
    matches!(
        error.kind(),
        io::ErrorKind::InvalidInput | io::ErrorKind::InvalidData
    )
}

pub use layout::{
    layout_json, Geometry, HEADER_BYTES, MAGIC, MAX_N_SLOTS, MAX_RING_CHANNELS, MAX_SLOT_BYTES,
    MIN_N_SLOTS, MIN_RING_CHANNELS, RING_SLOTS, RING_SLOT_FRAMES, SAMPLE_FORMAT_S16LE,
    SAMPLE_FORMAT_S32LE, VERSION,
};
pub use writer::{
    PublishOutcome, RingWriter, WriterMetrics, MAX_FULL_WAIT_TICKS, STUCK_READER_GRACE_NS,
};

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum SlotRead {
    Filled,
    /// The caller must emit silence.
    Empty,
}

/// Snapshot of the reader-side counters for STATUS. The writer's counters live in the
/// writer.
#[derive(Debug, Clone, Copy, Default, PartialEq, Eq)]
pub struct RingMetrics {
    pub attached: bool,
    pub occupancy: u64,
    pub frames_read_slots: u64,
    pub frames_read: u64,
    /// Empty reads before the first-ever filled slot (startup priming).
    pub startup_empty_reads: u64,
    /// Empty reads after at least one filled slot (steady-state slips).
    pub empty_reads: u64,
    /// Times the observed `writer_epoch` changed (writer reattached).
    pub epoch_resets: u64,
    /// Defensive resyncs when `write_seq - read_seq > n_slots` (should be 0).
    pub reader_resyncs: u64,
    pub writer_pid: u64,
    /// At the last read; u64::MAX = never.
    pub writer_heartbeat_age_ms: u64,
    /// The writer looked alive at the last read (pid != 0 AND heartbeat < 2 s).
    pub writer_alive: bool,
    pub n_slots: u32,
    pub slot_frames: u32,
}

/// Identity and liveness of the process that holds one half of the ring.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct PeerLiveness {
    /// 0 = detached.
    pub pid: u64,
    /// `u64::MAX` = never stamped.
    pub heartbeat_age_ms: u64,
    /// The pid is stamped and the heartbeat is inside [`WRITER_LIVENESS_TIMEOUT_NS`].
    pub live: bool,
}

/// Liveness window: past this heartbeat age a peer is treated as dead (the reader
/// reports `writer_alive:false`; the writer free-runs).
///
/// **The heartbeat owns OBSERVABILITY; the lock owns EXCLUSIVITY.** The C writer holds
/// an exclusive `flock` on `<ring>.writer.lock` for the life of its mapping. A
/// heartbeat is stamped on PUBLISH, so a paused writer that still owns its device looks
/// dead: `writer_alive:false` on an attached ring is NOT an invitation to take the
/// ring.
///
/// [`RingWriter`] deliberately takes no such lock: fan-in is Ring A's only writer. The
/// heartbeat alone guards that ring, which is why the C writer's attach guard still
/// consults it.
///
/// A SIGKILLed writer's flock drops with its fd, but its pid stays stamped and its
/// heartbeat frozen, so for up to this window the C guard still refuses a fresh writer.
/// A ring writer's `RestartSec` must therefore exceed it: snapclient's 3 s clears it,
/// and `jasper-camilla`'s 2 s sits on the boundary for Ring B.
pub const WRITER_LIVENESS_TIMEOUT_NS: u64 = 2_000_000_000;

/// One bounded attach budget for the creator's ftruncate + magic publish.
const MAGIC_WAIT_TIMEOUT_MS: u64 = 100;
const MAGIC_WAIT_STEP_US: u64 = 200;
const OPEN_LOCK_SUFFIX: &str = ".open.lock";
/// Suffix of the lock file whose EXCLUSIVE flock a C writer holds for the life of its
/// mapping. Nothing in this crate opens it; the C ioplug and `jasper.route.ring_assets`
/// spell it, pinned through [`layout::layout_json`].
pub const WRITER_LOCK_SUFFIX: &str = ".writer.lock";
const OPEN_LOCK_MODE: u32 = 0o660;
const OPEN_LOCK_WAIT_TIMEOUT_MS: u64 = 500;
const OPEN_LOCK_WAIT_STEP_US: u64 = 1_000;
const OPEN_MAX_ATTEMPTS: usize = 8;

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum RingRole {
    Reader,
    Writer,
}

impl RingRole {
    const fn as_str(self) -> &'static str {
        match self {
            Self::Reader => "reader",
            Self::Writer => "writer",
        }
    }
}

fn ring_event(role: RingRole, suffix: &str) -> String {
    format!("jts_ring.{}.{suffix}", role.as_str())
}

/// Open an existing ring or lock file. Never creates one.
fn open_existing(path: &str) -> io::Result<File> {
    OpenOptions::new().read(true).write(true).open(path)
}

/// One try for the exclusive lock. `false` = another opener holds it, or a signal
/// interrupted the call.
fn try_flock(file: &File) -> io::Result<bool> {
    // SAFETY: flock takes no pointer, and `file` keeps the fd open across the call.
    if unsafe { libc::flock(file.as_raw_fd(), libc::LOCK_EX | libc::LOCK_NB) } == 0 {
        return Ok(true);
    }
    let error = io::Error::last_os_error();
    match error.kind() {
        io::ErrorKind::WouldBlock | io::ErrorKind::Interrupted => Ok(false),
        _ => Err(error),
    }
}

/// Take the lock for one complete open transaction. It is held until the returned file
/// closes. The lock is a separate, persistent inode, because the ring path itself is
/// replaceable. See the module doc.
fn acquire_open_lock(path: &str, role: RingRole, mut on_wait: impl FnMut()) -> io::Result<File> {
    let lock = OpenOptions::new()
        .read(true)
        .write(true)
        .create(true)
        .truncate(false)
        .mode(OPEN_LOCK_MODE)
        .open(format!("{path}{OPEN_LOCK_SUFFIX}"))?;
    // Heal a creator's restrictive umask. A non-owner gets EPERM on a mode that is
    // already correct, and can still lock the file.
    if let Err(error) = lock.set_permissions(Permissions::from_mode(OPEN_LOCK_MODE)) {
        if error.raw_os_error() != Some(libc::EPERM) {
            return Err(error);
        }
    }
    let deadline_ns = monotonic_ns() + OPEN_LOCK_WAIT_TIMEOUT_MS * 1_000_000;
    let mut wait_reported = false;
    while !try_flock(&lock)? {
        if !wait_reported {
            on_wait();
            wait_reported = true;
        }
        if monotonic_ns() >= deadline_ns {
            log::warn!(
                "event={} path={path}",
                ring_event(role, "open_lock_exhausted")
            );
            return Err(io::Error::from_raw_os_error(libc::EAGAIN));
        }
        std::thread::sleep(Duration::from_micros(OPEN_LOCK_WAIT_STEP_US));
    }
    Ok(lock)
}

/// `(st_dev, st_ino)`: which inode a file or a path names.
fn inode_id(metadata: &Metadata) -> (u64, u64) {
    (metadata.dev(), metadata.ino())
}

fn owns_linked_path(path: &str, file: &File) -> io::Result<bool> {
    Ok(inode_id(&file.metadata()?) == inode_id(&std::fs::metadata(path)?))
}

/// A mmap'd view of the shared header + slots. Owns the mapping and the file.
struct RingMapping {
    base: *mut u8,
    len: usize,
    file: File,
    geometry: Geometry,
}

// SAFETY: the mapping is shared SPSC; its atomics carry the cross-process
// synchronization. The struct is not Sync; a single owner may move it between threads.
unsafe impl Send for RingMapping {}

impl RingMapping {
    fn header_atomic(&self, offset: usize) -> &AtomicU64 {
        // PANIC-AUDITED: every call site passes a fixed layout::OFF_* constant
        debug_assert!(offset + 8 <= HEADER_BYTES);
        // PANIC-AUDITED: the layout::OFF_* constants are 8-byte aligned by construction
        debug_assert_eq!(offset % 8, 0);
        // SAFETY: offset is within the header and 8-byte aligned, and the mmap base is
        // page-aligned. The mapping outlives the reference.
        unsafe { AtomicU64::from_ptr(self.base.add(offset) as *mut u64) }
    }

    /// Read a plain u32 header field: init-only, validated at attach.
    fn header_u32(&self, offset: usize) -> u32 {
        // PANIC-AUDITED: every call site passes a fixed layout::OFF_* constant
        debug_assert!(offset + 4 <= HEADER_BYTES);
        // SAFETY: offset within header, 4-byte read from a valid mapping.
        unsafe { std::ptr::read_unaligned(self.base.add(offset) as *const u32) }
    }

    /// An `i16` buffer of `samples_per_slot` is exactly one slot only on an S16LE ring.
    fn debug_assert_s16_typed_view(&self) {
        // PANIC-AUDITED: debug-only tripwire; fanin's wire-format tests are the real guard
        debug_assert_eq!(
            self.geometry.sample_format,
            layout::SAMPLE_FORMAT_S16LE,
            "the i16-typed slot view is only valid on an S16LE ring"
        );
    }

    fn slot_bytes(&self) -> usize {
        self.geometry
            .slot_bytes()
            // PANIC-AUDITED: the geometry is validated at attach, before any RingMapping can exist
            .expect("mapped ring geometry was validated before slot access")
    }

    fn slot_ptr(&self, slot_index: u32) -> *const u8 {
        let slot_bytes = self.slot_bytes();
        let off = HEADER_BYTES + (slot_index as usize) * slot_bytes;
        // PANIC-AUDITED: slot_index is seq % n_slots and the mapping is sized for n_slots
        debug_assert!(off + slot_bytes <= self.len);
        // SAFETY: slot_index < n_slots (caller guarantees via seq % n_slots) and the
        // mapping is sized HEADER_BYTES + n_slots*slot_bytes.
        unsafe { self.base.add(off) }
    }

    /// Stamp a writer attach and return the file-lifetime write sequence.
    pub(crate) fn attach_writer(&self) -> u64 {
        let write_seq = self
            .header_atomic(layout::OFF_WRITE_SEQ)
            .load(Ordering::Acquire);
        let epoch = self
            .header_atomic(layout::OFF_WRITER_EPOCH)
            .load(Ordering::Acquire);
        self.header_atomic(layout::OFF_WRITER_EPOCH)
            .store(epoch + 1, Ordering::Release);
        self.header_atomic(layout::OFF_WRITER_PID)
            .store(std::process::id() as u64, Ordering::Relaxed);
        self.header_atomic(layout::OFF_WRITER_HEARTBEAT_NS)
            .store(monotonic_ns(), Ordering::Relaxed);
        write_seq
    }

    /// Clear one half's pid field, but only while it still holds OUR pid: a newer peer
    /// may have stamped its own.
    fn release_pid(&self, offset: usize) {
        let ours = std::process::id() as u64;
        let _ = self.header_atomic(offset).compare_exchange(
            ours,
            0,
            Ordering::Relaxed,
            Ordering::Relaxed,
        );
    }

    fn peer_liveness(
        &self,
        pid_offset: usize,
        heartbeat_offset: usize,
        now_ns: u64,
    ) -> PeerLiveness {
        let pid = self.header_atomic(pid_offset).load(Ordering::Relaxed);
        let heartbeat_ns = self.header_atomic(heartbeat_offset).load(Ordering::Relaxed);
        if heartbeat_ns == 0 {
            return PeerLiveness {
                pid,
                heartbeat_age_ms: u64::MAX,
                live: false,
            };
        }
        // Saturating: the peer stamps concurrently, so a heartbeat taken AFTER the
        // caller sampled now_ns is age 0. An underflow would read as dead.
        let age_ns = now_ns.saturating_sub(heartbeat_ns);
        PeerLiveness {
            pid,
            heartbeat_age_ms: age_ns / 1_000_000,
            live: pid != 0 && age_ns < WRITER_LIVENESS_TIMEOUT_NS,
        }
    }

    fn reader_liveness(&self, now_ns: u64) -> PeerLiveness {
        self.peer_liveness(
            layout::OFF_READER_PID,
            layout::OFF_READER_HEARTBEAT_NS,
            now_ns,
        )
    }

    /// Copy one complete slot payload at `write_seq`. The ring core never interprets
    /// samples: it memcpys, and the format only decides how many bytes a slot holds.
    /// The caller does the Release-store of `OFF_WRITE_SEQ`.
    pub(crate) fn write_slot_bytes(&self, write_seq: u64, payload: &[u8]) {
        // PANIC-AUDITED: both callers size the payload from the attached geometry
        assert_eq!(
            payload.len(),
            self.slot_bytes(),
            "ring publish requires exactly one complete slot"
        );
        let slot_index = (write_seq % self.geometry.n_slots as u64) as u32;
        // SAFETY: slot_index is modulo validated n_slots, so slot_ptr points at
        // a mapped slot of exactly slot_bytes; the length check above pins the
        // copy to that slot. The mapping and `payload` are distinct allocations,
        // so the regions cannot overlap.
        unsafe {
            let dst = self.slot_ptr(slot_index) as *mut u8;
            std::ptr::copy_nonoverlapping(payload.as_ptr(), dst, payload.len());
        }
    }
}

fn i16_samples_as_bytes(samples: &[i16]) -> &[u8] {
    // SAFETY: `i16` has no padding and no invalid bit patterns, and `u8` has alignment
    // 1. The returned borrow is tied to `samples`.
    unsafe {
        std::slice::from_raw_parts(
            samples.as_ptr() as *const u8,
            std::mem::size_of_val(samples),
        )
    }
}

fn i16_samples_as_bytes_mut(samples: &mut [i16]) -> &mut [u8] {
    let bytes = std::mem::size_of_val(samples);
    // SAFETY: as above; the `&mut` borrow rules out an aliasing `[i16]`, and every byte
    // pattern is a valid `i16`.
    unsafe { std::slice::from_raw_parts_mut(samples.as_mut_ptr() as *mut u8, bytes) }
}

impl Drop for RingMapping {
    fn drop(&mut self) {
        // SAFETY: base/len came from a successful mmap, and no borrow of the mapping
        // outlives self.
        unsafe { libc::munmap(self.base as *mut libc::c_void, self.len) };
    }
}

/// The reader half of the ring: serves one slot per call, never blocking.
pub struct RingReader {
    map: RingMapping,
    path: String,
    /// Local mirror of the header `read_seq`.
    read_seq: u64,
    last_epoch: u64,
    saw_filled: bool,
    metrics: RingMetrics,
}

// Fail here, at the field, if a refactor adds a non-`Send` one. NOT a `Sync` claim: each
// half has one owner, which may move between threads but never be shared.
const _: fn() = || {
    fn assert_send<T: Send>() {}
    assert_send::<RingReader>();
    assert_send::<RingWriter>();
};

/// The incumbent `reader_pid` iff a LIVE FOREIGN reader already owns this ring. A zero
/// pid, a never-stamped or stale heartbeat, or our own pid (re-attach) reads as free.
/// Best-effort: see `foreign_reader_is_live` in `c/jts-ring-ioplug/jts_ring_shm.c`.
fn foreign_reader_is_live(map: &RingMapping, now_ns: u64) -> Option<u64> {
    let reader = map.reader_liveness(now_ns);
    (reader.live && reader.pid != std::process::id() as u64).then_some(reader.pid)
}

impl RingReader {
    /// Attach to an existing ring, or create it if absent, validating against
    /// `expected`.
    ///
    /// Attach resyncs `read_seq = write_seq`, dropping the <= `n_slots` stale slots. A
    /// live FOREIGN reader makes it refuse with `EBUSY` and stamp nothing: the ring is
    /// SPSC and tolerates exactly one reader.
    pub fn create_or_attach(path: &str, expected: Geometry) -> io::Result<Self> {
        expected.validate_self()?;
        let map = attach_or_create(path, expected, RingRole::Reader)?;
        Self::from_mapping(path, expected, map)
    }

    /// Attach only when an existing ring is ready now: never waits, creates, or
    /// reclaims. A held open-transaction lock, a short file, or unpublished magic
    /// returns [`io::ErrorKind::WouldBlock`]. For real-time owners that can keep their
    /// current mapping and retry later.
    pub fn try_attach_existing(path: &str, expected: Geometry) -> io::Result<Self> {
        expected.validate_self()?;
        let map = try_attach_existing_mapping(path, expected)?;
        Self::from_mapping(path, expected, map)
    }

    fn from_mapping(path: &str, expected: Geometry, map: RingMapping) -> io::Result<Self> {
        // SPSC GUARD: refuse before ANY header store, so a refused attach leaves the
        // incumbent's read_seq + reader_pid untouched. The C reader returns `EBUSY`
        // here too.
        if let Some(other) = foreign_reader_is_live(&map, monotonic_ns()) {
            log::warn!(
                "event={} path={path} existing_reader_pid={other}",
                ring_event(RingRole::Reader, "busy")
            );
            return Err(io::Error::from_raw_os_error(libc::EBUSY));
        }

        // Stale slots are worthless to a pacer.
        let write_seq = map
            .header_atomic(layout::OFF_WRITE_SEQ)
            .load(Ordering::Acquire);
        let last_epoch = map
            .header_atomic(layout::OFF_WRITER_EPOCH)
            .load(Ordering::Acquire);
        // The writer's space check reads this.
        map.header_atomic(layout::OFF_READ_SEQ)
            .store(write_seq, Ordering::Release);
        map.header_atomic(layout::OFF_READER_PID)
            .store(std::process::id() as u64, Ordering::Relaxed);
        map.header_atomic(layout::OFF_READER_HEARTBEAT_NS)
            .store(monotonic_ns(), Ordering::Relaxed);

        let metrics = RingMetrics {
            attached: true,
            n_slots: expected.n_slots,
            slot_frames: expected.period_frames,
            ..RingMetrics::default()
        };
        Ok(Self {
            map,
            path: path.to_string(),
            read_seq: write_seq,
            last_epoch,
            saw_filled: false,
            metrics,
        })
    }

    pub fn path(&self) -> &str {
        &self.path
    }

    /// Whether this reader's MAPPING is still the file its path names.
    ///
    /// A ring file can be unlinked and recreated underneath a live reader, and an mmap
    /// survives the unlink. The reader then holds a valid mapping of an ORPHANED inode:
    /// it reports attached and receives nothing forever, and no counter distinguishes
    /// that from an idle source.
    ///
    /// `Err` when the path cannot be stat'd (the file is gone); treat it as a mismatch.
    /// Costs an `fstat` + a `stat`, so sample it on a slow cadence, not per period.
    pub fn owns_linked_path(&self) -> io::Result<bool> {
        owns_linked_path(&self.path, &self.map.file)
    }

    pub fn metrics(&self) -> RingMetrics {
        self.metrics
    }

    pub fn geometry(&self) -> Geometry {
        self.map.geometry
    }

    /// S16-typed view of [`RingReader::try_consume_slot_bytes`]. Valid ONLY on an S16LE
    /// geometry.
    pub fn try_consume_slot(&mut self, out: &mut [i16]) -> SlotRead {
        self.map.debug_assert_s16_typed_view();
        self.try_consume_slot_bytes(i16_samples_as_bytes_mut(out))
    }

    /// Consume exactly one slot into `out` (`out.len()` must equal
    /// [`Geometry::slot_bytes`]). NEVER blocks: an empty ring zero-fills `out` and
    /// returns [`SlotRead::Empty`].
    ///
    /// Always updates the reader heartbeat and the writer-liveness view, so STATUS is
    /// honest even on empty periods.
    pub fn try_consume_slot_bytes(&mut self, out: &mut [u8]) -> SlotRead {
        let g = self.map.geometry;
        // PANIC-AUDITED: outputd's only caller sizes out from the attached geometry
        debug_assert_eq!(
            out.len(),
            self.map.slot_bytes(),
            "ring consume requires exactly one complete slot"
        );

        let now = monotonic_ns();
        self.map
            .header_atomic(layout::OFF_READER_HEARTBEAT_NS)
            .store(now, Ordering::Relaxed);
        self.refresh_writer_liveness(now);
        self.observe_epoch();

        let write_seq = self
            .map
            .header_atomic(layout::OFF_WRITE_SEQ)
            .load(Ordering::Acquire);
        let mut r = self.read_seq;

        // Fast-forward to the tip: never read a slot the writer may be mid-overwriting.
        if write_seq.wrapping_sub(r) > g.n_slots as u64 {
            r = write_seq;
            self.read_seq = r;
            self.map
                .header_atomic(layout::OFF_READ_SEQ)
                .store(r, Ordering::Release);
            self.metrics.reader_resyncs = self.metrics.reader_resyncs.saturating_add(1);
        }

        if write_seq == r {
            // Split startup priming from steady-state slips.
            out.fill(0);
            if self.saw_filled {
                self.metrics.empty_reads = self.metrics.empty_reads.saturating_add(1);
            } else {
                self.metrics.startup_empty_reads =
                    self.metrics.startup_empty_reads.saturating_add(1);
            }
            self.metrics.occupancy = 0;
            return SlotRead::Empty;
        }

        // Plain loads are safe: the Acquire load of write_seq above ordered the
        // writer's payload stores before this read.
        let slot_index = (r % g.n_slots as u64) as u32;
        let slot_bytes = self.map.slot_bytes();
        // SAFETY: slot_index < n_slots, so slot_ptr points at a mapped slot of exactly
        // slot_bytes valid bytes; `out` is a distinct allocation.
        unsafe {
            copy_slot_bytes(self.map.slot_ptr(slot_index), out, slot_bytes);
        }

        // Release: the copy-out cannot be reordered after the writer observes the slot
        // as free.
        let next = r.wrapping_add(1);
        self.read_seq = next;
        self.map
            .header_atomic(layout::OFF_READ_SEQ)
            .store(next, Ordering::Release);

        self.saw_filled = true;
        self.metrics.frames_read_slots = self.metrics.frames_read_slots.saturating_add(1);
        self.metrics.frames_read = self
            .metrics
            .frames_read
            .saturating_add(g.period_frames as u64);
        self.metrics.occupancy = write_seq.wrapping_sub(next);
        SlotRead::Filled
    }

    fn observe_epoch(&mut self) {
        let epoch = self
            .map
            .header_atomic(layout::OFF_WRITER_EPOCH)
            .load(Ordering::Acquire);
        if epoch != self.last_epoch {
            self.last_epoch = epoch;
            self.metrics.epoch_resets = self.metrics.epoch_resets.saturating_add(1);
        }
    }

    fn refresh_writer_liveness(&mut self, now_ns: u64) {
        let writer = self.map.peer_liveness(
            layout::OFF_WRITER_PID,
            layout::OFF_WRITER_HEARTBEAT_NS,
            now_ns,
        );
        self.metrics.writer_pid = writer.pid;
        self.metrics.writer_heartbeat_age_ms = writer.heartbeat_age_ms;
        self.metrics.writer_alive = writer.live;
    }
}

impl Drop for RingReader {
    fn drop(&mut self) {
        // With no reader pid the writer free-runs instead of blocking on a dead reader.
        self.map.release_pid(layout::OFF_READER_PID);
    }
}

/// # Safety
/// `src` must point to at least `min(bytes, out.len())` valid bytes, and that region
/// must not overlap `out`.
unsafe fn copy_slot_bytes(src: *const u8, out: &mut [u8], bytes: usize) {
    let n = bytes.min(out.len());
    std::ptr::copy_nonoverlapping(src, out.as_mut_ptr(), n);
}

/// See the module doc's "Open transaction".
fn attach_or_create(path: &str, expected: Geometry, role: RingRole) -> io::Result<RingMapping> {
    attach_or_create_with_hooks(path, expected, role, || {}, |_| {}, || {})
}

fn attach_or_create_with_hooks(
    path: &str,
    expected: Geometry,
    role: RingRole,
    on_lock_wait: impl FnMut(),
    mut on_created: impl FnMut(&RingMapping),
    mut on_before_reclaim: impl FnMut(),
) -> io::Result<RingMapping> {
    ensure_parent_dir(path)?;
    let _open_lock = acquire_open_lock(path, role, on_lock_wait)?;

    for _attempt in 0..OPEN_MAX_ATTEMPTS {
        #[cfg(test)]
        if TEST_FORCE_OPEN_RETRY.with(|slot| slot.get()) {
            continue;
        }
        let created = OpenOptions::new()
            .read(true)
            .write(true)
            .create_new(true)
            .mode(0o660)
            .open(path);
        match created {
            Ok(file) => {
                let map = init_created(path, file, expected)?;
                on_created(&map);
                match owns_linked_path(path, &map.file) {
                    Ok(true) => return Ok(map),
                    Ok(false) => log::warn!(
                        "event={} path={path}",
                        ring_event(role, "creator_path_lost")
                    ),
                    Err(e) if e.kind() == io::ErrorKind::NotFound => {}
                    Err(e) => return Err(e),
                }
                continue;
            }
            Err(e) if e.kind() == io::ErrorKind::AlreadyExists => {}
            Err(e) => return Err(e),
        }

        let file = match open_existing(path) {
            Ok(file) => file,
            // The file was unlinked between EEXIST and open; retry the create.
            Err(e) if e.kind() == io::ErrorKind::NotFound => continue,
            Err(e) => return Err(e),
        };
        let opened = inode_id(&file.metadata()?);
        let deadline_ns = monotonic_ns() + MAGIC_WAIT_TIMEOUT_MS * 1_000_000;
        match attach_existing(file, expected, deadline_ns, |_| {}) {
            Ok(map) => match owns_linked_path(path, &map.file) {
                Ok(true) => return Ok(map),
                Ok(false) => continue,
                Err(e) if e.kind() == io::ErrorKind::NotFound => continue,
                Err(e) => return Err(e),
            },
            Err(AttachError::Fatal(e)) => return Err(e),
            Err(AttachError::MagicInvalid) => {}
        }

        // A creator crashed mid-init. Reclaim only under the owned path.
        if !is_owned_ring_path(path) {
            return Err(invalid_data(format!(
                "ring {path:?} has no valid magic and is not reclaimable"
            )));
        }
        match std::fs::metadata(path) {
            Ok(linked) if inode_id(&linked) == opened => {}
            Ok(_) => continue,
            Err(e) if e.kind() == io::ErrorKind::NotFound => continue,
            Err(e) => return Err(e),
        }
        on_before_reclaim();
        if let Err(e) = remove_owned_ring(path) {
            if e.kind() == io::ErrorKind::NotFound {
                continue; // another reclaimer won; retry create
            }
            log::warn!(
                "event={} errno={} path={path}",
                ring_event(role, "reclaim_failed"),
                e.raw_os_error().unwrap_or(-1)
            );
            return Err(e);
        }
        log::warn!(
            "event={} path={path}",
            ring_event(role, "reclaimed_magic_invalid")
        );
    }
    log::warn!("event={} path={path}", ring_event(role, "attach_exhausted"));
    Err(io::Error::from_raw_os_error(libc::EAGAIN))
}

fn try_attach_existing_mapping(path: &str, expected: Geometry) -> io::Result<RingMapping> {
    // Held until this function returns.
    let open_lock = open_existing(&format!("{path}{OPEN_LOCK_SUFFIX}"))?;
    if !try_flock(&open_lock)? {
        return Err(io::ErrorKind::WouldBlock.into());
    }
    let file = open_existing(path)?;
    // A deadline in the past: each check looks once and never sleeps.
    let map = match attach_existing(file, expected, 0, |_| {}) {
        Ok(map) => map,
        Err(AttachError::Fatal(e)) => return Err(e),
        Err(AttachError::MagicInvalid) => return Err(io::ErrorKind::WouldBlock.into()),
    };
    match owns_linked_path(path, &map.file) {
        Ok(true) => Ok(map),
        Ok(false) => Err(io::ErrorKind::WouldBlock.into()),
        Err(e) if e.kind() == io::ErrorKind::NotFound => Err(io::ErrorKind::WouldBlock.into()),
        Err(e) => Err(e),
    }
}

enum AttachError {
    Fatal(io::Error),
    /// The creator did not complete ftruncate + magic publication before the deadline.
    MagicInvalid,
}

impl From<io::Error> for AttachError {
    fn from(error: io::Error) -> Self {
        Self::Fatal(error)
    }
}

fn invalid_data(message: String) -> io::Error {
    io::Error::new(io::ErrorKind::InvalidData, message)
}

/// Size, map and initialize the file that this opener created at `path`.
fn init_created(path: &str, file: File, g: Geometry) -> io::Result<RingMapping> {
    let mapped = g.file_size().and_then(|len| {
        file.set_len(len as u64)?;
        Ok((map_shared(&file, len)?, len))
    });
    let (base, len) = match mapped {
        Ok(mapped) => mapped,
        Err(e) => {
            // Do not leave a magic-less carcass for the next opener, and do not unlink
            // a pathname that no longer names our file.
            if matches!(owns_linked_path(path, &file), Ok(true)) {
                let _ = std::fs::remove_file(path);
            }
            return Err(e);
        }
    };
    let map = RingMapping {
        base,
        len,
        file,
        geometry: g,
    };

    write_u32(&map, layout::OFF_VERSION, VERSION);
    write_u32(&map, layout::OFF_RATE, g.rate);
    write_u32(&map, layout::OFF_CHANNELS, g.channels);
    write_u32(&map, layout::OFF_SAMPLE_FORMAT, g.sample_format);
    write_u32(&map, layout::OFF_PERIOD_FRAMES, g.period_frames);
    write_u32(&map, layout::OFF_N_SLOTS, g.n_slots);
    write_u32(&map, layout::OFF_PAD, 0);
    // Seqs, epoch, pids and heartbeats start at 0 (ftruncate zeroed them); each side
    // stamps its own pid after attach. Magic goes LAST with Release, so an attacher
    // that observes it observes the fully-initialized header.
    write_u32_release_magic(&map);
    Ok(map)
}

/// Map a file that another opener created, and validate its header.
///
/// One deadline covers both the creator's ftruncate and its magic publish: a zero/small
/// file is not torn, an O_EXCL winner may be between open and ftruncate.
fn attach_existing(
    file: File,
    expected: Geometry,
    deadline_ns: u64,
    on_size_wait: impl FnMut(&Metadata),
) -> Result<RingMapping, AttachError> {
    // Map the ACTUAL bytes; the header's own declared geometry is validated below
    // before any slot is indexed.
    let len = wait_for_mappable_size(&file, deadline_ns, on_size_wait)?;
    let map = RingMapping {
        base: map_shared(&file, len)?,
        len,
        file,
        geometry: expected,
    };
    if !wait_for_magic(&map, deadline_ns) {
        return Err(AttachError::MagicInvalid);
    }
    validate_header(&map)?;
    Ok(map)
}

/// Compare the header with the file size and with the geometry the caller expects. The
/// magic is present, so the header is fully written: a disagreement is never a reclaim
/// and never a silent reinterpretation of the bytes.
fn validate_header(map: &RingMapping) -> io::Result<()> {
    let header = Geometry {
        rate: map.header_u32(layout::OFF_RATE),
        channels: map.header_u32(layout::OFF_CHANNELS),
        sample_format: map.header_u32(layout::OFF_SAMPLE_FORMAT),
        period_frames: map.header_u32(layout::OFF_PERIOD_FRAMES),
        n_slots: map.header_u32(layout::OFF_N_SLOTS),
    };
    let declared_size = header
        .file_size()
        .map_err(|error| invalid_data(format!("invalid ring header geometry: {error}")))?;
    if declared_size != map.len {
        return Err(invalid_data(format!(
            "ring file size {} is inconsistent with its own header geometry \
             (declares {} bytes: rate={} ch={} fmt={} period={} slots={})",
            map.len,
            declared_size,
            header.rate,
            header.channels,
            header.sample_format,
            header.period_frames,
            header.n_slots,
        )));
    }

    let expected = map.geometry;
    for (field, got, want) in [
        ("version", map.header_u32(layout::OFF_VERSION), VERSION),
        ("rate", header.rate, expected.rate),
        ("channels", header.channels, expected.channels),
        (
            "sample_format",
            header.sample_format,
            expected.sample_format,
        ),
        (
            "period_frames",
            header.period_frames,
            expected.period_frames,
        ),
        ("n_slots", header.n_slots, expected.n_slots),
    ] {
        if got != want {
            return Err(invalid_data(format!(
                "ring header {field} mismatch: file has {got}, expected {want}"
            )));
        }
    }
    Ok(())
}

fn wait_for_mappable_size(
    file: &File,
    deadline_ns: u64,
    mut on_size_wait: impl FnMut(&Metadata),
) -> Result<usize, AttachError> {
    let mut size_wait_reported = false;
    loop {
        let metadata = file.metadata()?;
        if metadata.len() >= HEADER_BYTES as u64 {
            return Ok(metadata.len() as usize);
        }
        if !size_wait_reported {
            on_size_wait(&metadata);
            size_wait_reported = true;
        }
        if monotonic_ns() >= deadline_ns {
            return Err(AttachError::MagicInvalid);
        }
        std::thread::sleep(Duration::from_micros(MAGIC_WAIT_STEP_US));
    }
}

fn wait_for_magic(map: &RingMapping, deadline_ns: u64) -> bool {
    loop {
        let magic = map
            .header_atomic(layout::OFF_MAGIC_QWORD)
            .load(Ordering::Acquire) as u32;
        if magic == MAGIC {
            return true;
        }
        if monotonic_ns() >= deadline_ns {
            return false;
        }
        std::thread::sleep(Duration::from_micros(MAGIC_WAIT_STEP_US));
    }
}

fn map_shared(file: &File, len: usize) -> io::Result<*mut u8> {
    // SAFETY: a new mapping at an address the kernel picks, so it replaces no memory
    // that is in use, and `file` keeps the fd open across the call.
    let base = unsafe {
        libc::mmap(
            std::ptr::null_mut(),
            len,
            libc::PROT_READ | libc::PROT_WRITE,
            libc::MAP_SHARED,
            file.as_raw_fd(),
            0,
        )
    };
    if base == libc::MAP_FAILED {
        return Err(io::Error::last_os_error());
    }
    Ok(base as *mut u8)
}

fn write_u32(map: &RingMapping, offset: usize, value: u32) {
    // PANIC-AUDITED: every call site passes a fixed layout::OFF_* constant
    debug_assert!(offset + 4 <= HEADER_BYTES);
    // SAFETY: offset within header, 4-byte write into a valid, writable mapping.
    unsafe {
        std::ptr::write_unaligned(map.base.add(offset) as *mut u32, value);
    }
}

/// Publish the magic word with Release ordering. Magic (offset 0) shares its 8-byte
/// qword with `version` (offset 4), so this stores the full qword and preserves the
/// already-written `version` in the high 4 bytes.
fn write_u32_release_magic(map: &RingMapping) {
    let version = map.header_u32(layout::OFF_VERSION) as u64;
    let qword = (MAGIC as u64) | (version << 32);
    map.header_atomic(layout::OFF_MAGIC_QWORD)
        .store(qword, Ordering::Release);
}

fn ensure_parent_dir(path: &str) -> io::Result<()> {
    if let Some(parent) = std::path::Path::new(path).parent() {
        if !parent.as_os_str().is_empty() {
            std::fs::create_dir_all(parent)?;
        }
    }
    Ok(())
}

#[cfg(test)]
thread_local! {
    // Per-test-thread hooks avoid process-global env races under Rust's parallel test
    // runner.
    static TEST_OWNED_RING_DIR: std::cell::RefCell<Option<std::path::PathBuf>> =
        const { std::cell::RefCell::new(None) };
    static TEST_RECLAIM_ERRNO: std::cell::Cell<Option<i32>> =
        const { std::cell::Cell::new(None) };
    static TEST_FORCE_OPEN_RETRY: std::cell::Cell<bool> =
        const { std::cell::Cell::new(false) };
}

fn remove_owned_ring(path: &str) -> io::Result<()> {
    #[cfg(test)]
    if let Some(injected_errno) = TEST_RECLAIM_ERRNO.with(|slot| slot.replace(None)) {
        if injected_errno == libc::ENOENT {
            // Model another reclaimer winning before our unlink.
            let _ = std::fs::remove_file(path);
        }
        return Err(io::Error::from_raw_os_error(injected_errno));
    }
    std::fs::remove_file(path)
}

/// Only a file directly under the owned `/dev/shm/jts-ring/` root may be unlinked and
/// recreated; a nested or foreign path never is.
fn is_owned_ring_path(path: &str) -> bool {
    #[cfg(test)]
    if let Some(is_owned) = TEST_OWNED_RING_DIR.with(|root| {
        root.borrow()
            .as_ref()
            .map(|root| std::path::Path::new(path).parent() == Some(root.as_path()))
    }) {
        return is_owned;
    }
    std::path::Path::new(path).parent() == Some(std::path::Path::new("/dev/shm/jts-ring"))
}

/// `CLOCK_MONOTONIC` nanoseconds: the one clock both ring halves and fan-in's stall
/// event stamp against.
pub fn monotonic_ns() -> u64 {
    let mut ts = libc::timespec {
        tv_sec: 0,
        tv_nsec: 0,
    };
    // SAFETY: passing a valid timespec pointer to a well-known clock.
    unsafe {
        libc::clock_gettime(libc::CLOCK_MONOTONIC, &mut ts);
    }
    (ts.tv_sec as u64) * 1_000_000_000 + (ts.tv_nsec as u64)
}

/// A minimal in-process WRITER, for tests only (outputd's too). It is NON-BLOCKING:
/// `try_publish_slot` returns `false` on a full ring, where the product writers wait or
/// free-run.
pub struct TestRingWriter {
    map: RingMapping,
    write_seq: u64,
}

impl TestRingWriter {
    pub fn create_or_attach(path: &str, expected: Geometry) -> io::Result<Self> {
        expected.validate_self()?;
        let map = attach_or_create(path, expected, RingRole::Writer)?;
        let write_seq = map.attach_writer();
        Ok(Self { map, write_seq })
    }

    pub fn try_publish_slot(&mut self, samples: &[i16]) -> bool {
        let g = self.map.geometry;
        // PANIC-AUDITED: test/bench-only writer with no product caller
        assert_eq!(samples.len(), g.samples_per_slot());
        self.map
            .header_atomic(layout::OFF_WRITER_HEARTBEAT_NS)
            .store(monotonic_ns(), Ordering::Relaxed);
        let r = self
            .map
            .header_atomic(layout::OFF_READ_SEQ)
            .load(Ordering::Acquire);
        let w = self.write_seq;
        if w.wrapping_sub(r) >= g.n_slots as u64 {
            return false; // full
        }
        self.map.write_slot_bytes(w, i16_samples_as_bytes(samples));
        let next = w.wrapping_add(1);
        self.write_seq = next;
        self.map
            .header_atomic(layout::OFF_WRITE_SEQ)
            .store(next, Ordering::Release);
        true
    }

    pub fn write_seq(&self) -> u64 {
        self.write_seq
    }
}

impl Drop for TestRingWriter {
    fn drop(&mut self) {
        self.map.release_pid(layout::OFF_WRITER_PID);
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::sync::mpsc;

    fn tmp_ring_path(tag: &str) -> String {
        // Not /dev/shm, which macOS lacks.
        let dir = std::env::temp_dir().join(format!(
            "jts-ring-test-{}-{}-{}",
            tag,
            std::process::id(),
            RING_TEST_SEQ.fetch_add(1, Ordering::Relaxed)
        ));
        std::fs::create_dir_all(&dir).unwrap();
        dir.join("content.ring").to_string_lossy().into_owned()
    }

    static RING_TEST_SEQ: AtomicU64 = AtomicU64::new(0);

    fn proto_geometry() -> Geometry {
        Geometry {
            rate: jasper_pcm::SAMPLE_RATE,
            channels: 2,
            sample_format: SAMPLE_FORMAT_S16LE,
            period_frames: 128,
            n_slots: 2,
        }
    }

    fn assert_open_event_vocabulary(role: RingRole, role_name: &str) {
        for suffix in [
            "open_lock_exhausted",
            "creator_path_lost",
            "reclaim_failed",
            "reclaimed_magic_invalid",
            "attach_exhausted",
        ] {
            assert_eq!(
                ring_event(role, suffix),
                format!("jts_ring.{role_name}.{suffix}")
            );
        }
    }

    #[test]
    fn reader_open_failure_and_exhaustion_events_are_role_qualified() {
        assert_open_event_vocabulary(RingRole::Reader, "reader");
    }

    #[test]
    fn writer_open_failure_and_exhaustion_events_are_role_qualified() {
        assert_open_event_vocabulary(RingRole::Writer, "writer");
    }

    fn cleanup(path: &str) {
        let _ = std::fs::remove_file(path);
        let _ = std::fs::remove_file(format!("{path}{OPEN_LOCK_SUFFIX}"));
        if let Some(parent) = std::path::Path::new(path).parent() {
            let _ = std::fs::remove_dir(parent);
        }
    }

    struct OwnedReclaimTestGuard;

    impl OwnedReclaimTestGuard {
        fn arm(path: &str, reclaim_errno: i32) -> Self {
            let parent = std::path::Path::new(path).parent().unwrap().to_path_buf();
            TEST_OWNED_RING_DIR.with(|root| *root.borrow_mut() = Some(parent));
            TEST_RECLAIM_ERRNO.with(|slot| slot.set(Some(reclaim_errno)));
            Self
        }
    }

    impl Drop for OwnedReclaimTestGuard {
        fn drop(&mut self) {
            TEST_RECLAIM_ERRNO.with(|slot| slot.set(None));
            TEST_OWNED_RING_DIR.with(|root| *root.borrow_mut() = None);
        }
    }

    fn create_full_size_torn_ring(path: &str, g: Geometry) -> (std::fs::File, std::fs::Metadata) {
        let file = std::fs::OpenOptions::new()
            .read(true)
            .write(true)
            .create_new(true)
            .open(path)
            .unwrap();
        file.set_len(g.file_size().unwrap() as u64).unwrap();
        let metadata = file.metadata().unwrap();
        (file, metadata)
    }

    #[test]
    fn empty_ring_reads_silence() {
        let path = tmp_ring_path("empty");
        let g = proto_geometry();
        let mut reader = RingReader::create_or_attach(&path, g).unwrap();
        let mut out = vec![7i16; g.samples_per_slot()];
        assert_eq!(reader.try_consume_slot(&mut out), SlotRead::Empty);
        assert!(out.iter().all(|&s| s == 0));
        assert_eq!(reader.metrics().startup_empty_reads, 1);
        assert_eq!(reader.metrics().empty_reads, 0);
        assert_eq!(reader.metrics().frames_read, 0);
        cleanup(&path);
    }

    #[test]
    fn publish_then_consume_roundtrips_payload() {
        let path = tmp_ring_path("roundtrip");
        let g = proto_geometry();
        let mut writer = TestRingWriter::create_or_attach(&path, g).unwrap();
        let mut reader = RingReader::create_or_attach(&path, g).unwrap();

        let n = g.samples_per_slot();
        let payload: Vec<i16> = (0..n)
            .map(|i| (i as i16).wrapping_mul(3).wrapping_sub(5))
            .collect();
        assert!(writer.try_publish_slot(&payload));

        let mut out = vec![0i16; n];
        assert_eq!(reader.try_consume_slot(&mut out), SlotRead::Filled);
        assert_eq!(out, payload);
        assert_eq!(reader.metrics().frames_read, g.period_frames as u64);
        assert_eq!(reader.metrics().frames_read_slots, 1);
        assert_eq!(reader.try_consume_slot(&mut out), SlotRead::Empty);
        assert_eq!(reader.metrics().empty_reads, 1);
        assert_eq!(reader.metrics().startup_empty_reads, 0);
        cleanup(&path);
    }

    #[test]
    fn ping_pong_bounded_at_n_slots() {
        let path = tmp_ring_path("pingpong");
        let g = proto_geometry();
        let mut writer = TestRingWriter::create_or_attach(&path, g).unwrap();
        let mut reader = RingReader::create_or_attach(&path, g).unwrap();
        let n = g.samples_per_slot();
        let s = vec![1i16; n];

        assert!(writer.try_publish_slot(&s));
        assert!(writer.try_publish_slot(&s));
        assert!(!writer.try_publish_slot(&s));

        let mut out = vec![0i16; n];
        assert_eq!(reader.try_consume_slot(&mut out), SlotRead::Filled);
        assert_eq!(reader.metrics().occupancy, 1);
        assert!(writer.try_publish_slot(&s));
        assert!(!writer.try_publish_slot(&s));
        cleanup(&path);
    }

    #[test]
    fn occupancy_tracks_write_minus_read() {
        let path = tmp_ring_path("occ");
        let g = Geometry {
            n_slots: 4,
            ..proto_geometry()
        };
        let mut writer = TestRingWriter::create_or_attach(&path, g).unwrap();
        let mut reader = RingReader::create_or_attach(&path, g).unwrap();
        let n = g.samples_per_slot();
        let s = vec![2i16; n];
        writer.try_publish_slot(&s);
        writer.try_publish_slot(&s);
        writer.try_publish_slot(&s);
        let mut out = vec![0i16; n];
        assert_eq!(reader.try_consume_slot(&mut out), SlotRead::Filled);
        assert_eq!(reader.metrics().occupancy, 2); // 3 written, 1 read
        cleanup(&path);
    }

    #[test]
    fn attach_resyncs_reader_to_writer_tip() {
        let path = tmp_ring_path("resync");
        let g = proto_geometry();
        let mut writer = TestRingWriter::create_or_attach(&path, g).unwrap();
        let n = g.samples_per_slot();
        let s = vec![9i16; n];
        assert!(writer.try_publish_slot(&s));
        // Must resync to the tip (drop the stale slot) rather than replay it.
        let mut reader = RingReader::create_or_attach(&path, g).unwrap();
        let mut out = vec![0i16; n];
        assert_eq!(reader.try_consume_slot(&mut out), SlotRead::Empty);
        cleanup(&path);
    }

    #[test]
    fn writer_reattach_bumps_epoch_reset() {
        let path = tmp_ring_path("epoch");
        let g = proto_geometry();
        let mut reader = RingReader::create_or_attach(&path, g).unwrap();
        let n = g.samples_per_slot();
        let mut out = vec![0i16; n];
        {
            let mut w1 = TestRingWriter::create_or_attach(&path, g).unwrap();
            assert!(w1.try_publish_slot(&vec![1i16; n]));
        }
        reader.try_consume_slot(&mut out); // observes epoch 1
        let e1 = reader.metrics().epoch_resets;
        {
            let mut w2 = TestRingWriter::create_or_attach(&path, g).unwrap();
            assert!(w2.try_publish_slot(&vec![2i16; n]));
        }
        reader.try_consume_slot(&mut out);
        assert!(
            reader.metrics().epoch_resets > e1,
            "epoch_resets should advance on writer reattach: {} !> {}",
            reader.metrics().epoch_resets,
            e1
        );
        cleanup(&path);
    }

    #[test]
    fn writer_liveness_reflected_in_metrics() {
        let path = tmp_ring_path("liveness");
        let g = proto_geometry();
        let mut reader = RingReader::create_or_attach(&path, g).unwrap();
        let n = g.samples_per_slot();
        let mut out = vec![0i16; n];
        reader.try_consume_slot(&mut out);
        assert!(!reader.metrics().writer_alive);
        assert_eq!(reader.metrics().writer_pid, 0);
        let _writer = TestRingWriter::create_or_attach(&path, g).unwrap();
        reader.try_consume_slot(&mut out);
        assert!(reader.metrics().writer_alive);
        assert_ne!(reader.metrics().writer_pid, 0);
        cleanup(&path);
    }

    #[test]
    fn geometry_mismatch_on_attach_is_fatal() {
        let path = tmp_ring_path("mismatch");
        let g = proto_geometry();
        let _writer = TestRingWriter::create_or_attach(&path, g).unwrap();
        let wrong = Geometry {
            period_frames: 256,
            ..g
        };
        let err = match RingReader::create_or_attach(&path, wrong) {
            Ok(_) => panic!("geometry mismatch should be fatal"),
            Err(e) => e,
        };
        assert_eq!(err.kind(), io::ErrorKind::InvalidData);
        assert!(
            err.to_string().contains("period_frames") || err.to_string().contains("file size"),
            "{err}"
        );
        let _reader = RingReader::create_or_attach(&path, g)
            .expect("fatal attach releases the transaction lock");
        cleanup(&path);
    }

    fn wide_geometry(sample_format: u32, channels: u32) -> Geometry {
        Geometry {
            rate: jasper_pcm::SAMPLE_RATE,
            channels,
            sample_format,
            period_frames: 128,
            n_slots: 2,
        }
    }

    /// Both widened axes also change the file size. A size error would still fail the
    /// attach, but would stop naming the field that disagrees.
    #[test]
    fn attach_expecting_s16_against_an_s32_ring_is_a_field_mismatch() {
        let path = tmp_ring_path("fmt-mismatch");
        let built = wide_geometry(SAMPLE_FORMAT_S32LE, 2);
        drop(RingReader::create_or_attach(&path, built).unwrap());

        let err = match RingReader::create_or_attach(&path, wide_geometry(SAMPLE_FORMAT_S16LE, 2)) {
            Ok(_) => panic!("attaching S16 to an S32 ring must be fatal"),
            Err(e) => e,
        };
        assert_eq!(err.kind(), io::ErrorKind::InvalidData);
        assert!(
            err.to_string().contains("sample_format mismatch"),
            "expected the field-by-field compare to name sample_format: {err}"
        );
        cleanup(&path);
    }

    #[test]
    fn attach_expecting_stereo_against_a_six_channel_ring_is_a_field_mismatch() {
        let path = tmp_ring_path("ch-mismatch");
        let built = wide_geometry(SAMPLE_FORMAT_S16LE, 6);
        drop(RingReader::create_or_attach(&path, built).unwrap());

        let err = match RingReader::create_or_attach(&path, wide_geometry(SAMPLE_FORMAT_S16LE, 2)) {
            Ok(_) => panic!("attaching 2ch to a 6ch ring must be fatal"),
            Err(e) => e,
        };
        assert_eq!(err.kind(), io::ErrorKind::InvalidData);
        assert!(
            err.to_string().contains("channels mismatch"),
            "expected the field-by-field compare to name channels: {err}"
        );
        cleanup(&path);
    }

    /// The typed read cannot express this geometry, so only the byte API proves that
    /// the widened accept-set is usable.
    #[test]
    fn byte_api_roundtrips_a_wide_slot() {
        let path = tmp_ring_path("wide-bytes");
        let g = wide_geometry(SAMPLE_FORMAT_S32LE, 6);
        let slot_bytes = g.slot_bytes().unwrap();
        assert_eq!(slot_bytes, 3072, "128 frames x 6 ch x 4 bytes");

        let mut writer = RingWriter::create_or_attach(&path, g).unwrap();
        let mut reader = RingReader::create_or_attach(&path, g).unwrap();
        let mut out = vec![0u8; slot_bytes];
        // Prime the reader heartbeat so the writer takes the publish path.
        assert_eq!(reader.try_consume_slot_bytes(&mut out), SlotRead::Empty);
        assert!(out.iter().all(|&b| b == 0), "empty must zero-fill");

        let payload: Vec<u8> = (0..slot_bytes).map(|i| (i % 251) as u8).collect();
        assert_eq!(writer.publish_bytes(&payload), PublishOutcome::Published);
        assert_eq!(reader.try_consume_slot_bytes(&mut out), SlotRead::Filled);
        assert_eq!(out, payload);
        assert_eq!(reader.metrics().frames_read, g.period_frames as u64);
        cleanup(&path);
    }

    #[test]
    fn typed_consume_reads_little_endian_samples() {
        let path = tmp_ring_path("typed-consume");
        let g = proto_geometry();
        let mut writer = RingWriter::create_or_attach(&path, g).unwrap();
        let mut reader = RingReader::create_or_attach(&path, g).unwrap();
        let mut out = vec![0i16; g.samples_per_slot()];
        assert_eq!(reader.try_consume_slot(&mut out), SlotRead::Empty);

        let samples: Vec<i16> = (0..g.samples_per_slot())
            .map(|i| (i as i16).wrapping_mul(613).wrapping_sub(7))
            .collect();
        let wire: Vec<u8> = samples.iter().flat_map(|s| s.to_le_bytes()).collect();
        assert_eq!(writer.publish_bytes(&wire), PublishOutcome::Published);
        assert_eq!(reader.try_consume_slot(&mut out), SlotRead::Filled);
        assert_eq!(out, samples);
        cleanup(&path);
    }

    #[test]
    fn unsupported_header_format_returns_invalid_data_without_panicking() {
        use std::io::{Seek, SeekFrom, Write};

        let path = tmp_ring_path("unsupported-format");
        let g = proto_geometry();
        drop(TestRingWriter::create_or_attach(&path, g).unwrap());
        let mut file = std::fs::OpenOptions::new().write(true).open(&path).unwrap();
        file.seek(SeekFrom::Start(layout::OFF_SAMPLE_FORMAT as u64))
            .unwrap();
        file.write_all(&u32::MAX.to_le_bytes()).unwrap();
        drop(file);

        let error = match RingReader::create_or_attach(&path, g) {
            Ok(_) => panic!("unsupported header format should be rejected"),
            Err(error) => error,
        };
        assert_eq!(error.kind(), io::ErrorKind::InvalidData);
        assert!(
            error.to_string().contains("unsupported ring sample format"),
            "{error}"
        );
        cleanup(&path);
    }

    #[test]
    fn open_transaction_lock_serializes_a_then_b_then_c() {
        let path = tmp_ring_path("open-lock-a-b-c");
        let g = proto_geometry();
        let (created_tx, created_rx) = mpsc::channel();
        let (release_tx, release_rx) = mpsc::channel();
        let path_a = path.clone();
        let a = std::thread::spawn(move || {
            attach_or_create_with_hooks(
                &path_a,
                g,
                RingRole::Reader,
                || {},
                |_| {
                    created_tx.send(()).unwrap();
                    release_rx.recv().unwrap();
                },
                || {},
            )
        });
        created_rx
            .recv_timeout(std::time::Duration::from_secs(2))
            .expect("A must hold the lock after initialization");

        let started = std::time::Instant::now();
        let immediate_error = match RingReader::try_attach_existing(&path, g) {
            Ok(_) => panic!("an immediate attach must not bypass the open transaction lock"),
            Err(error) => error,
        };
        assert_eq!(immediate_error.kind(), io::ErrorKind::WouldBlock);
        assert!(
            started.elapsed() < std::time::Duration::from_millis(OPEN_LOCK_WAIT_TIMEOUT_MS / 2),
            "an immediate attach must not spend the 500 ms startup wait budget"
        );

        let (wait_tx, wait_rx) = mpsc::channel();
        let path_b = path.clone();
        let wait_b = wait_tx.clone();
        let b = std::thread::spawn(move || {
            attach_or_create_with_hooks(
                &path_b,
                g,
                RingRole::Reader,
                || wait_b.send(()).unwrap(),
                |_| {},
                || {},
            )
        });
        let path_c = path.clone();
        let c = std::thread::spawn(move || {
            attach_or_create_with_hooks(
                &path_c,
                g,
                RingRole::Reader,
                || wait_tx.send(()).unwrap(),
                |_| {},
                || {},
            )
        });
        wait_rx
            .recv_timeout(std::time::Duration::from_secs(2))
            .expect("B must contend on A's transaction lock");
        wait_rx
            .recv_timeout(std::time::Duration::from_secs(2))
            .expect("C must contend on A's transaction lock");
        release_tx.send(()).unwrap();

        let map_a = a.join().unwrap().unwrap();
        let map_b = b.join().unwrap().unwrap();
        let map_c = c.join().unwrap().unwrap();
        for map in [&map_a, &map_b, &map_c] {
            assert!(owns_linked_path(&path, &map.file).unwrap());
        }
        drop((map_a, map_b, map_c));

        let lock_metadata = std::fs::metadata(format!("{path}{OPEN_LOCK_SUFFIX}")).unwrap();
        assert_eq!(lock_metadata.permissions().mode() & 0o777, 0o660);
        cleanup(&path);
    }

    #[test]
    fn stale_reclaimer_a_cannot_delete_replacement_seen_by_b_and_c() {
        let path = tmp_ring_path("stale-reclaimer-a-b-c");
        let g = proto_geometry();
        let (_torn_file, torn) = create_full_size_torn_ring(&path, g);
        let (reclaim_tx, reclaim_rx) = mpsc::channel();
        let (release_tx, release_rx) = mpsc::channel();
        let path_a = path.clone();
        let a = std::thread::spawn(move || {
            let parent = std::path::Path::new(&path_a)
                .parent()
                .unwrap()
                .to_path_buf();
            TEST_OWNED_RING_DIR.with(|root| *root.borrow_mut() = Some(parent));
            let result = attach_or_create_with_hooks(
                &path_a,
                g,
                RingRole::Reader,
                || {},
                |_| {},
                || {
                    reclaim_tx.send(()).unwrap();
                    release_rx.recv().unwrap();
                },
            );
            TEST_OWNED_RING_DIR.with(|root| *root.borrow_mut() = None);
            result
        });
        reclaim_rx
            .recv_timeout(std::time::Duration::from_secs(2))
            .expect("A must hold the lock after classifying the torn inode");

        let (wait_tx, wait_rx) = mpsc::channel();
        let path_b = path.clone();
        let wait_b = wait_tx.clone();
        let b = std::thread::spawn(move || {
            attach_or_create_with_hooks(
                &path_b,
                g,
                RingRole::Reader,
                || wait_b.send(()).unwrap(),
                |_| {},
                || {},
            )
        });
        let path_c = path.clone();
        let c = std::thread::spawn(move || {
            attach_or_create_with_hooks(
                &path_c,
                g,
                RingRole::Reader,
                || wait_tx.send(()).unwrap(),
                |_| {},
                || {},
            )
        });
        wait_rx
            .recv_timeout(std::time::Duration::from_secs(2))
            .unwrap();
        wait_rx
            .recv_timeout(std::time::Duration::from_secs(2))
            .unwrap();
        release_tx.send(()).unwrap();

        let map_a = a.join().unwrap().unwrap();
        let map_b = b.join().unwrap().unwrap();
        let map_c = c.join().unwrap().unwrap();
        assert_ne!(inode_id(&map_a.file.metadata().unwrap()), inode_id(&torn));
        for map in [&map_a, &map_b, &map_c] {
            assert!(owns_linked_path(&path, &map.file).unwrap());
        }
        drop((map_a, map_b, map_c));
        cleanup(&path);
    }

    #[test]
    fn creator_rejects_replaced_linked_path() {
        let path = tmp_ring_path("creator-path-replaced");
        let orphan = format!("{path}.orphan");
        let g = proto_geometry();
        let path_for_hook = path.clone();
        let orphan_for_hook = orphan.clone();
        let result = attach_or_create_with_hooks(
            &path,
            g,
            RingRole::Reader,
            || {},
            move |_| {
                std::fs::rename(&path_for_hook, &orphan_for_hook).unwrap();
                std::fs::create_dir(&path_for_hook).unwrap();
            },
            || {},
        );
        assert!(
            result.is_err(),
            "creator must not return an unlinked mapping"
        );
        assert!(std::fs::metadata(&orphan).unwrap().is_file());
        std::fs::remove_dir(&path).unwrap();
        std::fs::remove_file(&orphan).unwrap();
        cleanup(&path);
    }

    #[test]
    fn failed_create_leaves_no_file_for_the_next_opener() {
        let path = tmp_ring_path("failed-create");
        // Its size overflows, so the create fails after the file exists.
        let unmappable = Geometry {
            channels: u32::MAX,
            period_frames: u32::MAX,
            ..proto_geometry()
        };
        assert!(attach_or_create(&path, unmappable, RingRole::Reader).is_err());
        assert!(!std::path::Path::new(&path).exists());
        cleanup(&path);
    }

    #[test]
    fn retry_exhaustion_is_bounded_and_releases_lock() {
        let path = tmp_ring_path("retry-exhaustion");
        let g = proto_geometry();
        TEST_FORCE_OPEN_RETRY.with(|slot| slot.set(true));
        let exhausted = attach_or_create(&path, g, RingRole::Reader);
        TEST_FORCE_OPEN_RETRY.with(|slot| slot.set(false));
        let err = match exhausted {
            Ok(_) => panic!("forced retries must exhaust"),
            Err(err) => err,
        };
        assert_eq!(err.raw_os_error(), Some(libc::EAGAIN));

        let map = attach_or_create(&path, g, RingRole::Reader)
            .expect("retry exhaustion must release the transaction lock");
        drop(map);
        cleanup(&path);
    }

    #[test]
    fn lock_timeout_touches_no_ring_and_recovers_after_release() {
        let path = tmp_ring_path("lock-timeout");
        let g = proto_geometry();
        let held = acquire_open_lock(&path, RingRole::Reader, || {}).unwrap();
        let path_for_waiter = path.clone();
        let waiter =
            std::thread::spawn(move || attach_or_create(&path_for_waiter, g, RingRole::Reader));
        let err = match waiter.join().unwrap() {
            Ok(_) => panic!("waiter must not bypass the held transaction lock"),
            Err(err) => err,
        };
        assert_eq!(err.raw_os_error(), Some(libc::EAGAIN));
        assert!(
            !std::path::Path::new(&path).exists(),
            "lock timeout must not touch the ring pathname"
        );
        drop(held);

        let map = attach_or_create(&path, g, RingRole::Reader)
            .expect("closing lock fd releases ownership");
        drop(map);
        cleanup(&path);
    }

    #[test]
    fn torn_init_no_magic_is_rejected() {
        // A creator crashed mid-init: a full-size file exists but magic was never
        // written.
        let path = tmp_ring_path("torn");
        let g = proto_geometry();
        let file = std::fs::OpenOptions::new()
            .create(true)
            .truncate(true)
            .write(true)
            .open(&path)
            .unwrap();
        file.set_len(g.file_size().unwrap() as u64).unwrap();
        drop(file);
        // Not an owned /dev/shm path, so it errors rather than reclaiming.
        let err = match RingReader::create_or_attach(&path, g) {
            Ok(_) => panic!("torn-init file (no magic) should be rejected"),
            Err(e) => e,
        };
        assert_eq!(err.kind(), io::ErrorKind::InvalidData);
        cleanup(&path);
    }

    /// The real-time caller must not pay the startup wait for a file that is not ready:
    /// one too short for a header, and one whose magic is not published.
    #[test]
    fn immediate_attach_refuses_an_unready_ring_without_waiting() {
        let path = tmp_ring_path("immediate-unready");
        let g = proto_geometry();
        // Leaves the lock file that an immediate attach needs.
        drop(RingReader::create_or_attach(&path, g).unwrap());
        for unready_len in [0, g.file_size().unwrap() as u64] {
            let file = std::fs::OpenOptions::new()
                .write(true)
                .truncate(true)
                .open(&path)
                .unwrap();
            file.set_len(unready_len).unwrap();

            let started = std::time::Instant::now();
            let error = match RingReader::try_attach_existing(&path, g) {
                Ok(_) => panic!("a {unready_len}-byte ring without magic must not attach"),
                Err(error) => error,
            };
            assert_eq!(error.kind(), io::ErrorKind::WouldBlock, "{unready_len}");
            assert!(
                started.elapsed() < std::time::Duration::from_millis(MAGIC_WAIT_TIMEOUT_MS),
                "{unready_len}"
            );
        }
        cleanup(&path);
    }

    #[test]
    fn attacher_waits_for_live_creator_before_ftruncate() {
        // Hold a real O_EXCL-created inode at size zero. The hook inside the production
        // size-wait loop reports the competitor fd's dev/inode/size and blocks; the
        // creator initializes only after the competitor provably opened that inode. No
        // sleep establishes the race ordering.
        let path = tmp_ring_path("pre-ftruncate-race");
        let g = proto_geometry();
        let creator_file = std::fs::OpenOptions::new()
            .read(true)
            .write(true)
            .create_new(true)
            .open(&path)
            .unwrap();
        let creator_metadata = creator_file.metadata().unwrap();
        assert_eq!(creator_metadata.len(), 0);
        let attach_file = open_existing(&path).unwrap();

        let (entered_tx, entered_rx) = mpsc::channel();
        let (release_tx, release_rx) = mpsc::channel();
        let attacher = std::thread::spawn(move || {
            attach_existing(attach_file, g, u64::MAX, move |metadata| {
                entered_tx
                    .send((inode_id(metadata), metadata.len()))
                    .unwrap();
                release_rx.recv().unwrap();
            })
        });
        let (attach_inode, attach_size) = entered_rx
            .recv_timeout(std::time::Duration::from_secs(2))
            .expect("competitor must report entry into the production size-wait loop");
        assert_eq!(
            attach_size, 0,
            "competitor must observe the pre-ftruncate inode"
        );
        assert_eq!(attach_inode, inode_id(&creator_metadata));

        let creator_map = init_created(&path, creator_file, g).unwrap();
        release_tx
            .send(())
            .expect("release competitor after creator publishes magic");
        let attached_map = match attacher.join().unwrap() {
            Ok(map) => map,
            Err(_) => panic!("attacher must wait for the live creator"),
        };

        assert_eq!(
            inode_id(&std::fs::metadata(&path).unwrap()),
            inode_id(&creator_metadata)
        );

        // A shared atomic round-trip proves both mappings still name the O_EXCL
        // winner's inode.
        creator_map
            .header_atomic(layout::OFF_WRITE_SEQ)
            .store(37, Ordering::Release);
        assert_eq!(
            attached_map
                .header_atomic(layout::OFF_WRITE_SEQ)
                .load(Ordering::Acquire),
            37
        );
        drop(attached_map);
        drop(creator_map);
        cleanup(&path);
    }

    #[test]
    fn owned_reclaim_enoent_retries_after_concurrent_reclaimer() {
        // The injected ENOENT removes the torn inode first, as another reclaimer
        // winning the race would.
        let path = tmp_ring_path("reclaim-enoent");
        let g = proto_geometry();
        let (_torn_file, torn_metadata) = create_full_size_torn_ring(&path, g);
        let _hooks = OwnedReclaimTestGuard::arm(&path, libc::ENOENT);

        let reader = RingReader::create_or_attach(&path, g)
            .expect("concurrent-reclaimer ENOENT must retry create/attach");
        assert_ne!(
            inode_id(&std::fs::metadata(&path).unwrap()),
            inode_id(&torn_metadata),
            "retry must map a replacement for the concurrently removed torn inode"
        );
        assert_eq!(
            reader
                .map
                .header_atomic(layout::OFF_MAGIC_QWORD)
                .load(Ordering::Acquire) as u32,
            MAGIC
        );
        drop(reader);
        cleanup(&path);
    }

    #[test]
    fn owned_reclaim_eacces_fails_closed_without_retry() {
        let path = tmp_ring_path("reclaim-eacces");
        let g = proto_geometry();
        let (_torn_file, torn_metadata) = create_full_size_torn_ring(&path, g);
        let _hooks = OwnedReclaimTestGuard::arm(&path, libc::EACCES);

        let err = match RingReader::create_or_attach(&path, g) {
            Ok(_) => panic!("permission-denied reclaim must fail closed"),
            Err(err) => err,
        };
        assert_eq!(err.raw_os_error(), Some(libc::EACCES));
        assert_eq!(
            inode_id(&std::fs::metadata(&path).unwrap()),
            inode_id(&torn_metadata)
        );
        cleanup(&path);
    }

    #[test]
    fn owned_ring_path_reclaim_is_narrow() {
        assert!(is_owned_ring_path("/dev/shm/jts-ring/content.ring"));
        assert!(!is_owned_ring_path("/dev/shm/jts-ring/nested/content.ring"));
        assert!(!is_owned_ring_path("/tmp/jts-ring/content.ring"));
        assert!(!is_owned_ring_path("/dev/shm/content.ring"));
    }

    #[test]
    fn create_race_second_opener_attaches() {
        let path = tmp_ring_path("race");
        let g = proto_geometry();
        let _reader = RingReader::create_or_attach(&path, g).unwrap();
        let writer = TestRingWriter::create_or_attach(&path, g).unwrap();
        assert_eq!(writer.write_seq(), 0);
        cleanup(&path);
    }

    #[test]
    fn reader_drop_only_clears_its_own_pid() {
        // If a second reader has stamped its own pid, this drop must not clear it, or
        // the writer would free-run against a live reader.
        let path = tmp_ring_path("readerpid");
        let g = proto_geometry();
        let reader = RingReader::create_or_attach(&path, g).unwrap();
        let ours = std::process::id() as u64;
        assert_eq!(
            reader
                .map
                .header_atomic(layout::OFF_READER_PID)
                .load(Ordering::Relaxed),
            ours
        );
        // Stamp a foreign pid. Zero the heartbeat with it: the attach guard refuses a
        // foreign pid with a LIVE heartbeat.
        let foreign = ours.wrapping_add(1);
        reader
            .map
            .header_atomic(layout::OFF_READER_PID)
            .store(foreign, Ordering::Relaxed);
        reader
            .map
            .header_atomic(layout::OFF_READER_HEARTBEAT_NS)
            .store(0, Ordering::Relaxed);
        // Drop munmaps our mapping, so read the header through a second one.
        let checker = RingReader::create_or_attach(&path, g).unwrap();
        // checker's attach re-stamped reader_pid to `ours`; put the foreign value back.
        checker
            .map
            .header_atomic(layout::OFF_READER_PID)
            .store(foreign, Ordering::Relaxed);
        drop(reader); // must NOT clear reader_pid (it is `foreign`, not `ours`)
        assert_eq!(
            checker
                .map
                .header_atomic(layout::OFF_READER_PID)
                .load(Ordering::Relaxed),
            foreign,
            "dropping a reader must not clear a foreign reader_pid"
        );
        drop(checker);
        cleanup(&path);
    }

    /// Stamp a synthetic incumbent reader: `pid`, and a heartbeat `heartbeat_age` in
    /// the past (`None` = never stamped). Clamped to 1 so an age exceeding the host's
    /// uptime does not collapse onto the never-stamped path.
    fn stamp_incumbent_reader(map: &RingMapping, pid: u64, heartbeat_age: Option<u64>) {
        map.header_atomic(layout::OFF_READER_PID)
            .store(pid, Ordering::Relaxed);
        let heartbeat_ns = match heartbeat_age {
            None => 0,
            Some(age) => monotonic_ns().saturating_sub(age).max(1),
        };
        map.header_atomic(layout::OFF_READER_HEARTBEAT_NS)
            .store(heartbeat_ns, Ordering::Relaxed);
    }

    #[test]
    fn reader_attach_refuses_only_a_live_foreign_reader() {
        let ours = std::process::id() as u64;
        let foreign = ours.wrapping_add(1);
        // Coarse ages only;
        // `foreign_reader_liveness_window_is_exclusive_at_the_boundary` pins the exact
        // `<` boundary. (tag, incumbent reader_pid, heartbeat age, attach refused?)
        let cases = [
            ("fresh-foreign", foreign, Some(0), true),
            (
                "foreign-stale",
                foreign,
                Some(WRITER_LIVENESS_TIMEOUT_NS * 3),
                false,
            ),
            ("foreign-never-heartbeat", foreign, None, false),
            ("zero-pid-fresh-heartbeat", 0, Some(0), false),
            ("own-pid-fresh-heartbeat", ours, Some(0), false),
        ];

        for (tag, incumbent_pid, heartbeat_age, expect_refusal) in cases {
            let path = tmp_ring_path("foreignreader");
            let g = proto_geometry();
            // Gives a mapping to stamp the synthetic incumbent through.
            let holder = RingReader::create_or_attach(&path, g).unwrap();
            stamp_incumbent_reader(&holder.map, incumbent_pid, heartbeat_age);

            match RingReader::create_or_attach(&path, g) {
                Err(e) => {
                    assert!(expect_refusal, "{tag}: unexpected refusal: {e:?}");
                    assert_eq!(
                        e.raw_os_error(),
                        Some(libc::EBUSY),
                        "{tag}: refusal must carry the C reader's EBUSY"
                    );
                }
                Ok(reader) => {
                    assert!(!expect_refusal, "{tag}: attach should have been refused");
                    assert_eq!(
                        reader
                            .map
                            .header_atomic(layout::OFF_READER_PID)
                            .load(Ordering::Relaxed),
                        ours,
                        "{tag}: a permitted attach takes ownership of reader_pid"
                    );
                    drop(reader);
                }
            }
            drop(holder);
            cleanup(&path);
        }
    }

    #[test]
    fn foreign_reader_liveness_window_is_exclusive_at_the_boundary() {
        let path = tmp_ring_path("foreignwindow");
        let g = proto_geometry();
        let holder = RingReader::create_or_attach(&path, g).unwrap();
        let foreign = (std::process::id() as u64).wrapping_add(1);
        const HEARTBEAT_NS: u64 = 1_000_000_000_000;
        holder
            .map
            .header_atomic(layout::OFF_READER_PID)
            .store(foreign, Ordering::Relaxed);
        holder
            .map
            .header_atomic(layout::OFF_READER_HEARTBEAT_NS)
            .store(HEARTBEAT_NS, Ordering::Relaxed);

        let at = |now_ns: u64| foreign_reader_is_live(&holder.map, now_ns);
        assert_eq!(
            at(HEARTBEAT_NS + WRITER_LIVENESS_TIMEOUT_NS - 1),
            Some(foreign),
            "one ns inside the window is still live"
        );
        assert_eq!(
            at(HEARTBEAT_NS + WRITER_LIVENESS_TIMEOUT_NS),
            None,
            "the window is exclusive: age == timeout is dead"
        );
        // A heartbeat stamped after `now_ns` was sampled must clamp to age 0 (live),
        // never underflow into a huge age.
        assert_eq!(at(HEARTBEAT_NS - 5), Some(foreign));

        drop(holder);
        cleanup(&path);
    }

    #[test]
    fn refused_attach_leaves_incumbent_reader_state_untouched() {
        let path = tmp_ring_path("busynostomp");
        let g = proto_geometry();
        let holder = RingReader::create_or_attach(&path, g).unwrap();
        let foreign = (std::process::id() as u64).wrapping_add(1);
        stamp_incumbent_reader(&holder.map, foreign, Some(0));
        // write_seq is 0, so an attach resync (read_seq = write_seq) would visibly
        // clobber this sentinel.
        const INCUMBENT_READ_SEQ: u64 = 7;
        holder
            .map
            .header_atomic(layout::OFF_READ_SEQ)
            .store(INCUMBENT_READ_SEQ, Ordering::Relaxed);

        let err = match RingReader::create_or_attach(&path, g) {
            Ok(_) => panic!("a live foreign reader must refuse the attach"),
            Err(e) => e,
        };
        assert_eq!(err.raw_os_error(), Some(libc::EBUSY));
        assert_eq!(
            holder
                .map
                .header_atomic(layout::OFF_READ_SEQ)
                .load(Ordering::Relaxed),
            INCUMBENT_READ_SEQ,
            "a refused attach must not resync the incumbent's read_seq"
        );
        assert_eq!(
            holder
                .map
                .header_atomic(layout::OFF_READER_PID)
                .load(Ordering::Relaxed),
            foreign,
            "a refused attach must not steal reader_pid"
        );
        drop(holder);
        cleanup(&path);
    }

    #[test]
    fn test_writer_drop_only_clears_its_own_pid() {
        let path = tmp_ring_path("testwriterpid");
        let g = proto_geometry();
        let writer = TestRingWriter::create_or_attach(&path, g).unwrap();
        let checker = RingReader::create_or_attach(&path, g).unwrap();
        let ours = std::process::id() as u64;
        let foreign = ours.wrapping_add(1);
        checker
            .map
            .header_atomic(layout::OFF_WRITER_PID)
            .store(foreign, Ordering::Relaxed);

        drop(writer);

        assert_eq!(
            checker
                .map
                .header_atomic(layout::OFF_WRITER_PID)
                .load(Ordering::Relaxed),
            foreign,
            "dropping a test writer must not clear a newer writer's pid"
        );
        drop(checker);
        cleanup(&path);
    }
}
