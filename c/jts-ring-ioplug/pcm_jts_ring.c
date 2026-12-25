// SPDX-FileCopyrightText: 2026 Jasper Curry
//
// SPDX-License-Identifier: Apache-2.0
//
// JTS Ring — ALSA ioplug (`pcm.jts_ring`), both directions: playback publishes
// slots, capture reads them. jts_ring_shm.c owns the SHM transport;
// jts_ring_shm.h owns pointer advancement, peer liveness and pacing.
//
// Ring depth must exceed CamillaDSP's target_level: n_slots >=
// ceil(target_level / period_frames). Otherwise its rate controller chases a
// delay the ring cannot reach.
//
// The other process cannot signal our eventfd through SHM, so a timerfd
// (jts_ring_timer_cadence_ns) wakes the poll and readiness is sampled on each
// tick.
//
// CONSUMER REALITY: CamillaDSP 4.x raw-polls snd_pcm_poll_descriptors and never
// calls snd_pcm_poll_descriptors_revents. Capture must service the timer from
// both `pointer` (via snd_pcm_avail_update) and poll_revents (snd_pcm_wait).
// Otherwise the undrained timerfd stays readable and dead-writer silence is
// never armed: the capture thread spins until LimitRTTIME=200000 kills it.

#include "jts_ring_shm.h"

#include <alsa/asoundlib.h>
#include <alsa/pcm_external.h> // SND_PCM_PLUGIN_DEFINE_FUNC / _SYMBOL
#include <alsa/pcm_ioplug.h>
#include <errno.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/timerfd.h>
#include <time.h>
#include <unistd.h>

#define JTS_RING_DEFAULT_PATH "/dev/shm/jts-ring/content.ring"
#define JTS_RING_DEFAULT_PERIOD 128
#define JTS_RING_DEFAULT_SLOTS 2
#define JTS_RING_PATH_BYTES 256
// Wire defaults for a conf.d block that declares neither `format` nor
// `channels`. jasper.fanin.ring_conf mirrors them.
#define JTS_RING_DEFAULT_FORMAT JTS_RING_SAMPLE_FORMAT_S16LE
#define JTS_RING_DEFAULT_CHANNELS 2

typedef struct {
    snd_pcm_ioplug_t io;
    // Exactly ONE is used per PCM, selected by io.stream.
    jts_ring_writer_t writer;
    jts_ring_reader_t reader;
    char path[JTS_RING_PATH_BYTES];
    uint32_t period_frames;
    uint32_t n_slots;
    // The wire this PCM declares in the conf.d. Set once at open.
    uint32_t channels;
    uint32_t sample_format; // JTS_RING_SAMPLE_FORMAT_*
    // Governor opt-in from the conf.d (default 0); jts_ring_pace_apply owns
    // what it means.
    int pace_nominal;
    jts_ring_pace_log_state_t pace_log;
    uint64_t pace_bind_bound_ns;        // pace_bound_ns when the standing bind began
    int opened; // writer/reader attached
    // PLAYBACK: frames accumulate here until a full slot is ready. CAPTURE: one
    // slot copied out of the ring, drained across readi() calls, with
    // `stage_frames` = frames still UNREAD, so the next read starts at
    // stage_capacity_frames - stage_frames. Byte-typed: use frame_bytes() for
    // the stride.
    uint8_t *stage;
    size_t stage_frames;
    size_t stage_capacity_frames; // == period_frames
    // Total frames ACCEPTED from / DELIVERED to the app (== ALSA appl_ptr).
    snd_pcm_uframes_t appl_frames;
    // CAPTURE writer-dead silence. When the writer is heartbeat-dead and the
    // real ring is empty, capture_service_tick arms one period of pending
    // silence, bounded so avail never runs away. The pointer report adds it to
    // `readable`; the transfer callback consumes it as zeros. Without it a
    // COLD-START dead-writer ring (an `arecord` open probe with no fanin) never
    // advances hw and never ends.
    uint64_t pending_silence_frames;
    uint64_t silence_periods;        // logged at close
    // Transfer calls that could deliver NOTHING although ALSA's avail gate
    // granted frames. Each one sleeps one tick, so alsa-lib's rw loop (which
    // only poll-waits at avail == 0) cannot spin an RT thread into the
    // RLIMIT_RTTIME SIGKILL. Should stay 0; logged at close.
    uint64_t transfer_starved_naps;
    // Failed jts_ring_scrub_mmap_area calls; the first one per PCM is logged.
    // Should stay 0.
    uint64_t scrub_failures;
    // When silence was last armed (CLOCK_MONOTONIC); 0 = not armed since the
    // last real data. See capture_service_tick.
    uint64_t last_silence_ns;
    // Reported-position state; see jts_ring_pointer_report and
    // jts_ring_capture_pointer_report. Reset on (re)prepare.
    jts_ring_pointer_state_t ptr_state;
    int timer_fd;
} jts_ring_pcm_t;

// The ONE place the plugin turns (format, channels) into a copy stride.
static size_t frame_bytes(const jts_ring_pcm_t *p) {
    return jts_ring_bytes_per_sample(p->sample_format) * (size_t)p->channels;
}

static jts_ring_geometry_t pcm_geometry(const jts_ring_pcm_t *p) {
    jts_ring_geometry_t g = {
        .rate = JTS_RING_RATE_HZ,
        .channels = p->channels,
        .sample_format = p->sample_format,
        .period_frames = p->period_frames,
        .n_slots = p->n_slots,
    };
    return g;
}

