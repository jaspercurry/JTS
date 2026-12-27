// SPDX-FileCopyrightText: 2026 Jasper Curry
//
// SPDX-License-Identifier: Apache-2.0
//
// JTS SHM ping-pong ring, C11 writer and reader cores (pure, no ALSA).
//
// C side of the SHM contract v1 in rust/jasper-ring/src/lib.rs. The offsets and
// limits here are pinned to rust/jasper-ring/layout.json by test_ring_core.c:
// change both sides in the same commit.
//
// pcm_jts_ring.c is the caller. SPSC: the writer publishes one slot at a time
// with Release on write_seq; the reader consumes with Acquire on write_seq and
// Release on read_seq.

#ifndef JTS_RING_SHM_H
#define JTS_RING_SHM_H

#include <stdatomic.h>
#include <stddef.h>
#include <stdint.h>

// A locked fallback for 8-byte atomics would not be sound in shared memory
// between processes.
_Static_assert(ATOMIC_LLONG_LOCK_FREE == 2,
               "JTS ring requires lock-free 8-byte atomics");

#define JTS_RING_MAGIC 0x4A52494Eu /* "JRIN" little-endian */
#define JTS_RING_VERSION 1u
#define JTS_RING_HEADER_BYTES 128u
#define JTS_RING_SAMPLE_FORMAT_S16LE 1u
#define JTS_RING_SAMPLE_FORMAT_S32LE 2u

// The one rate a JTS ring carries; the paced waits divide by it. Rust twin:
// `jasper_pcm::SAMPLE_RATE`.
#define JTS_RING_RATE_HZ 48000u

// Channel accept-set for the wire. Floor 2: every producer is at least a stereo
// program; the layout can hold mono but policy refuses it. Ceiling 8: the
// widest registered DAC (DAC8x); jasper-outputd bounds
// JASPER_OUTPUTD_ACTIVE_CHANNELS by `jasper_ring`'s copy.
#define JTS_RING_MIN_CHANNELS 2u
#define JTS_RING_MAX_CHANNELS 8u

// Slot-payload ceiling (bytes). Create ftruncates JTS_RING_HEADER_BYTES +
// n_slots * slot_bytes straight from the requested geometry (period_frames is
// otherwise checked only "> 0"), so this keeps a bad geometry from asking the
// kernel for an unbounded file. Shipped worst case: 8 ch x S32 x 128 frames =
// 4096 B.
#define JTS_RING_MAX_SLOT_BYTES 65536u

#define JTS_RING_MIN_SLOTS 2u
// Ceiling 16: CamillaDSP negotiates buffer = next_pow2(max(3*chunksize,
// 4*min_period)) and drives its rate controller toward `target_level` frames of
// device delay. With slot_frames pinned at 128, n_slots is the ONLY axis for
// buffer depth (buffer = n_slots * period_frames). A 512-frame buffer sits
// below a negotiated 1024 and a target_level of 1536, so the controller chases
// an unreachable target and drives the writer full into stall/underrun
// flapping. 16 slots = 2048 frames clear both. See ADR-0261.
#define JTS_RING_MAX_SLOTS 16u

// Writer liveness window (ns): past this heartbeat age the peer counts as gone.
// Mirrors the Rust WRITER_LIVENESS_TIMEOUT_NS.
//
// THE HEARTBEAT OWNS OBSERVABILITY, THE LOCK OWNS EXCLUSIVITY. A C writer holds
// an EXCLUSIVE flock on <ring>.writer.lock for the life of its mapping. The
// kernel releases the lock on process death, SIGKILL included; the heartbeat is
// stamped on publish, so a SIGKILLed writer leaves it frozen, and for up to
// this window foreign_writer_is_live refuses a fresh writer although the lock
// is free.
//
// So a ring writer's RestartSec must not fall below this window, or a fast
// respawn gets an avoidable -EBUSY; with a tight start limit that loop PARKS
// the unit. jasper-camilla (RestartSec=2) sits ON the boundary;
// jasper-snapclient (3 s) clears it, pinned by
// tests/route/test_grouping_ring_platform.py. The window is pinned by
// test_writer_lock_survives_a_sigkilled_incumbent.
//
// A Rust `RingWriter` does not take the lock (fan-in owns Ring A by
// construction), so on a Rust-written ring the heartbeat is the only
// exclusivity signal.
#define JTS_RING_WRITER_LIVENESS_TIMEOUT_NS 2000000000ull