// The bounded nap both directions use. The timerfd interval is NOT this; see
// arm_timer.
static uint64_t tick_ns_for(uint32_t period_frames) {
    return jts_ring_tick_ns(period_frames, JTS_RING_RATE_HZ);
}

static void arm_timer(jts_ring_pcm_t *p) {
    if (p->timer_fd < 0) return;
    uint64_t tick_ns = jts_ring_timer_cadence_ns(
        p->pace_nominal, p->io.stream == SND_PCM_STREAM_PLAYBACK, p->period_frames,
        JTS_RING_RATE_HZ);
    // tv_nsec must be < 1e9, and a whole period reaches that at or above 48000
    // frames (the conf.d accepts up to 65536).
    struct itimerspec its;
    its.it_interval.tv_sec = (time_t)(tick_ns / 1000000000ull);
    its.it_interval.tv_nsec = (long)(tick_ns % 1000000000ull);
    its.it_value = its.it_interval;
    timerfd_settime(p->timer_fd, 0, &its, NULL);
}

static void disarm_timer(jts_ring_pcm_t *p) {
    if (p->timer_fd < 0) return;
    struct itimerspec its;
    memset(&its, 0, sizeof(its));
    timerfd_settime(p->timer_fd, 0, &its, NULL);
}

// Print what jts_ring_pace_log_step decided.
#define JTS_RING_PACE_LOG_INTERVAL_NS 60000000000ull
static void pace_log_edges(jts_ring_pcm_t *p, uint64_t now_ns) {
    uint64_t bound_ns = p->ptr_state.pace_bound_ns;
    jts_ring_pace_log_event_t ev = jts_ring_pace_log_step(&p->pace_log, bound_ns, now_ns,
                                                          JTS_RING_PACE_LOG_INTERVAL_NS);
    if (ev == JTS_RING_PACE_LOG_NONE) return;
    // Print THIS bind's length beside the cumulative ledger: a bind whose
    // predecessor was window-suppressed could otherwise be sized only from two
    // lines that may be an hour apart.
    if (ev == JTS_RING_PACE_LOG_BIND) p->pace_bind_bound_ns = bound_ns;
    uint64_t delta_ns = bound_ns - p->pace_bind_bound_ns;
    SNDERR("jts_ring: pace %s path=%s bound_s=%llu.%03llu (+%llu.%03llu this bind)",
           ev == JTS_RING_PACE_LOG_BIND ? "bind" : "release", p->path,
           (unsigned long long)(bound_ns / 1000000000ull),
           (unsigned long long)((bound_ns / 1000000ull) % 1000ull),
           (unsigned long long)(delta_ns / 1000000000ull),
           (unsigned long long)((delta_ns / 1000000ull) % 1000ull));
}

// Zero alsa-lib's emulated mmap area. With mmap_rw=0 it is alsa-lib's own
// malloc, never zeroed, and a rate-converting plug chain commits whole slave
// periods with an unwritten head (rate_samplerate.c right-aligns a short
// conversion). After the first prepare that head is uninitialised process heap;
// after a flush it is the previous session's samples. See #3443.
//
// The PREPARED assertion is needed on EVERY prepare: snd_pcm_mmap_begin gates
// on P_STATE_RUNNABLE, ioplug carries OPEN into the first prepare and SETUP
// after every drop/drain (a flush is drop+prepare), and it assigns PREPARED
// only after this callback returns. Without it the scrub returns -EBADFD on
// every non-XRUN prepare and the leak is back.
static void jts_ring_scrub_mmap_area(snd_pcm_ioplug_t *io) {
    // With RW access and mmap_rw=0 alsa-lib never maps an area, so nothing can
    // leak.
    if (io->access != SND_PCM_ACCESS_MMAP_INTERLEAVED)
        return;
    snd_pcm_ioplug_set_state(io, SND_PCM_STATE_PREPARED);
    const snd_pcm_channel_area_t *areas;
    snd_pcm_uframes_t offset;
    snd_pcm_uframes_t frames = io->buffer_size;
    // Re-entering alsa-lib from our own prepare is safe: ioplug unlocks the pcm
    // around the callback and its mutex is recursive. Do NOT precede this with
    // snd_pcm_avail_update, which runs our pointer callback before ptr_state is
    // reset for the new session.
    int rc = snd_pcm_mmap_begin(io->pcm, &areas, &offset, &frames);
    if (rc == 0) {
        snd_pcm_areas_silence(areas, offset, io->channels, frames, io->format);
        return;
    }
    // A failed scrub must not fail the prepare (that is a silent session), but
    // it must be visible: the #3443 leak is open again.
    jts_ring_pcm_t *p = io->private_data;
    if (++p->scrub_failures == 1) {
        SNDERR("jts_ring: playback mmap-area scrub failed rc=%d on %s — "
               "pre-audio heap leak (#3443) is unguarded on this lane",
               rc, p->path);
    }
}

static int jts_ring_prepare(snd_pcm_ioplug_t *io) {
    jts_ring_pcm_t *p = io->private_data;
    if (!p->opened) {
        jts_ring_geometry_t g = pcm_geometry(p);
        int rc = jts_ring_writer_open(p->path, &g, &p->writer);
        if (rc != 0) {
            // -EBUSY: a live foreign writer owns the ring. Pass it on so a
            // stray second playback opener (an `aplay -D` by hand) sees EBUSY
            // rather than interleaving its slots into the incumbent's stream.
            SNDERR("jts_ring: writer_open(%s) failed rc=%d%s", p->path, rc,
                   rc == -EBUSY ? " (ring already has a live writer — EBUSY)" : "");
            return rc < 0 ? rc : -EIO;
        }
        p->stage_capacity_frames = p->period_frames;
        p->stage = calloc(p->stage_capacity_frames, frame_bytes(p));
        if (!p->stage) {
            jts_ring_writer_close(&p->writer);
            return -ENOMEM;
        }
        p->opened = 1;
    }
    // ARM the governor here, not at `start`: a PCM can transfer while still
    // PREPARED, and an unarmed bucket does not pace it.
    p->stage_frames = 0;
    p->appl_frames = 0;
    // A converting plug chain re-primes on every prepare; zero the area before
    // its first commit.
    jts_ring_scrub_mmap_area(io);
    jts_ring_pointer_prepare(&p->ptr_state, p->pace_nominal,
                             io->stream == SND_PCM_STREAM_PLAYBACK,
                             jts_ring_monotonic_raw_ns(), (uint64_t)io->buffer_size);
    // The line above zeroed pace_bound_ns, so clear the log ledger with it. A
    // prepare while a bind is STANDING is ordinary XRUN recovery against a dead
    // reader; a stale ledger would read the fallen bound_ns as a release edge
    // and print a delta that underflowed through zero.
    memset(&p->pace_log, 0, sizeof(p->pace_log));
    p->pace_bind_bound_ns = 0;
    return 0;
}

static int jts_ring_start(snd_pcm_ioplug_t *io) {
    jts_ring_pcm_t *p = io->private_data;
    arm_timer(p);
    return 0;
}

static int jts_ring_stop(snd_pcm_ioplug_t *io) {
    jts_ring_pcm_t *p = io->private_data;
    disarm_timer(p);
    return 0;
}

static snd_pcm_sframes_t jts_ring_pointer(snd_pcm_ioplug_t *io) {
    jts_ring_pcm_t *p = io->private_data;
    // `pointer` must return the frame position the reader has DRAINED, not the
    // frames we accepted. ALSA derives avail = buffer_size - (appl_ptr -
    // hw_ptr); CamillaDSP takes buffer_size - avail as the frames still
    // buffered in the device and feeds that to its rate controller and stall
    // detector. Reporting on ACCEPT would starve the rate controller and trip
    // the stall detector on a genuinely-full ring.
    //
    // Before the writer is attached there is no mmap to read occupancy or
    // liveness from, so both stay 0 and hw_ptr tracks appl through the
    // open/prepare handshake.
    int reader_live = p->opened ? jts_ring_writer_reader_is_live(&p->writer) : 0;
    uint64_t occupancy =
        p->opened ? jts_ring_writer_occupancy_slots(&p->writer) : 0;
    uint64_t now_ns = jts_ring_monotonic_raw_ns();
    jts_ring_pointer_inputs_t in = {
        .appl_frames = (uint64_t)p->appl_frames,
        .occupancy_slots = occupancy,
        .stage_frames = (uint64_t)p->stage_frames,
        .period_frames = p->period_frames,
        .buffer_size = (uint64_t)io->buffer_size,
        .reader_live = reader_live,
        .pace_nominal = p->pace_nominal,
        .now_ns = now_ns,
        .rate = JTS_RING_RATE_HZ,
    };
    uint64_t reported = jts_ring_pointer_report(&p->ptr_state, &in);
    pace_log_edges(p, now_ns);
    // Safe modulo: the report never advances >= buffer_size in one call.
    return (snd_pcm_sframes_t)(reported % io->buffer_size);
}

static snd_pcm_sframes_t jts_ring_transfer(snd_pcm_ioplug_t *io,
                                           const snd_pcm_channel_area_t *areas,
                                           snd_pcm_uframes_t offset,
                                           snd_pcm_uframes_t size) {
    jts_ring_pcm_t *p = io->private_data;
    // Interleaved: one contiguous buffer, all channels in areas[0].addr. ALSA
    // gives first/step in BITS.
    const size_t fb = frame_bytes(p);
    const uint8_t *src = (const uint8_t *)areas[0].addr + (areas[0].first / 8) +
                         (size_t)offset * (areas[0].step / 8);

    snd_pcm_uframes_t consumed = 0;
    while (consumed < size) {
        size_t room = p->stage_capacity_frames - p->stage_frames;
        size_t take = (size - consumed) < room ? (size - consumed) : room;
        memcpy(p->stage + p->stage_frames * fb, src + consumed * fb, take * fb);
        p->stage_frames += take;
        consumed += take;

        if (p->stage_frames == p->stage_capacity_frames) {
            // Free-run drop (no live reader) still returns "accepted" so
            // Camilla/aplay never wedge.
            jts_ring_writer_publish(&p->writer, p->stage);
            p->stage_frames = 0;
        }
    }
    p->appl_frames += size;
    return (snd_pcm_sframes_t)size;
}

// The `.delay` callback returns an int status and writes the frame count
// through *delayp. It is NOT the sframes-returning shape.
static int jts_ring_delay(snd_pcm_ioplug_t *io, snd_pcm_sframes_t *delayp) {
    jts_ring_pcm_t *p = io->private_data;
    // In-flight = published-but-unread slots * period_frames + staged frames.
    // This is the HONEST occupancy-derived delay, NOT the dual-mode value that
    // `pointer` uses while the reader is dead.
    //
    // snapclient writes the grouping-ingress ring and reads its own
    // `snd_pcm_delay` as time-to-DAC, so a bond-start window can ask a live
    // WRITER on a readerless ring. The answer is bounded: free-run drops the
    // oldest slot, so it saturates at n_slots*period_frames + (period_frames-1)
    // — 45.3 ms at the grouping ring's 16x128 (See ADR-0261). Discounting the
    // delay here would report the writer's audio as not behind at all, which is
    // worse for a consumer that steers on it.
    uint64_t slots = p->opened ? jts_ring_writer_occupancy_slots(&p->writer) : 0;
    snd_pcm_sframes_t delay =
        (snd_pcm_sframes_t)(slots * p->period_frames + p->stage_frames);
    if (delayp) *delayp = delay;
    return 0;
}