// One bounded attach budget covers the O_EXCL creator's ftruncate and its
// magic-last publish. A size<header file is not torn until this budget expires:
// the live creator may still be pre-ftruncate.
#define JTS_RING_MAGIC_WAIT_TIMEOUT_MS 100ull
#define JTS_RING_MAGIC_WAIT_STEP_US 200ull

// Cross-language create/attach transaction lock. Both the C ioplug and the Rust
// reader/writer take `<ring path>.open.lock` before classifying an existing
// inode, reclaiming it, or creating a replacement. Bounded so a wedged opener
// cannot stall audio startup.
#define JTS_RING_OPEN_LOCK_SUFFIX ".open.lock"

// Adjacent lock file whose EXCLUSIVE flock a C writer holds for the LIFE of its
// mapping. JTS_RING_OPEN_LOCK_SUFFIX's lock ends with the open transaction.
#define JTS_RING_WRITER_LOCK_SUFFIX ".writer.lock"
#define JTS_RING_OPEN_LOCK_MODE 0660
#define JTS_RING_OPEN_LOCK_WAIT_TIMEOUT_MS 500ull
#define JTS_RING_OPEN_LOCK_WAIT_STEP_US 1000ull
#define JTS_RING_OPEN_MAX_ATTEMPTS 8u

// The SHM header. Multi-byte fields are little-endian (the only targets are
// LE). The u32 config fields are plain because they are written only at init.
typedef struct {
    uint32_t magic;                        // 0
    uint32_t version;                      // 4
    uint32_t rate;                         // 8
    uint32_t channels;                     // 12
    uint32_t sample_format;                // 16
    uint32_t period_frames;                // 20
    uint32_t n_slots;                      // 24
    uint32_t _pad;                         // 28
    _Atomic uint64_t writer_epoch;         // 32
    _Atomic uint64_t write_seq;            // 40
    _Atomic uint64_t read_seq;             // 48
    _Atomic uint64_t writer_pid;           // 56
    _Atomic uint64_t writer_heartbeat_ns;  // 64
    _Atomic uint64_t reader_pid;           // 72
    _Atomic uint64_t reader_heartbeat_ns;  // 80
    uint32_t futex_word;                   // 88 (reserved, zero in v1)
    uint8_t reserved[JTS_RING_HEADER_BYTES - 92]; // 92..128
} jts_ring_header_t;

_Static_assert(sizeof(jts_ring_header_t) == JTS_RING_HEADER_BYTES,
               "ring header must be exactly 128 bytes");
_Static_assert(offsetof(jts_ring_header_t, magic) == 0, "magic@0");
_Static_assert(offsetof(jts_ring_header_t, version) == 4, "version@4");
_Static_assert(offsetof(jts_ring_header_t, rate) == 8, "rate@8");
_Static_assert(offsetof(jts_ring_header_t, channels) == 12, "channels@12");
_Static_assert(offsetof(jts_ring_header_t, sample_format) == 16, "sample_format@16");
_Static_assert(offsetof(jts_ring_header_t, period_frames) == 20, "period_frames@20");
_Static_assert(offsetof(jts_ring_header_t, n_slots) == 24, "n_slots@24");
_Static_assert(offsetof(jts_ring_header_t, _pad) == 28, "_pad@28");
_Static_assert(offsetof(jts_ring_header_t, writer_epoch) == 32, "writer_epoch@32");
_Static_assert(offsetof(jts_ring_header_t, write_seq) == 40, "write_seq@40");
_Static_assert(offsetof(jts_ring_header_t, read_seq) == 48, "read_seq@48");
_Static_assert(offsetof(jts_ring_header_t, writer_pid) == 56, "writer_pid@56");
_Static_assert(offsetof(jts_ring_header_t, writer_heartbeat_ns) == 64, "writer_heartbeat_ns@64");
_Static_assert(offsetof(jts_ring_header_t, reader_pid) == 72, "reader_pid@72");
_Static_assert(offsetof(jts_ring_header_t, reader_heartbeat_ns) == 80, "reader_heartbeat_ns@80");
_Static_assert(offsetof(jts_ring_header_t, futex_word) == 88, "futex_word@88");
_Static_assert(offsetof(jts_ring_header_t, reserved) == 92, "reserved@92");

typedef struct {
    uint32_t rate;
    uint32_t channels;
    uint32_t sample_format;
    uint32_t period_frames;
    uint32_t n_slots;
} jts_ring_geometry_t;