// snd_pcm_drain(): flush whatever is staged and return once the ring is empty
// or the wait budget ends. ALSA's default ioplug drain spins until hw_avail (==
// our `delay`) reaches 0, but the stage only publishes on FULL slots, so a
// partial slot (the common case for an arbitrary-length WAV via aplay) leaves
// delay pinned above 0 and drain HANGS, even with a live reader.
static int jts_ring_drain(snd_pcm_ioplug_t *io) {
    jts_ring_pcm_t *p = io->private_data;
    if (!p->opened) return 0;
    // Zero-pad and publish the partial slot. Do NOT bump appl_frames for the
    // padding: it mirrors ALSA's appl_ptr. ALSA does not interleave
    // pointer/transfer reads while this callback runs, so the one extra
    // published period is never observed.
    if (p->stage_frames > 0) {
        size_t pad_from = p->stage_frames * frame_bytes(p);
        size_t total = p->stage_capacity_frames * frame_bytes(p);
        memset(p->stage + pad_from, 0, total - pad_from);
        jts_ring_writer_publish(&p->writer, p->stage);
        p->stage_frames = 0;
    }
    // Bounded wait for the reader. The tick BUDGET makes this safe for both
    // failure shapes: a reader draining at DAC pace empties the ring well
    // within it, and an absent or wedged reader exhausts it instead of hanging
    // the app.
    struct timespec nap = {.tv_sec = 0, .tv_nsec = (long)tick_ns_for(p->period_frames)};
    int max_ticks = (int)p->n_slots * 8; // ~2 ring-depths of real time
    for (int i = 0; i < max_ticks; i++) {
        if (jts_ring_writer_occupancy_slots(&p->writer) == 0) break;
        nanosleep(&nap, NULL);
    }
    return 0;
}

static int jts_ring_close(snd_pcm_ioplug_t *io) {
    jts_ring_pcm_t *p = io->private_data;
    if (p->opened) {
        if (io->stream == SND_PCM_STREAM_CAPTURE) {
            SNDERR("jts_ring: closing (capture) frames_read_slots=%llu "
                   "silence_periods=%llu empty_reads=%llu startup_empty_reads=%llu "
                   "reader_resyncs=%llu epoch_resets=%llu starved_naps=%llu",
                   (unsigned long long)p->reader.frames_read_slots,
                   (unsigned long long)p->silence_periods,
                   (unsigned long long)p->reader.empty_reads,
                   (unsigned long long)p->reader.startup_empty_reads,
                   (unsigned long long)p->reader.reader_resyncs,
                   (unsigned long long)p->reader.epoch_resets,
                   (unsigned long long)p->transfer_starved_naps);
            jts_ring_reader_close(&p->reader);
        } else {
            SNDERR("jts_ring: closing published_slots=%llu drop_no_reader=%llu full_waits=%llu",
                   (unsigned long long)p->writer.published_slots,
                   (unsigned long long)p->writer.drop_no_reader,
                   (unsigned long long)p->writer.full_waits);
            jts_ring_writer_close(&p->writer);
        }
        free(p->stage);
        p->stage = NULL;
        p->opened = 0;
    }
    if (p->timer_fd >= 0) close(p->timer_fd);
    free(p);
    return 0;
}

// CAPTURE direction callbacks (Ring A): the ioplug is the READER.

// Drain the timerfd and arm the writer-dead silence. It MUST run on every
// consumer wake, so both `pointer` and poll_revents call it (see CONSUMER
// REALITY above).
//
//   - DRAIN: the repeating timerfd is level-readable until read. Without the
//     drain every raw poll returns instantly, forever. With it the next poll
//     sleeps (<= one tick), which paces the loop and resets the kernel's
//     RLIMIT_RTTIME accounting (a voluntary sleep).
//   - ARM SILENCE, WALL-CLOCK PACED: one period at most, and only after one
//     period of REAL time since the last. Without that pacing an unpaced
//     consumer (arecord re-polls immediately) drains fabricated silence at
//     multiples of realtime, so a writer that returns mid-capture finds its
//     audio window already consumed as silence and no live reader.
//
// THE PACING ERROR IS IN THE SAFE (SLOW) DIRECTION. `now` is sampled only on a
// wake, and `last_silence_ns = now` re-anchors to that wake and not to the
// ideal period boundary, so silence runs slightly SLOW of realtime (measured
// ~14% at the period/4 cadence: 4 s of silence ~= 4.66 s wall). Slow silence
// never over-drains. Do NOT advance last_silence_ns past `now` to catch up: the
// fast direction consumes a returning writer's real audio as silence.
static void capture_service_tick(jts_ring_pcm_t *p) {
    if (p->timer_fd >= 0) {
        uint64_t expirations = 0;
        ssize_t r = read(p->timer_fd, &expirations, sizeof(expirations));
        (void)r; // TFD_NONBLOCK: EAGAIN when no expiration is pending
    }
    if (!p->opened) return;
    // SELF-HEAL an out-of-range occupancy here, not only in consume: at avail 0
    // alsa-lib never calls transfer, so consume's own resync never runs and a
    // reader that stalled past the 2 s liveness window stays silent for good
    // against a LIVE writer.
    jts_ring_reader_resync_if_overrun(&p->reader);
    int writer_live = jts_ring_reader_writer_is_live(&p->reader);
    // Bounded in case the resync above raced a further writer advance.
    uint64_t occ = jts_ring_capture_occupancy_bounded(
        jts_ring_reader_occupancy_slots(&p->reader), p->n_slots);
    int real_empty = (occ == 0) && (p->stage_frames == 0);
    if (!writer_live && real_empty &&
        p->pending_silence_frames < (uint64_t)p->period_frames) {
        uint64_t now = jts_ring_monotonic_ns();
        uint64_t period_ns = jts_ring_period_ns(p->period_frames, JTS_RING_RATE_HZ);
        // The first period after real data arms immediately so there is no
        // period of dead air.
        if (p->last_silence_ns == 0 || now - p->last_silence_ns >= period_ns) {
            p->pending_silence_frames = (uint64_t)p->period_frames;
            p->last_silence_ns = now;
        }
    }
}

static int jts_ring_capture_prepare(snd_pcm_ioplug_t *io) {
    jts_ring_pcm_t *p = io->private_data;
    if (!p->opened) {
        jts_ring_geometry_t g = pcm_geometry(p);
        int rc = jts_ring_reader_open(p->path, &g, &p->reader);
        if (rc != 0) {
            // -EBUSY: a live foreign reader owns the ring. Pass it on so a
            // stray second capture opener does not corrupt the incumbent's
            // read_seq.
            SNDERR("jts_ring: reader_open(%s) failed rc=%d%s", p->path, rc,
                   rc == -EBUSY ? " (ring already has a live reader — EBUSY)" : "");
            return rc < 0 ? rc : -EIO;
        }
        p->stage_capacity_frames = p->period_frames;
        p->stage = calloc(p->stage_capacity_frames, frame_bytes(p));
        if (!p->stage) {
            jts_ring_reader_close(&p->reader);
            return -ENOMEM;
        }
        p->opened = 1;
    }
    p->stage_frames = 0;
    p->appl_frames = 0;
    p->pending_silence_frames = 0;
    p->silence_periods = 0;
    p->transfer_starved_naps = 0;
    p->last_silence_ns = 0;
    jts_ring_pointer_state_reset(&p->ptr_state);
    return 0;
}

static snd_pcm_sframes_t jts_ring_capture_pointer(snd_pcm_ioplug_t *io) {
    jts_ring_pcm_t *p = io->private_data;
    // Service work FIRST, so a freshly-armed period is in this same report and
    // the consumer's next poll actually sleeps.
    capture_service_tick(p);
    uint64_t occupancy = p->opened ? jts_ring_reader_occupancy_slots(&p->reader) : 0;
    // Frames copied out of a slot but not yet returned to the app.
    uint64_t destage_remainder = (uint64_t)p->stage_frames;
    jts_ring_capture_pointer_inputs_t in = {
        .appl_frames = (uint64_t)p->appl_frames,
        .occupancy_slots = occupancy,
        .destage_frames = destage_remainder,
        .pending_silence_frames = p->pending_silence_frames,
        .period_frames = p->period_frames,
        .buffer_size = (uint64_t)io->buffer_size,
    };
    uint64_t reported = jts_ring_capture_pointer_report(&p->ptr_state, &in);
    return (snd_pcm_sframes_t)(reported % io->buffer_size);
}

// Refill the destage buffer with one slot when it is empty. Returns the
// readable frames in it, 0 if the caller must block (writer alive, ring empty,
// nothing armed).
//
// ARMED silence is served FIRST, then real ring data. `pointer` has already
// REPORTED an armed period to ALSA as readable and the reported position is
// forward-only, so it is a delivery COMMITMENT: discarding it when the writer's
// first slot races in leaves hw_ptr one period ahead of anything this function
// can serve. ALSA's rw loop only poll-waits at avail == 0, so that phantom
// avail turns every genuinely-empty moment into a hot 0-frame-transfer spin
// (the RLIMIT_RTTIME SIGKILL). Arming needs a dead writer AND an empty ring, so
// the extra 128-frame period (~2.7 ms) of zeros extends the gap that just
// ended, never steady-state music.
static size_t capture_refill_destage(jts_ring_pcm_t *p) {
    if (p->stage_frames > 0) return p->stage_frames;
    if (p->pending_silence_frames >= p->period_frames) {
        // Nothing else clears the destage, which still holds the previous
        // slot's audio.
        memset(p->stage, 0, p->stage_capacity_frames * frame_bytes(p));
        p->pending_silence_frames -= p->period_frames;
        p->stage_frames = p->stage_capacity_frames;
        p->silence_periods++;
        return p->stage_frames;
    }
    jts_ring_slot_read_t got = jts_ring_reader_consume(&p->reader, p->stage);
    if (got == JTS_RING_SLOT_FILLED) {
        p->stage_frames = p->stage_capacity_frames;
        // Real data flowed: let a later writer-death gap arm its FIRST silence
        // period immediately.
        p->last_silence_ns = 0;
        return p->stage_frames;
    }
    return 0;
}