typedef struct {
    void *base;          // mmap base (the header, then slots)
    size_t map_len;      // mmapped byte length
    int fd;              // the shm fd
    jts_ring_geometry_t geometry;
    uint64_t write_seq;  // local mirror of the header write_seq
    size_t slot_bytes;
    uint64_t published_slots;
    uint64_t drop_no_reader;   // no live reader
    uint64_t full_waits;       // publishes that had to wait for space
    // EXCLUSIVE flock (see JTS_RING_WRITER_LOCK_SUFFIX). -1 = NOT HELD:
    // acquire_writer_lock could not open or chmod the lock file, so this writer
    // runs on the heartbeat guard alone. A writer REFUSED the lock never gets a
    // struct.
    //
    // jts_ring_writer_close releases this fd AFTER its
    // `if (!w || !w->base) return;` guard, so never store the fd before the
    // mapping without moving the release ahead of that guard.
    int writer_lock_fd;
} jts_ring_writer_t;

typedef enum {
    JTS_RING_PUBLISH_OK = 0,      // published into the ring
    JTS_RING_PUBLISH_DROPPED = 1, // no live reader: free-ran, dropped the frames
} jts_ring_publish_result_t;

// The reader's attached ring (Ring A capture). The writer borrows read_seq only
// on its no-live-reader free-run path (the SPSC contract is in
// rust/jasper-ring/src/lib.rs).
typedef struct {
    void *base;          // mmap base (the header, then slots)
    size_t map_len;      // mmapped byte length
    int fd;              // the shm fd
    jts_ring_geometry_t geometry;
    uint64_t read_seq;   // local mirror of the header read_seq
    uint64_t last_epoch; // last-observed writer_epoch; a change = writer reattach
    size_t slot_bytes;
    int saw_filled;      // 0 until the first Filled read (startup-vs-steady empty split)
    uint64_t frames_read_slots;
    uint64_t empty_reads;        // ring-empty reads AFTER the first fill
    uint64_t startup_empty_reads; // ring-empty reads BEFORE the first fill
    uint64_t reader_resyncs;     // W - R > n_slots; should be 0
    uint64_t epoch_resets;       // writer reattached
} jts_ring_reader_t;

typedef enum {
    JTS_RING_SLOT_FILLED = 1, // copied into `out`; read_seq advanced
    JTS_RING_SLOT_EMPTY = 0,  // ring empty; `out` zero-filled
} jts_ring_slot_read_t;

// --- Geometry helpers (pure) ---

size_t jts_ring_slot_bytes(const jts_ring_geometry_t *g);
size_t jts_ring_samples_per_slot(const jts_ring_geometry_t *g);
size_t jts_ring_file_size(const jts_ring_geometry_t *g);
// The ONE place the format enum becomes a width. An unrecognized id answers 2,
// for bounded diagnostic sizing: jts_ring_geometry_validate rejects it before
// any mapping. Rust's Geometry::bytes_per_sample returns Err there.
size_t jts_ring_bytes_per_sample(uint32_t sample_format);
// Returns 0 on valid, non-zero (a static reason string is set via *reason) on
// an unsupported geometry. Both ends of the wire must accept exactly the same
// set as `jasper_ring::Geometry::validate_self`: a geometry one end creates but
// the other refuses fails at attach on the Pi.
int jts_ring_geometry_validate(const jts_ring_geometry_t *g, const char **reason);

// --- Writer attach / publish / close ---

// Create-or-attach as the WRITER: O_EXCL create (init + magic-last) or attach
// (bounded size+magic wait + geometry validation against `expected`). On attach
// the writer bumps writer_epoch and continues from the stored write_seq.
// Returns 0 on success, a negative errno on a fatal error. The magic-invalid
// reclaim runs only on an absolute /dev/shm/jts-ring/... path.
int jts_ring_writer_open(const char *path, const jts_ring_geometry_t *expected,
                         jts_ring_writer_t *out);

// Publish one slot from `slot` — exactly jts_ring_slot_bytes(&w->geometry)
// bytes of interleaved samples in the ring's declared format; the payload is
// never interpreted. Ring full: a live reader gets a bounded, clamped wait; a
// dead or absent one means FREE-RUN: advance read_seq on its behalf (Release),
// drop the oldest slot, and publish over the freed lap
// (JTS_RING_PUBLISH_DROPPED), so CamillaDSP never wedges when outputd is down.
// Always updates writer_heartbeat_ns.
//
// Do not turn the free-run into a bare drop-newest: advancing read_seq is what
// bounds occupancy, and jts_ring_pointer_report below depends on that.
jts_ring_publish_result_t jts_ring_writer_publish(jts_ring_writer_t *w,
                                                  const void *slot);