static snd_pcm_sframes_t jts_ring_capture_transfer(snd_pcm_ioplug_t *io,
                                                   const snd_pcm_channel_area_t *areas,
                                                   snd_pcm_uframes_t offset,
                                                   snd_pcm_uframes_t size) {
    jts_ring_pcm_t *p = io->private_data;
    const size_t fb = frame_bytes(p);
    uint8_t *dst = (uint8_t *)areas[0].addr + (areas[0].first / 8) +
                   (size_t)offset * (areas[0].step / 8);

    snd_pcm_uframes_t delivered = 0;
    while (delivered < size) {
        size_t avail = capture_refill_destage(p);
        if (avail == 0) {
            // Writer alive + ring empty: a short read. ALSA re-polls; it treats
            // 0 as "try again".
            break;
        }
        size_t origin = p->stage_capacity_frames - p->stage_frames; // frames already read
        size_t take = (size - delivered) < p->stage_frames ? (size - delivered) : p->stage_frames;
        memcpy(dst + delivered * fb, p->stage + origin * fb, take * fb);
        p->stage_frames -= take;
        delivered += take;
    }
    // alsa-lib retries a 0-frame transfer without polling when avail > 0. Sleep
    // here so that divergence resets RTTIME instead of spinning.
    if (delivered == 0 && size > 0) {
        p->transfer_starved_naps++;
        if (p->transfer_starved_naps == 1) {
            SNDERR("jts_ring: capture transfer starved with avail granted "
                   "(avail/deliverable divergence) — pacing with bounded naps");
        }
        struct timespec nap = {.tv_sec = 0,
                               .tv_nsec = (long)tick_ns_for(p->period_frames)};
        nanosleep(&nap, NULL);
    }
    p->appl_frames += delivered;
    return (snd_pcm_sframes_t)delivered;
}

static int jts_ring_capture_delay(snd_pcm_ioplug_t *io, snd_pcm_sframes_t *delayp) {
    jts_ring_pcm_t *p = io->private_data;
    // Frames available but not yet read by the app. Bounded so an out-of-range
    // occupancy reports 0 (the resync outcome), not a huge delay to camilla's
    // rate controller.
    uint64_t slots = p->opened
                         ? jts_ring_capture_occupancy_bounded(
                               jts_ring_reader_occupancy_slots(&p->reader), p->n_slots)
                         : 0;
    snd_pcm_sframes_t delay =
        (snd_pcm_sframes_t)(slots * p->period_frames + p->stage_frames);
    if (delayp) *delayp = delay;
    return 0;
}

static int jts_ring_capture_poll_revents(snd_pcm_ioplug_t *io, struct pollfd *pfd,
                                         unsigned int nfds, unsigned short *revents) {
    jts_ring_pcm_t *p = io->private_data;
    (void)pfd;
    (void)nfds;
    *revents = 0;
    // Do not key the drain on pfd[0].revents: an interleaved pointer call may
    // already have consumed the tick, and a spare nonblocking read is free.
    capture_service_tick(p);
    // POLLIN iff the app can consume a frame right now. Empty ring WITH a live
    // writer and no armed silence -> withhold it: camilla blocks in poll, and
    // that block IS the pacing. Before attach (prepare not yet run) report
    // readable so the open handshake is not stalled.
    int readable;
    if (!p->opened) {
        readable = 1;
    } else {
        uint64_t occ = jts_ring_capture_occupancy_bounded(
            jts_ring_reader_occupancy_slots(&p->reader), p->n_slots);
        readable = (occ > 0) || (p->stage_frames > 0) || (p->pending_silence_frames > 0);
    }
    if (readable) *revents |= POLLIN;
    return 0;
}

static int jts_ring_poll_descriptors_count(snd_pcm_ioplug_t *io) {
    (void)io;
    return 1;
}

static int jts_ring_poll_descriptors(snd_pcm_ioplug_t *io, struct pollfd *pfd,
                                     unsigned int space) {
    jts_ring_pcm_t *p = io->private_data;
    if (space < 1 || p->timer_fd < 0) return 0;
    pfd[0].fd = p->timer_fd;
    pfd[0].events = POLLIN;
    pfd[0].revents = 0;
    return 1;
}

static int jts_ring_poll_revents(snd_pcm_ioplug_t *io, struct pollfd *pfd,
                                 unsigned int nfds, unsigned short *revents) {
    jts_ring_pcm_t *p = io->private_data;
    *revents = 0;
    if (nfds >= 1 && (pfd[0].revents & POLLIN)) {
        uint64_t expirations = 0;
        ssize_t r = read(p->timer_fd, &expirations, sizeof(expirations));
        (void)r;
    }
    // POLLOUT iff a publish would proceed without blocking. A FULL ring WITH a
    // live reader withholds it and lets the timerfd re-poll, rather than
    // busy-spinning the app on a slot it cannot take. Before the writer is
    // attached (prepare not yet run) report writable so the open/prepare
    // handshake is not stalled.
    int writable = p->opened ? jts_ring_writer_can_accept(&p->writer) : 1;
    if (writable) *revents |= POLLOUT;
    return 0;
}

static const snd_pcm_ioplug_callback_t jts_ring_callback = {
    .start = jts_ring_start,
    .stop = jts_ring_stop,
    .pointer = jts_ring_pointer,
    .transfer = jts_ring_transfer,
    .delay = jts_ring_delay,
    .drain = jts_ring_drain,
    .prepare = jts_ring_prepare,
    .close = jts_ring_close,
    .poll_descriptors_count = jts_ring_poll_descriptors_count,
    .poll_descriptors = jts_ring_poll_descriptors,
    .poll_revents = jts_ring_poll_revents,
};

// No `.drain`: a capture stream has nothing to flush outward, and a custom
// drain could block on a live-but-empty ring.
static const snd_pcm_ioplug_callback_t jts_ring_capture_callback = {
    .start = jts_ring_start,
    .stop = jts_ring_stop,
    .pointer = jts_ring_capture_pointer,
    .transfer = jts_ring_capture_transfer,
    .delay = jts_ring_capture_delay,
    .prepare = jts_ring_capture_prepare,
    .close = jts_ring_close,
    .poll_descriptors_count = jts_ring_poll_descriptors_count,
    .poll_descriptors = jts_ring_poll_descriptors,
    .poll_revents = jts_ring_capture_poll_revents,
};

static int jts_ring_set_hw_constraints(jts_ring_pcm_t *p) {
    snd_pcm_ioplug_t *io = &p->io;
    int rc;

    // PLAYBACK advertises RW + MMAP, and MMAP must stay: a rate converter
    // demands an mmap-capable slave (pcm_rate.c forces SND_PCM_ACCBIT_MMAP), so
    // withdrawing it either fails hw_params (a client that pins RW and
    // converts) or makes `plug` insert mmap_emul, whose own unzeroed buffer
    // reaches the ring over writei where jts_ring_scrub_mmap_area cannot see it
    // (#3443). CAPTURE advertises RW ONLY. With mmap_rw=0 the capture mmap area
    // is filled by OUR `transfer`, which legitimately returns SHORT on the
    // writer-alive-empty pacing block. alsa-lib's mmap-capture accounting can
    // expose the region beyond `delivered` — stale bytes camilla would read as
    // audio — whereas the RW path's return value bounds what the app sees.
    static const unsigned int accesses_rw_only[] = {SND_PCM_ACCESS_RW_INTERLEAVED};
    static const unsigned int accesses_rw_mmap[] = {SND_PCM_ACCESS_RW_INTERLEAVED,
                                                    SND_PCM_ACCESS_MMAP_INTERLEAVED};
    const unsigned int *accesses;
    unsigned int n_accesses;
    if (io->stream == SND_PCM_STREAM_CAPTURE) {
        accesses = accesses_rw_only;
        n_accesses = sizeof(accesses_rw_only) / sizeof(accesses_rw_only[0]);
    } else {
        accesses = accesses_rw_mmap;
        n_accesses = sizeof(accesses_rw_mmap) / sizeof(accesses_rw_mmap[0]);
    }
    rc = snd_pcm_ioplug_set_param_list(io, SND_PCM_IOPLUG_HW_ACCESS, n_accesses, accesses);
    if (rc < 0) return rc;

    // Exactly ONE format and ONE channel count, so the app's negotiated
    // hw_params cannot disagree with the ring's geometry. Static arrays: the
    // list outlives this call whether or not alsa-lib copies it.
    static const unsigned int formats_s16[] = {SND_PCM_FORMAT_S16_LE};
    static const unsigned int formats_s32[] = {SND_PCM_FORMAT_S32_LE};
    const unsigned int *formats = (p->sample_format == JTS_RING_SAMPLE_FORMAT_S32LE)
                                      ? formats_s32
                                      : formats_s16;
    rc = snd_pcm_ioplug_set_param_list(io, SND_PCM_IOPLUG_HW_FORMAT, 1, formats);
    if (rc < 0) return rc;

    rc = snd_pcm_ioplug_set_param_minmax(io, SND_PCM_IOPLUG_HW_CHANNELS, p->channels,
                                         p->channels);
    if (rc < 0) return rc;

    rc = snd_pcm_ioplug_set_param_minmax(io, SND_PCM_IOPLUG_HW_RATE, JTS_RING_RATE_HZ,
                                         JTS_RING_RATE_HZ);
    if (rc < 0) return rc;

    unsigned int period_bytes = p->period_frames * (unsigned int)frame_bytes(p);
    rc = snd_pcm_ioplug_set_param_minmax(io, SND_PCM_IOPLUG_HW_PERIOD_BYTES, period_bytes,
                                         period_bytes);
    if (rc < 0) return rc;

    rc = snd_pcm_ioplug_set_param_minmax(io, SND_PCM_IOPLUG_HW_PERIODS, p->n_slots,
                                         p->n_slots);
    if (rc < 0) return rc;

    return 0;
}