// Slots in flight (W - R).
uint64_t jts_ring_writer_occupancy_slots(const jts_ring_writer_t *w);

// True (1) iff a reader is live: reader_pid != 0 AND its heartbeat is younger
// than JTS_RING_WRITER_LIVENESS_TIMEOUT_NS.
int jts_ring_writer_reader_is_live(const jts_ring_writer_t *w);

// True (1) iff a publish would proceed without blocking: the ring has space OR
// there is no live reader (publish free-run-drops at once).
int jts_ring_writer_can_accept(const jts_ring_writer_t *w);

// Clears writer_pid only if ours. Safe on a zeroed struct.
void jts_ring_writer_close(jts_ring_writer_t *w);

// --- Reader attach / consume / close (Ring A CAPTURE direction) ---

// Create-or-attach as the READER, on the writer's terms above, then resync
// read_seq = write_seq and publish it (Release). SPSC GUARD: the ring tolerates
// EXACTLY ONE reader. A live foreign reader_pid (pid != 0, pid != getpid(),
// heartbeat younger than the liveness window) refuses the open with -EBUSY and
// stamps nothing; a stray `arecord -D jts_ring_capture` would corrupt read_seq.
// The Rust `RingReader` runs the same predicate over the same fields and
// window. Returns 0 on success, a negative errno on a fatal error (-EBUSY on a
// live foreign reader, -EINVAL on geometry mismatch).
int jts_ring_reader_open(const char *path, const jts_ring_geometry_t *expected,
                         jts_ring_reader_t *out);

// Consume the OLDEST unread slot into `out` (jts_ring_slot_bytes bytes, as for
// publish). NEVER blocks. Stamps reader_heartbeat + observes epoch on EVERY
// call, filled or not: the writer's block-vs-drop gate reads that heartbeat. If
// W - R > n_slots, it resyncs rather than read a slot the writer may be
// mid-overwriting.
jts_ring_slot_read_t jts_ring_reader_consume(jts_ring_reader_t *r, void *out);

// Slots readable right now (W - R).
uint64_t jts_ring_reader_occupancy_slots(const jts_ring_reader_t *r);

// Clears reader_pid only if ours: a later reader that stamped its own pid must
// keep its presence. Safe on a zeroed struct.
void jts_ring_reader_close(jts_ring_reader_t *r);

uint64_t jts_ring_monotonic_ns(void);

// CLOCK_MONOTONIC_RAW ns — the governor's base. CLOCK_MONOTONIC is
// NTP-disciplined, and slew would bind the governor against healthy hardware.
uint64_t jts_ring_monotonic_raw_ns(void);

// Rate headroom, ppm. The governed quantity is a DIFFERENCE of independent
// clocks (the wire's crystal vs this Pi's), so a crystal's own +-100 ppm spec
// is the wrong size: this fleet's dongle measures ~667 ppm, and 2667 ppm has
// been measured for the same two-crystal problem. An exact reciprocal of 1e6
// keeps the refill integral. See ADR-0261.
//
// Test bars belong against the DERIVED bound, not against this number flat.
// Every truncation in the path rounds DOWN, so a finite measurement adds one
// period of grant quantization at each end of a window:
//     observed_ppm <= HEADROOM_PPM + 1e6*(2*period_frames)/(rate*T) + instrument
// At a 128-frame period that is 2589 ppm over 60 s. It holds only for a window
// with no stream start, reattach or STARVATION EXIT in or immediately before
// it. Each of those releases a one-time quantity, not rate:
//   - start or reattach: + 1e6*(2*buffer_size)/(rate*T), the seed plus the
//     app's standing one-buffer lead: 1422 ppm over 60 s, so 4011 ppm in all.
//   - starvation exit: + 1e6*(buffer_size - period_frames)/(rate*T), the alias
//     clamp's single catch-up step: 667 ppm over 60 s, carried by the CLAMP and
//     not the bucket.
#define JTS_RING_PACE_HEADROOM_PPM 2500ull
#define JTS_RING_PACE_HEADROOM_DIVISOR (1000000ull / JTS_RING_PACE_HEADROOM_PPM)
_Static_assert(JTS_RING_PACE_HEADROOM_DIVISOR * JTS_RING_PACE_HEADROOM_PPM == 1000000ull,
               "pace headroom must divide 1e6 exactly (the refill math is integer)");