SND_PCM_PLUGIN_DEFINE_FUNC(jts_ring) {
    snd_config_iterator_t i, next;
    const char *path = JTS_RING_DEFAULT_PATH;
    long period_frames = JTS_RING_DEFAULT_PERIOD;
    long n_slots = JTS_RING_DEFAULT_SLOTS;
    long channels = JTS_RING_DEFAULT_CHANNELS;
    long pace_nominal = 0;
    uint32_t sample_format = JTS_RING_DEFAULT_FORMAT;
    int rc;

    // `root` is part of the plugin-open signature; this plugin reads only its
    // own `conf` node.
    (void)root;

    if (stream != SND_PCM_STREAM_PLAYBACK && stream != SND_PCM_STREAM_CAPTURE) {
        SNDERR("jts_ring: unsupported stream direction");
        return -EINVAL;
    }

    snd_config_for_each(i, next, conf) {
        snd_config_t *n = snd_config_iterator_entry(i);
        const char *id;
        if (snd_config_get_id(n, &id) < 0) continue;
        if (!strcmp(id, "comment") || !strcmp(id, "type") || !strcmp(id, "hint"))
            continue;
        if (!strcmp(id, "path")) {
            if (snd_config_get_string(n, &path) < 0) {
                SNDERR("jts_ring: path must be a string");
                return -EINVAL;
            }
            continue;
        }
        if (!strcmp(id, "period_frames")) {
            if (snd_config_get_integer(n, &period_frames) < 0) {
                SNDERR("jts_ring: period_frames must be an integer");
                return -EINVAL;
            }
            continue;
        }
        if (!strcmp(id, "n_slots")) {
            if (snd_config_get_integer(n, &n_slots) < 0) {
                SNDERR("jts_ring: n_slots must be an integer");
                return -EINVAL;
            }
            continue;
        }
        if (!strcmp(id, "format")) {
            const char *format_name = NULL;
            if (snd_config_get_string(n, &format_name) < 0) {
                SNDERR("jts_ring: format must be a string");
                return -EINVAL;
            }
            if (!strcmp(format_name, "S16_LE")) {
                sample_format = JTS_RING_SAMPLE_FORMAT_S16LE;
            } else if (!strcmp(format_name, "S32_LE")) {
                sample_format = JTS_RING_SAMPLE_FORMAT_S32LE;
            } else {
                SNDERR("jts_ring: format %s unsupported (S16_LE|S32_LE)", format_name);
                return -EINVAL;
            }
            continue;
        }
        if (!strcmp(id, "channels")) {
            if (snd_config_get_integer(n, &channels) < 0) {
                SNDERR("jts_ring: channels must be an integer");
                return -EINVAL;
            }
            continue;
        }
        if (!strcmp(id, "pace_nominal")) {
            if (snd_config_get_integer(n, &pace_nominal) < 0) {
                SNDERR("jts_ring: pace_nominal must be an integer");
                return -EINVAL;
            }
            continue;
        }
        // An unknown field is REFUSED. The ioplug build degrades to a warning
        // and leaves the previous .so installed, so an unknown field means the
        // daemons are ahead of the plugin: camilla must fail to start rather
        // than have a stale plugin open a geometry it would misread. Keep new
        // fields OPTIONAL with defaults that reproduce the prior wire.
        SNDERR("jts_ring: unknown field %s", id);
        return -EINVAL;
    }

    if (period_frames <= 0 || period_frames > 65536) {
        SNDERR("jts_ring: period_frames out of range");
        return -EINVAL;
    }
    if (n_slots < (long)JTS_RING_MIN_SLOTS || n_slots > (long)JTS_RING_MAX_SLOTS) {
        SNDERR("jts_ring: n_slots out of range 2..=16");
        return -EINVAL;
    }
    if (channels < (long)JTS_RING_MIN_CHANNELS || channels > (long)JTS_RING_MAX_CHANNELS) {
        SNDERR("jts_ring: channels out of range 2..=8");
        return -EINVAL;
    }
    if (pace_nominal != 0 && pace_nominal != 1) {
        SNDERR("jts_ring: pace_nominal must be 0 or 1");
        return -EINVAL;
    }
    if (strlen(path) >= JTS_RING_PATH_BYTES) {
        SNDERR("jts_ring: path longer than %d bytes", JTS_RING_PATH_BYTES - 1);
        return -ENAMETOOLONG;
    }

    jts_ring_pcm_t *p = calloc(1, sizeof(*p));
    if (!p) return -ENOMEM;
    p->timer_fd = timerfd_create(CLOCK_MONOTONIC, TFD_NONBLOCK | TFD_CLOEXEC);
    if (p->timer_fd < 0) {
        // Ungoverned: not fatal; what alsa-lib does with zero poll descriptors
        // is not tested here. Governed playback: fatal. The bucket closes
        // `avail` so the app must WAIT, and with no fd to wait on that is a
        // spin that pins a core.
        if (pace_nominal && stream == SND_PCM_STREAM_PLAYBACK) {
            int timer_errno = errno; // free() may clobber errno
            SNDERR("jts_ring: timerfd_create failed and pace_nominal needs it: %s",
                   strerror(timer_errno));
            free(p);
            return timer_errno > 0 ? -timer_errno : -EIO;
        }
        SNDERR("jts_ring: timerfd_create failed (poll will fall back): %s",
               strerror(errno));
    }
    snprintf(p->path, sizeof(p->path), "%s", path);
    p->period_frames = (uint32_t)period_frames;
    p->n_slots = (uint32_t)n_slots;
    p->channels = (uint32_t)channels;
    p->sample_format = sample_format;
    p->pace_nominal = (int)pace_nominal;

    p->io.version = SND_PCM_IOPLUG_VERSION;
    if (stream == SND_PCM_STREAM_CAPTURE) {
        p->io.name = "JTS Ring A capture (SHM ping-pong)";
        p->io.callback = &jts_ring_capture_callback;
    } else {
        p->io.name = "JTS Ring B playback (SHM ping-pong)";
        p->io.callback = &jts_ring_callback;
    }
    p->io.mmap_rw = 0;
    p->io.private_data = p;

    rc = snd_pcm_ioplug_create(&p->io, name, stream, mode);
    if (rc < 0) {
        if (p->timer_fd >= 0) close(p->timer_fd);
        free(p);
        return rc;
    }

    rc = jts_ring_set_hw_constraints(p);
    if (rc < 0) {
        snd_pcm_ioplug_delete(&p->io);
        return rc;
    }

    *pcmp = p->io.pcm;
    return 0;
}

SND_PCM_PLUGIN_SYMBOL(jts_ring);