// Sub-frame tokens, because the refill is per CALL: at frame resolution every
// call's remainder is discarded — ~0.78% loss against 0.25% headroom, which
// throttles a healthy stream. 1/1024 frame puts the loss at ~8 ppm. Both
// figures are at the governed poll cadence, ~375 calls/s.
#define JTS_RING_PACE_TOKENS_PER_FRAME 1024ull

// Tokens a device at `rate` clocks in `elapsed_ns`, plus the headroom.
//
// OVERFLOW BOUND at the shipped rate 48000, over the whole u64 input range (a
// paused stream can go arbitrarily long between calls). `elapsed_ns * rate/1e9`
// wraps past 4.4 days, silently zeroing a refill; splitting on the second does not:
//   secs             <= (2^64-1)/1e9            = 1.845e10  (584.9 yr)
//   secs*rate*1024   <= 1.845e10 * 48000 * 1024 = 9.07e17
//   rem_ns*rate*1024 <  1e9 * 48000 * 1024      = 4.92e16
//   base + base/400                             <= 9.09e17  = 20x below UINT64_MAX
static inline uint64_t jts_ring_pace_refill_tokens(uint64_t elapsed_ns, uint32_t rate) {
    if (rate == 0) return 0;
    uint64_t secs = elapsed_ns / 1000000000ull;
    uint64_t rem_ns = elapsed_ns % 1000000000ull;
    uint64_t scaled = (uint64_t)rate * JTS_RING_PACE_TOKENS_PER_FRAME;
    uint64_t base = secs * scaled + (rem_ns * scaled) / 1000000000ull;
    return base + base / JTS_RING_PACE_HEADROOM_DIVISOR;
}

static inline uint64_t jts_ring_period_ns(uint32_t period_frames, uint32_t rate) {
    if (rate == 0) return 0;
    return (uint64_t)period_frames * 1000000000ull / (uint64_t)rate;
}

// period/4, clamped to [0.25 ms, 2 ms]: every ungoverned poll and both naps.
static inline uint64_t jts_ring_tick_ns(uint32_t period_frames, uint32_t rate) {
    uint64_t tick_ns = jts_ring_period_ns(period_frames, rate) / 4;
    if (tick_ns < 250000ull) tick_ns = 250000ull;
    if (tick_ns > 2000000ull) tick_ns = 2000000ull;
    return tick_ns;
}

// The timerfd interval. A governed PLAYBACK PCM polls at the period: it waits on
// the bucket, which releases in period grains. CAPTURE is excluded even when the
// field is set — its wake also drives jts_ring_capture_service's wall-clock
// silence gate, and one period critically-samples that gate.
static inline uint64_t jts_ring_timer_cadence_ns(int pace_nominal, int stream_is_playback,
                                                 uint32_t period_frames, uint32_t rate) {
    if (pace_nominal && stream_is_playback) return jts_ring_period_ns(period_frames, rate);
    return jts_ring_tick_ns(period_frames, rate);
}

// --- ioplug pointer core ---
//
// Computes the value the ioplug `pointer` callback returns to ALSA.
// `static inline` here so the plugin (compiled only on-Pi with alsa-lib) and
// the host test run the SAME code. Two rules:
//
//   1. DUAL-MODE in_flight. Reader LIVE -> occupancy*period + stage; reader
//      DEAD -> stage only, so published-but-unread slots discount to 0 and
//      ALSA's `avail` never sticks at 0 on a readerless ring.
//
//   2. REPORTED-POSITION clamp. ALSA infers hw motion in
//      snd_pcm_ioplug_hw_ptr_update as
//        delta = (this_pointer_return - last_pointer_return) mod buffer_size
// so a RAW advance of exactly buffer_size aliases to delta 0: ALSA's hw_ptr
// falls a lap behind and `avail` pins at 0 permanently. A larger advance
// aliases to an apparent backward delta, which is worse. Three shapes produce
// the exact jump: a live reader draining a full ring during an app gap >= one
// buffer duration, the dead-mode discount flip at occupancy == n_slots, and the
// dead->live recovery.
//
// So `last_reported` (pre-modulo) advances at most buffer_size - period_frames
// per call, forward only, and a true full-buffer jump completes over successive
// poll ticks.
//
// The caller returns `reported % buffer_size` to ALSA.

// Cleared on (re)prepare.
typedef struct {
    uint64_t last_reported; // last raw hw_ptr handed to ALSA (pre-modulo)
    // Governor bucket; all three stay zero on an ungoverned PCM. pace_last_ns 0
    // = the governor is not armed.
    uint64_t pace_last_ns; // clock sample at the previous governed call
    uint64_t pace_tokens;  // credit, in 1/1024-frame tokens
    // Cumulative wall time spent binding. NOT frames: `want` is a standing backlog
    // re-presented every call, so summing `want - grant` reads O(call rate).
    uint64_t pace_bound_ns;
    int pace_prev_reader_live; // for the dead->live re-seed edge; 1 after start
} jts_ring_pointer_state_t;

static inline void jts_ring_pointer_state_reset(jts_ring_pointer_state_t *st) {
    st->last_reported = 0;
    st->pace_last_ns = 0;
    st->pace_tokens = 0;
    st->pace_bound_ns = 0;
    st->pace_prev_reader_live = 0;
}

// Arm the bucket and seed it FULL: a real device absorbs its prefill at once,
// and an empty bucket paces that prefill at the ceiling (a 57 s startup bind
// measured on hardware). `prev_reader_live` starts at 1 so an already-live
// reader is not read as a dead->live edge and re-seeded on top. Clock is forced
// nonzero: 0 is the not-armed sentinel.
static inline void jts_ring_pace_arm(jts_ring_pointer_state_t *st, int pace_nominal,
                                     int stream_is_playback, uint64_t now_ns,
                                     uint64_t buffer_size) {
    if (!pace_nominal || !stream_is_playback) return;
    st->pace_last_ns = (now_ns == 0) ? 1 : now_ns;
    st->pace_tokens = buffer_size * JTS_RING_PACE_TOKENS_PER_FRAME;
    st->pace_prev_reader_live = 1;
}

// Arming belongs at PREPARE, not at START: a PCM can transfer indefinitely
// while still PREPARED (with start_threshold > period and a dead reader, ALSA's
// start condition never trips), and an unarmed bucket leaves that as ungoverned
// free-run.
static inline void jts_ring_pointer_prepare(jts_ring_pointer_state_t *st, int pace_nominal,
                                            int stream_is_playback, uint64_t now_ns,
                                            uint64_t buffer_size) {
    jts_ring_pointer_state_reset(st);
    jts_ring_pace_arm(st, pace_nominal, stream_is_playback, now_ns, buffer_size);
}

// THE PACING GOVERNOR, PLAYBACK only. Without it a stalled reader let this
// ring's writer storm at 763x where a live one held it to 1.00x (See ADR-0261).
// CAPTURE must never call it: a bind there would starve camilla on a DAC-vs-Pi
// clock difference.
//
// A token bucket. Each call refills by what a nominal device would have clocked
// since the previous call plus the headroom, caps at `buffer_size`, and grants
// at most what it holds. Returns `honest` unchanged when the bucket covers the
// whole advance; otherwise `last_reported + granted`, floored to a period
// multiple.
//
// Runs BEFORE the clamp so it sees the app's real demand, not one truncated to
// buffer - period.
//
// Anchored to the PREVIOUS call, not to a fixed point: an absolute anchor would
// integrate a persistent clock difference without bound — a deficit that binds
// a healthy stream, or a surplus released in one burst when the reader dies.
// The cap bounds a burst to one buffer, however long the stream idled.
//
// Re-seeds on the reader's dead->live edge, so the re-prepared device gets its
// prefill again. The liveness window (2 s) bounds that: flapping caps at one
// buffer per 2 s = 1024 f/s against 48000, ~2.1%.
//
// A restarted reader starts with empty buffers that only the headroom surplus
// refills, so re-lock takes at least downstream_buffer/headroom — 42.67 ms /
// 2500 ppm = ~17 s (~44 s observed on hardware). Do not size the re-seed to the
// consumer's buffer to shorten that: the plugin cannot know foreign buffers.
static inline uint64_t jts_ring_pace_apply(jts_ring_pointer_state_t *st, uint64_t honest,
                                           int pace_nominal, uint64_t now_ns, uint32_t rate,
                                           uint64_t buffer_size, uint32_t period_frames,
                                           int reader_live) {
    if (!pace_nominal || st->pace_last_ns == 0) return honest;
    // A backward clock sample refills nothing rather than underflowing.
    uint64_t dt = (now_ns > st->pace_last_ns) ? (now_ns - st->pace_last_ns) : 0;
    st->pace_last_ns = now_ns;
    uint64_t cap = buffer_size * JTS_RING_PACE_TOKENS_PER_FRAME;
    if (reader_live && !st->pace_prev_reader_live) st->pace_tokens = cap; // reattach
    st->pace_prev_reader_live = reader_live;
    st->pace_tokens += jts_ring_pace_refill_tokens(dt, rate);
    if (st->pace_tokens > cap) st->pace_tokens = cap;

    uint64_t want = (honest > st->last_reported) ? (honest - st->last_reported) : 0;
    if (want == 0) return honest; // nothing to grant; the clamp holds the floor
    uint64_t affordable = st->pace_tokens / JTS_RING_PACE_TOKENS_PER_FRAME;
    if (want <= affordable) {
        st->pace_tokens -= want * JTS_RING_PACE_TOKENS_PER_FRAME;
        return honest;
    }
    uint64_t grant = affordable;
    if (period_frames > 0) grant -= grant % (uint64_t)period_frames;
    st->pace_tokens -= grant * JTS_RING_PACE_TOKENS_PER_FRAME;
    st->pace_bound_ns += dt;
    return st->last_reported + grant;
}

// Bind/release edge detection; the plugin only prints the result.
typedef enum {
    JTS_RING_PACE_LOG_NONE = 0,
    JTS_RING_PACE_LOG_BIND = 1,
    JTS_RING_PACE_LOG_RELEASE = 2,
} jts_ring_pace_log_event_t;

typedef struct {
    uint64_t prev_bound_ns; // pace_bound_ns at the previous call
    uint64_t last_log_ns;   // when the standing bind was announced; 0 = never
    int bound;              // last announced state
} jts_ring_pace_log_state_t;

// EDGES only (a bound governor is the steady state under a dead reader), one
// bind per `interval_ns`; a suppressed bind leaves `bound` clear so its release
// is suppressed with it. `last_log_ns == 0` is a SENTINEL, never a timestamp to
// subtract from: `now_ns` is CLOCK_MONOTONIC_RAW, so a PCM opened inside the
// first interval after boot would lose its first bind.
static inline jts_ring_pace_log_event_t
jts_ring_pace_log_step(jts_ring_pace_log_state_t *ls, uint64_t bound_ns, uint64_t now_ns,
                       uint64_t interval_ns) {
    int bound_now = bound_ns > ls->prev_bound_ns;
    ls->prev_bound_ns = bound_ns;
    if (bound_now == ls->bound) return JTS_RING_PACE_LOG_NONE;
    if (bound_now && ls->last_log_ns != 0 && now_ns - ls->last_log_ns < interval_ns) {
        return JTS_RING_PACE_LOG_NONE;
    }
    ls->bound = bound_now;
    if (bound_now) {
        ls->last_log_ns = now_ns;
        return JTS_RING_PACE_LOG_BIND;
    }
    return JTS_RING_PACE_LOG_RELEASE;
}

typedef struct {
    uint64_t appl_frames;    // ALSA appl_ptr mirror
    uint64_t occupancy_slots; // write_seq - read_seq
    uint64_t stage_frames;   // frames staged but not yet a whole slot
    uint32_t period_frames;  // frames per slot
    uint64_t buffer_size;    // n_slots * period_frames (== ALSA buffer)
    int reader_live;         // 1 iff a reader heartbeat is fresh
    int pace_nominal;        // governor opt-in (jts_ring_pace_apply); 0 = ungoverned
    uint64_t now_ns;         // from jts_ring_monotonic_raw_ns()
    uint32_t rate;
} jts_ring_pointer_inputs_t;

static inline uint64_t
jts_ring_pointer_clamp(jts_ring_pointer_state_t *st, uint64_t honest,
                       uint64_t buffer_size, uint32_t period_frames) {
    uint64_t last = st->last_reported;
    uint64_t advance = (honest > last) ? (honest - last) : 0;
    uint64_t max_advance = (buffer_size > (uint64_t)period_frames)
                               ? (buffer_size - (uint64_t)period_frames)
                               : 0;
    if (advance > max_advance) advance = max_advance;
    st->last_reported = last + advance;
    return st->last_reported;
}

// The RAW (pre-modulo) hw_ptr; the caller returns `result % buffer_size`. The
// caller samples occupancy and liveness and passes them in.
static inline uint64_t jts_ring_pointer_report(jts_ring_pointer_state_t *st,
                                               const jts_ring_pointer_inputs_t *in) {
    uint64_t in_flight;
    if (in->reader_live) {
        in_flight = in->occupancy_slots * (uint64_t)in->period_frames + in->stage_frames;
    } else {
        in_flight = in->stage_frames;
    }
    // Clamp against a sample race where occupancy is read a hair before
    // appl_frames is updated.
    uint64_t honest = (in->appl_frames >= in_flight) ? (in->appl_frames - in_flight) : 0;

    honest = jts_ring_pace_apply(st, honest, in->pace_nominal, in->now_ns, in->rate,
                                 in->buffer_size, in->period_frames, in->reader_live);

    return jts_ring_pointer_clamp(st, honest, in->buffer_size, in->period_frames);
}

// --- ioplug CAPTURE pointer core (Ring A) ---
//
// Mirrors the playback core, clamp included, with two things flipped:
//
//   * ROLES. The ioplug is the READER and hw_ptr tracks the WRITER's PUBLISH:
//     hw = appl_frames + readable. ALSA grants `transfer` at most avail =
//     readable frames.
//
//   * THE DUAL MODE. A DEAD WRITER must keep avail open: its ring never
//     refills, so an honest `readable` (= 0) would block camilla in poll on a
//     producer that is gone and push it toward capture-error/prepare flap
//     during a routine fanin restart. So the caller FABRICATES one period of
//     silence per period of real time (`pending_silence_frames`). Writer ALIVE
//     + ring empty is different: readable is 0, camilla blocks in poll, and
//     that block IS the pacing. Never fabricate silence while the writer is
//     alive.
typedef struct {
    uint64_t appl_frames;    // frames the app has READ, real + silence
    uint64_t occupancy_slots; // write_seq - read_seq
    uint64_t destage_frames; // copied from a slot but not yet returned to the app
    uint64_t pending_silence_frames; // armed but not yet consumed
    uint32_t period_frames;  // frames per slot
    uint64_t buffer_size;    // n_slots * period_frames (== ALSA buffer)
} jts_ring_capture_pointer_inputs_t;

// Bound a raw capture occupancy to what the reader will SERVE:
// jts_ring_reader_consume resolves an out-of-range W - R by a resync to the tip
// (readable 0). Every avail/readable path MUST apply this BEFORE reporting, or
// a transient garbage occupancy is ratcheted into the forward-only
// `last_reported` and becomes PERMANENT phantom avail: ALSA then grants
// `transfer` frames the refill path cannot serve, and its rw loop spins hot on
// a 0-frame transfer without ever polling (an RLIMIT_RTTIME SIGKILL).
static inline uint64_t jts_ring_capture_occupancy_bounded(uint64_t occupancy_slots,
                                                          uint32_t n_slots) {
    return (occupancy_slots > (uint64_t)n_slots) ? 0 : occupancy_slots;
}

// The RAW (pre-modulo) capture hw_ptr; the caller returns
// `result % buffer_size`.
static inline uint64_t
jts_ring_capture_pointer_report(jts_ring_pointer_state_t *st,
                                const jts_ring_capture_pointer_inputs_t *in) {
    uint64_t occupancy = jts_ring_capture_occupancy_bounded(
        in->occupancy_slots,
        (in->period_frames > 0) ? (uint32_t)(in->buffer_size / in->period_frames) : 0);
    uint64_t readable = occupancy * (uint64_t)in->period_frames +
                        in->destage_frames + in->pending_silence_frames;
    uint64_t honest = in->appl_frames + readable;

    return jts_ring_pointer_clamp(st, honest, in->buffer_size, in->period_frames);
}

// --- ioplug CAPTURE silence and transfer core (Ring A) ---

typedef struct {
    // One slot copied out of the ring, drained across reads. The caller owns
    // these jts_ring_reader_t.slot_bytes bytes.
    uint8_t *stage;
    size_t stage_frames; // still UNREAD: the next read starts at period - this
    // Writer-dead silence armed but not yet read, one period at most. Without
    // it a COLD-START dead-writer ring (an `arecord` open probe with no fanin)
    // never advances hw and never ends.
    uint64_t pending_silence_frames;
    uint64_t silence_periods; // served
    uint64_t last_silence_ns; // when last armed; 0 = not since the last real data
} jts_ring_capture_t;

// The per-wake step: resync an overrun reader, then arm one period of silence
// if the writer is dead and nothing real is left to read. `now_ns` is from
// jts_ring_monotonic_ns(), the clock of the heartbeats.
void jts_ring_capture_service(jts_ring_capture_t *c, jts_ring_reader_t *r, uint64_t now_ns);

// Copy up to `frames` frames into `dst`, across slots. Returns the frames
// delivered; 0 = the caller must block (writer alive, ring empty, nothing
// armed). NEVER blocks.
size_t jts_ring_capture_read(jts_ring_capture_t *c, jts_ring_reader_t *r, void *dst,
                             size_t frames);

#endif // JTS_RING_SHM_H
