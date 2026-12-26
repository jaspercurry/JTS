// SPDX-FileCopyrightText: 2026 Jasper Curry
//
// SPDX-License-Identifier: Apache-2.0
//
// Host unit test for the JTS ring core (jts_ring_shm.c). Links neither ALSA nor
// Rust, so it runs on any host (macOS/Linux) through the Makefile `test`
// target.

#include "jts_ring_shm.h"

#include <assert.h>
#include <dirent.h>
#include <errno.h>
#include <fcntl.h>
#include <poll.h>
#include <stdatomic.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>
#include <sys/wait.h>
#include <time.h>
#include <unistd.h>

static int g_failures = 0;
static char g_owned_dir[256];
static char g_test_paths[128][512];
static size_t g_test_path_count = 0;

typedef struct {
    uint64_t dev;
    uint64_t ino;
    int64_t size;
} test_inode_observation_t;

#define CHECK(cond, msg)                                                        \
    do {                                                                        \
        if (!(cond)) {                                                          \
            fprintf(stderr, "FAIL: %s (%s:%d)\n", msg, __FILE__, __LINE__);     \
            g_failures++;                                                       \
        }                                                                       \
    } while (0)

// --- the generated ring ABI ---
//
// rust/jasper-ring/layout.json is rendered from jasper_ring::layout by its
// `layout_dump` example and is the ONE owner of the header's numbers. The path
// is relative to this directory, where `make test` runs the binary.
//
// It is a flat object of integers and short strings, so `"key":` plus strtoull
// (or one quoted span) is the whole parser; no JSON library.
#define LAYOUT_JSON_PATH "../../rust/jasper-ring/layout.json"

static char g_layout_json[8192];

static const char *layout_value(const char *key) {
    char needle[128];
    snprintf(needle, sizeof(needle), "\"%s\":", key);
    const char *at = strstr(g_layout_json, needle);
    if (!at) {
        fprintf(stderr, "FAIL: %s declares no \"%s\"\n", LAYOUT_JSON_PATH, key);
        g_failures++;
        return NULL;
    }
    at += strlen(needle);
    while (*at == ' ') at++;
    return at;
}

static void check_layout_uint(const char *key, unsigned long long declared) {
    const char *at = layout_value(key);
    if (!at) return;
    char *end = NULL;
    unsigned long long owned = strtoull(at, &end, 10);
    if (end == at) {
        fprintf(stderr, "FAIL: \"%s\" in %s is not an integer\n", key, LAYOUT_JSON_PATH);
        g_failures++;
        return;
    }
    if (owned != declared) {
        fprintf(stderr,
                "FAIL: ring ABI drift on %s: %s owns %llu, this header declares %llu\n",
                key, LAYOUT_JSON_PATH, owned, declared);
        g_failures++;
    }
}

static void check_layout_str(const char *key, const char *declared) {
    const char *at = layout_value(key);
    if (!at) return;
    if (*at != '"') {
        fprintf(stderr, "FAIL: \"%s\" in %s is not a string\n", key, LAYOUT_JSON_PATH);
        g_failures++;
        return;
    }
    at++;
    const char *end = strchr(at, '"');
    size_t len = declared ? strlen(declared) : 0;
    if (!end || (size_t)(end - at) != len || memcmp(at, declared, len) != 0) {
        fprintf(stderr, "FAIL: ring ABI drift on %s: %s owns %.*s, this header declares %s\n",
                key, LAYOUT_JSON_PATH, end ? (int)(end - at) : 0, at, declared);
        g_failures++;
    }
}

// The offsets go through `offsetof` rather than the literals in the header's
// `_Static_assert` block, so this checks the STRUCT the writer lays out.
static void test_header_matches_the_generated_ring_abi(void) {
    FILE *fh = fopen(LAYOUT_JSON_PATH, "r");
    if (!fh) {
        fprintf(stderr, "FAIL: cannot open %s (run `make test` from this directory)\n",
                LAYOUT_JSON_PATH);
        g_failures++;
        return;
    }
    size_t n = fread(g_layout_json, 1, sizeof(g_layout_json) - 1, fh);
    int truncated = !feof(fh);
    fclose(fh);
    g_layout_json[n] = '\0';
    CHECK(!truncated, "layout.json outgrew g_layout_json");
    if (truncated) return;

    check_layout_uint("magic", JTS_RING_MAGIC);
    check_layout_uint("version", JTS_RING_VERSION);
    check_layout_uint("header_bytes", sizeof(jts_ring_header_t));
    check_layout_uint("header_bytes", JTS_RING_HEADER_BYTES);

    check_layout_uint("off_magic", offsetof(jts_ring_header_t, magic));
    check_layout_uint("off_magic_qword", offsetof(jts_ring_header_t, magic));
    check_layout_uint("off_version", offsetof(jts_ring_header_t, version));
    check_layout_uint("off_rate", offsetof(jts_ring_header_t, rate));
    check_layout_uint("off_channels", offsetof(jts_ring_header_t, channels));
    check_layout_uint("off_sample_format", offsetof(jts_ring_header_t, sample_format));
    check_layout_uint("off_period_frames", offsetof(jts_ring_header_t, period_frames));
    check_layout_uint("off_n_slots", offsetof(jts_ring_header_t, n_slots));
    check_layout_uint("off_pad", offsetof(jts_ring_header_t, _pad));
    check_layout_uint("off_writer_epoch", offsetof(jts_ring_header_t, writer_epoch));
    check_layout_uint("off_write_seq", offsetof(jts_ring_header_t, write_seq));
    check_layout_uint("off_read_seq", offsetof(jts_ring_header_t, read_seq));
    check_layout_uint("off_writer_pid", offsetof(jts_ring_header_t, writer_pid));
    check_layout_uint("off_writer_heartbeat_ns",
                      offsetof(jts_ring_header_t, writer_heartbeat_ns));
    check_layout_uint("off_reader_pid", offsetof(jts_ring_header_t, reader_pid));
    check_layout_uint("off_reader_heartbeat_ns",
                      offsetof(jts_ring_header_t, reader_heartbeat_ns));
    check_layout_uint("off_futex_word", offsetof(jts_ring_header_t, futex_word));
    check_layout_uint("off_reserved", offsetof(jts_ring_header_t, reserved));

    // Header FIELD VALUES compared one by one at attach: a drift here is a ring
    // one side can create and the other must refuse.
    check_layout_uint("sample_format_s16le", JTS_RING_SAMPLE_FORMAT_S16LE);
    check_layout_uint("sample_format_s32le", JTS_RING_SAMPLE_FORMAT_S32LE);
    check_layout_uint("min_n_slots", JTS_RING_MIN_SLOTS);
    check_layout_uint("max_n_slots", JTS_RING_MAX_SLOTS);
    check_layout_uint("min_ring_channels", JTS_RING_MIN_CHANNELS);
    check_layout_uint("max_ring_channels", JTS_RING_MAX_CHANNELS);
    check_layout_uint("max_slot_bytes", JTS_RING_MAX_SLOT_BYTES);
    check_layout_uint("rate_hz", JTS_RING_RATE_HZ);

    check_layout_uint("writer_liveness_timeout_ns", JTS_RING_WRITER_LIVENESS_TIMEOUT_NS);
    check_layout_uint("magic_wait_timeout_ms", JTS_RING_MAGIC_WAIT_TIMEOUT_MS);
    check_layout_uint("magic_wait_step_us", JTS_RING_MAGIC_WAIT_STEP_US);
    check_layout_uint("open_lock_mode", JTS_RING_OPEN_LOCK_MODE);
    check_layout_uint("open_lock_wait_timeout_ms", JTS_RING_OPEN_LOCK_WAIT_TIMEOUT_MS);
    check_layout_uint("open_lock_wait_step_us", JTS_RING_OPEN_LOCK_WAIT_STEP_US);
    check_layout_uint("open_max_attempts", JTS_RING_OPEN_MAX_ATTEMPTS);
    check_layout_str("open_lock_suffix", JTS_RING_OPEN_LOCK_SUFFIX);
    check_layout_str("writer_lock_suffix", JTS_RING_WRITER_LOCK_SUFFIX);
}

static int read_observation(int fd, test_inode_observation_t *observation) {
    // The timeout is only a deadlock guard: ordering comes from the production
    // hook writing after fstat observes the zero-size fd.
    struct pollfd pfd = {.fd = fd, .events = POLLIN};
    int poll_rc;
    do {
        poll_rc = poll(&pfd, 1, 2000);
    } while (poll_rc < 0 && errno == EINTR);
    if (poll_rc <= 0 || !(pfd.revents & POLLIN)) return -1;

    uint8_t *cursor = (uint8_t *)observation;
    size_t remaining = sizeof(*observation);
    while (remaining > 0) {
        ssize_t n = read(fd, cursor, remaining);
        if (n > 0) {
            cursor += (size_t)n;
            remaining -= (size_t)n;
        } else if (n < 0 && errno == EINTR) {
            continue;
        } else {
            return -1;
        }
    }
    return 0;
}

static int read_bytes_bounded(int fd, void *out, size_t len) {
    uint8_t *cursor = (uint8_t *)out;
    size_t remaining = len;
    while (remaining > 0) {
        struct pollfd pfd = {.fd = fd, .events = POLLIN};
        int poll_rc;
        do {
            poll_rc = poll(&pfd, 1, 2000);
        } while (poll_rc < 0 && errno == EINTR);
        if (poll_rc <= 0 || !(pfd.revents & POLLIN)) return -1;
        ssize_t n = read(fd, cursor, remaining);
        if (n > 0) {
            cursor += (size_t)n;
            remaining -= (size_t)n;
        } else if (n < 0 && errno == EINTR) {
            continue;
        } else {
            return -1;
        }
    }
    return 0;
}

static int write_bytes(int fd, const void *data, size_t len) {
    const uint8_t *cursor = (const uint8_t *)data;
    size_t remaining = len;
    while (remaining > 0) {
        ssize_t n = write(fd, cursor, remaining);
        if (n > 0) {
            cursor += (size_t)n;
            remaining -= (size_t)n;
        } else if (n < 0 && errno == EINTR) {
            continue;
        } else {
            return -1;
        }
    }
    return 0;
}

static int report_fd_identity(int report_fd, int ring_fd) {
    struct stat st;
    if (fstat(ring_fd, &st) < 0) return -1;
    test_inode_observation_t observed = {
        .dev = (uint64_t)st.st_dev,
        .ino = (uint64_t)st.st_ino,
        .size = (int64_t)st.st_size,
    };
    return write_bytes(report_fd, &observed, sizeof(observed));
}

// Every adjacent lock file a ring can accumulate. BOTH must be listed here and
// in cleanup_all_test_paths: a suffix this array does not know leaks in /tmp on
// every run.
static const char *const k_ring_lock_suffixes[] = {
    JTS_RING_OPEN_LOCK_SUFFIX,
    JTS_RING_WRITER_LOCK_SUFFIX,
};
#define K_RING_LOCK_SUFFIX_COUNT \
    (sizeof(k_ring_lock_suffixes) / sizeof(k_ring_lock_suffixes[0]))

static void cleanup_owned_test_locks(void) {
    DIR *dir = opendir(g_owned_dir);
    if (dir == NULL) return;
    struct dirent *entry;
    while ((entry = readdir(dir)) != NULL) {
        int is_lock = 0;
        for (size_t i = 0; i < K_RING_LOCK_SUFFIX_COUNT; i++) {
            if (strstr(entry->d_name, k_ring_lock_suffixes[i]) != NULL) {
                is_lock = 1;
                break;
            }
        }
        if (!is_lock) continue;
        // `d_name` is unbounded from the compiler's view (up to NAME_MAX), so
        // gcc flags the composition. A truncated path must not be unlinked; see
        // compose_path.
        char path[512];
        int n = snprintf(path, sizeof(path), "%s/%s", g_owned_dir,
                         entry->d_name);
        if (n < 0 || (size_t)n >= sizeof(path)) continue;
        (void)unlink(path);
    }
    closedir(dir);
}

static void remember_test_path(const char *path) {
    if (g_test_path_count >= sizeof(g_test_paths) / sizeof(g_test_paths[0])) return;
    snprintf(g_test_paths[g_test_path_count], sizeof(g_test_paths[0]), "%s", path);
    g_test_path_count++;
}

// TRUNCATION MUST NOT UNLINK: a truncated path is a DIFFERENT path, and these
// strings go straight to unlink(2). Refusing leaks one lock file in a case the
// fixed-size test paths cannot reach.
//
// Also silences gcc's -Wformat-truncation (clang does not raise it): the suffix
// is a `const char *` the compiler cannot bound.
static int compose_path(char *out, size_t out_size, const char *base,
                        const char *suffix) {
    int n = snprintf(out, out_size, "%s%s", base, suffix);
    return n >= 0 && (size_t)n < out_size;
}

static void cleanup_all_test_paths(void) {
    for (size_t i = 0; i < g_test_path_count; i++) {
        (void)unlink(g_test_paths[i]);
        for (size_t j = 0; j < K_RING_LOCK_SUFFIX_COUNT; j++) {
            char lock_path[600];
            if (!compose_path(lock_path, sizeof(lock_path), g_test_paths[i],
                              k_ring_lock_suffixes[j])) {
                continue;
            }
            (void)unlink(lock_path);
        }
    }
}

// A minimal in-process reader: rust/jasper-ring's try_consume_slot order.
typedef struct {
    void *base;
    jts_ring_geometry_t geometry;
    uint64_t read_seq;
    size_t slot_bytes;
} test_reader_t;

static void reader_attach(test_reader_t *r, const jts_ring_writer_t *w) {
    r->base = w->base;
    r->geometry = w->geometry;
    r->slot_bytes = w->slot_bytes;
    jts_ring_header_t *h = (jts_ring_header_t *)r->base;
    // Resync to the writer tip, as the Rust reader's attach does.
    uint64_t wseq = atomic_load_explicit(&h->write_seq, memory_order_acquire);
    r->read_seq = wseq;
    atomic_store_explicit(&h->read_seq, wseq, memory_order_release);
    atomic_store_explicit(&h->reader_pid, (uint64_t)getpid(), memory_order_relaxed);
    atomic_store_explicit(&h->reader_heartbeat_ns, jts_ring_monotonic_ns(),
                          memory_order_relaxed);
}

static int reader_consume(test_reader_t *r, int16_t *out) {
    jts_ring_header_t *h = (jts_ring_header_t *)r->base;
    atomic_store_explicit(&h->reader_heartbeat_ns, jts_ring_monotonic_ns(),
                          memory_order_relaxed);
    uint64_t wseq = atomic_load_explicit(&h->write_seq, memory_order_acquire);
    uint64_t rr = r->read_seq;
    if (wseq == rr) {
        memset(out, 0, r->slot_bytes);
        return 0;
    }
    uint32_t slot_index = (uint32_t)(rr % (uint64_t)r->geometry.n_slots);
    const uint8_t *base = (const uint8_t *)r->base;
    const int16_t *slot =
        (const int16_t *)(base + JTS_RING_HEADER_BYTES + (size_t)slot_index * r->slot_bytes);
    memcpy(out, slot, r->slot_bytes);
    uint64_t next = rr + 1;
    r->read_seq = next;
    atomic_store_explicit(&h->read_seq, next, memory_order_release);
    return 1;
}

static jts_ring_geometry_t proto_geometry(void) {
    jts_ring_geometry_t g = {
        .rate = 48000,
        .channels = 2,
        .sample_format = JTS_RING_SAMPLE_FORMAT_S16LE,
        .period_frames = 128,
        .n_slots = 2,
    };
    return g;
}

static void tmp_path(char *buf, size_t buflen, const char *tag) {
    snprintf(buf, buflen, "/tmp/jts-ring-ctest-%d-%s.ring", (int)getpid(), tag);
    unlink(buf);
    remember_test_path(buf);
}

static void owned_tmp_path(char *buf, size_t buflen, const char *tag) {
    CHECK(mkdir(g_owned_dir, 0770) == 0 || errno == EEXIST,
          "create portable test-owned ring directory");
    snprintf(buf, buflen, "%s/%s.ring", g_owned_dir, tag);
    unlink(buf);
    remember_test_path(buf);
}

static void test_geometry_math_and_validation(void) {
    jts_ring_geometry_t g = proto_geometry();
    CHECK(jts_ring_samples_per_slot(&g) == 256, "samples_per_slot");
    CHECK(jts_ring_slot_bytes(&g) == 512, "slot_bytes");
    CHECK(jts_ring_file_size(&g) == 128 + 2 * 512, "file_size");

    const char *reason = NULL;
    CHECK(jts_ring_geometry_validate(&g, &reason) == 0, "valid geometry");

    jts_ring_geometry_t bad = g;
    bad.channels = 1; // representable in the layout, refused by policy
    CHECK(jts_ring_geometry_validate(&bad, &reason) != 0, "reject 1ch (below the 2 floor)");
    bad = g;
    bad.channels = JTS_RING_MAX_CHANNELS + 1;
    CHECK(jts_ring_geometry_validate(&bad, &reason) != 0, "reject 9ch (> ceiling 8)");
    bad = g;
    bad.channels = 0;
    CHECK(jts_ring_geometry_validate(&bad, &reason) != 0, "reject 0 channels");
    bad = g;
    bad.n_slots = 1;
    CHECK(jts_ring_geometry_validate(&bad, &reason) != 0, "reject 1 slot");
    bad = g;
    bad.n_slots = 17;
    CHECK(jts_ring_geometry_validate(&bad, &reason) != 0, "reject 17 slots (> ceiling 16)");
    bad = g;
    bad.sample_format = 3;
    CHECK(jts_ring_geometry_validate(&bad, &reason) != 0, "reject unknown format id 3");
    bad = g;
    bad.sample_format = 0;
    CHECK(jts_ring_geometry_validate(&bad, &reason) != 0, "reject format id 0");
    bad = g;
    bad.rate = 44100;
    CHECK(jts_ring_geometry_validate(&bad, &reason) != 0, "reject 44100 Hz");
    bad = g;
    bad.period_frames = 0;
    CHECK(jts_ring_geometry_validate(&bad, &reason) != 0, "reject 0 period_frames");

    jts_ring_geometry_t wide = g;
    wide.sample_format = JTS_RING_SAMPLE_FORMAT_S32LE;
    CHECK(jts_ring_geometry_validate(&wide, &reason) == 0, "accept S32LE");
    wide = g;
    wide.channels = 6;
    CHECK(jts_ring_geometry_validate(&wide, &reason) == 0, "accept 6ch");
    wide.sample_format = JTS_RING_SAMPLE_FORMAT_S32LE;
    CHECK(jts_ring_geometry_validate(&wide, &reason) == 0, "accept S32LE x 6ch");
    wide.channels = JTS_RING_MAX_CHANNELS;
    CHECK(jts_ring_geometry_validate(&wide, &reason) == 0, "accept S32LE x 8ch (the ceiling)");
}

// Each expectation is computed by hand rather than from the code's formula, so
// a wrong stride cannot agree with a wrong expectation.
//
// S16/6ch is the row that catches a hardcoded `* 2` channel stride: with 2
// channels an "S16" and a "2-channel" stride bug both give 4 bytes/frame.
//
// The jasper-ring crate carries the matching table; keep the two row sets in
// step.
static void test_golden_byte_math_table(void) {
    struct {
        uint32_t sample_format;
        uint32_t channels;
        size_t bytes_per_sample;
        size_t samples_per_slot;  // period_frames * channels
        size_t slot_bytes;        // samples_per_slot * bytes_per_sample
        size_t file_size;         // 128 + n_slots * slot_bytes
        const char *label;
    } rows[] = {
        // period_frames = 128, n_slots = 2 for every row.
        {JTS_RING_SAMPLE_FORMAT_S16LE, 2, 2, 256, 512, 128 + 2 * 512, "S16/2ch"},
        {JTS_RING_SAMPLE_FORMAT_S16LE, 6, 2, 768, 1536, 128 + 2 * 1536, "S16/6ch"},
        {JTS_RING_SAMPLE_FORMAT_S32LE, 2, 4, 256, 1024, 128 + 2 * 1024, "S32/2ch"},
        {JTS_RING_SAMPLE_FORMAT_S32LE, 4, 4, 512, 2048, 128 + 2 * 2048, "S32/4ch"},
        {JTS_RING_SAMPLE_FORMAT_S32LE, 6, 4, 768, 3072, 128 + 2 * 3072, "S32/6ch"},
        {JTS_RING_SAMPLE_FORMAT_S32LE, 8, 4, 1024, 4096, 128 + 2 * 4096, "S32/8ch"},
    };
    for (size_t i = 0; i < sizeof(rows) / sizeof(rows[0]); i++) {
        jts_ring_geometry_t g = {
            .rate = 48000,
            .channels = rows[i].channels,
            .sample_format = rows[i].sample_format,
            .period_frames = 128,
            .n_slots = 2,
        };
        char msg[128];
        const char *reason = NULL;
        snprintf(msg, sizeof(msg), "%s: inside the accept-set", rows[i].label);
        CHECK(jts_ring_geometry_validate(&g, &reason) == 0, msg);
        snprintf(msg, sizeof(msg), "%s: bytes_per_sample", rows[i].label);
        CHECK(jts_ring_bytes_per_sample(g.sample_format) == rows[i].bytes_per_sample, msg);
        snprintf(msg, sizeof(msg), "%s: samples_per_slot", rows[i].label);
        CHECK(jts_ring_samples_per_slot(&g) == rows[i].samples_per_slot, msg);
        snprintf(msg, sizeof(msg), "%s: slot_bytes", rows[i].label);
        CHECK(jts_ring_slot_bytes(&g) == rows[i].slot_bytes, msg);
        snprintf(msg, sizeof(msg), "%s: file_size", rows[i].label);
        CHECK(jts_ring_file_size(&g) == rows[i].file_size, msg);
    }

    // Both sides of JTS_RING_MAX_SLOT_BYTES: 8ch S32 is 32 bytes/frame, so
    // exactly 2048 frames is at the cap.
    jts_ring_geometry_t at_cap = {
        .rate = 48000,
        .channels = 8,
        .sample_format = JTS_RING_SAMPLE_FORMAT_S32LE,
        .period_frames = 2048,
        .n_slots = 2,
    };
    const char *reason = NULL;
    CHECK(jts_ring_slot_bytes(&at_cap) == 65536, "boundary: slot_bytes is exactly the cap");
    CHECK(jts_ring_slot_bytes(&at_cap) == (size_t)JTS_RING_MAX_SLOT_BYTES,
          "boundary: the cap constant is 65536");
    CHECK(jts_ring_geometry_validate(&at_cap, &reason) == 0,
          "boundary: exactly at the slot-bytes cap is accepted");

    jts_ring_geometry_t over_cap = at_cap;
    over_cap.period_frames = 2049;
    CHECK(jts_ring_slot_bytes(&over_cap) == 65536 + 32,
          "boundary: one frame over is 32 bytes over the cap");
    CHECK(jts_ring_geometry_validate(&over_cap, &reason) != 0,
          "boundary: one frame over the slot-bytes cap is rejected");
}

// A copy path that strides as i16/2ch would move a quarter of the slot.
static void test_wide_slot_publish_consume_roundtrip(void) {
    char path[256];
    tmp_path(path, sizeof(path), "wide-roundtrip");
    jts_ring_geometry_t g = {
        .rate = 48000,
        .channels = 6,
        .sample_format = JTS_RING_SAMPLE_FORMAT_S32LE,
        .period_frames = 128,
        .n_slots = 2,
    };
    jts_ring_writer_t w;
    CHECK(jts_ring_writer_open(path, &g, &w) == 0, "wide writer open");
    CHECK(w.slot_bytes == 3072, "wide writer slot_bytes == 128 * 6 * 4");
    CHECK(w.map_len == jts_ring_file_size(&g), "wide map covers the whole file");

    jts_ring_reader_t r;
    CHECK(jts_ring_reader_open(path, &g, &r) == 0, "wide reader open");

    // Hand-computed, not read off `w` (the code under test): a mutation that
    // corrupts samples_per_slot must fail the CHECK below, not undersize this
    // malloc into a heap overflow.
    size_t n = 128 * 6; // period_frames * channels == 768 i32 samples
    CHECK(jts_ring_samples_per_slot(&w.geometry) == n,
          "wide writer samples_per_slot == 128 * 6");
    int32_t *payload = malloc(n * sizeof(int32_t));
    // Values outside the i16 range in every channel: a narrow copy path
    // truncates them, and the per-channel offset makes a channel-stride bug
    // visible as a misplaced value.
    for (size_t f = 0; f < g.period_frames; f++) {
        for (uint32_t c = 0; c < g.channels; c++) {
            payload[f * g.channels + c] = (int32_t)((f + 1) * 100000 + (int32_t)c);
        }
    }
    CHECK(jts_ring_writer_publish(&w, payload) == JTS_RING_PUBLISH_OK, "wide publish ok");

    int32_t *out = calloc(n, sizeof(int32_t));
    CHECK(jts_ring_reader_consume(&r, out) == JTS_RING_SLOT_FILLED, "wide consume filled");
    CHECK(memcmp(out, payload, n * sizeof(int32_t)) == 0,
          "wide payload roundtrips byte-for-byte (no narrow stride)");
    CHECK(jts_ring_reader_consume(&r, out) == JTS_RING_SLOT_EMPTY,
          "wide ring empty after drain");
    int all_zero = 1;
    for (size_t i = 0; i < n; i++)
        if (out[i] != 0) all_zero = 0;
    CHECK(all_zero, "wide empty read zero-fills every sample");

    free(payload);
    free(out);
    jts_ring_reader_close(&r);
    jts_ring_writer_close(&w);
    unlink(path);
}

static void test_publish_consume_roundtrip(void) {
    char path[256];
    tmp_path(path, sizeof(path), "roundtrip");
    jts_ring_geometry_t g = proto_geometry();
    jts_ring_writer_t w;
    CHECK(jts_ring_writer_open(path, &g, &w) == 0, "writer open");

    test_reader_t r;
    reader_attach(&r, &w);

    size_t n = jts_ring_samples_per_slot(&w.geometry);
    int16_t *payload = malloc(n * sizeof(int16_t));
    for (size_t i = 0; i < n; i++) payload[i] = (int16_t)(i * 3 - 5);

    jts_ring_publish_result_t pr = jts_ring_writer_publish(&w, payload);
    CHECK(pr == JTS_RING_PUBLISH_OK, "publish ok");
    CHECK(w.published_slots == 1, "published_slots == 1");

    int16_t *out = calloc(n, sizeof(int16_t));
    CHECK(reader_consume(&r, out) == 1, "consume filled");
    CHECK(memcmp(out, payload, n * sizeof(int16_t)) == 0, "payload roundtrip");
    CHECK(reader_consume(&r, out) == 0, "consume empty after drain");

    free(payload);
    free(out);
    jts_ring_writer_close(&w);
    unlink(path);
}

static void test_ping_pong_bounding(void) {
    char path[256];
    tmp_path(path, sizeof(path), "pingpong");
    jts_ring_geometry_t g = proto_geometry();
    jts_ring_writer_t w;
    CHECK(jts_ring_writer_open(path, &g, &w) == 0, "writer open");
    test_reader_t r;
    reader_attach(&r, &w);

    size_t n = jts_ring_samples_per_slot(&w.geometry);
    int16_t *s = calloc(n, sizeof(int16_t));
    for (size_t i = 0; i < n; i++) s[i] = 1;

    CHECK(jts_ring_writer_publish(&w, s) == JTS_RING_PUBLISH_OK, "publish slot 0");
    CHECK(jts_ring_writer_publish(&w, s) == JTS_RING_PUBLISH_OK, "publish slot 1");
    CHECK(jts_ring_writer_occupancy_slots(&w) == 2, "occupancy 2 (full)");

    // Full ring, LIVE reader that never advances: publish waits, then drops
    // after the bounded tick cap.
    jts_ring_publish_result_t pr = jts_ring_writer_publish(&w, s);
    CHECK(pr == JTS_RING_PUBLISH_DROPPED, "full-ring bounded wait -> drop");
    CHECK(w.full_waits >= 1, "counted a full wait");

    int16_t *out = calloc(n, sizeof(int16_t));
    CHECK(reader_consume(&r, out) == 1, "consume one");
    CHECK(jts_ring_writer_publish(&w, s) == JTS_RING_PUBLISH_OK, "publish after consume");

    free(s);
    free(out);
    jts_ring_writer_close(&w);
    unlink(path);
}

static void test_no_reader_free_run_drop(void) {
    // No reader ever attaches (reader_pid stays 0). The free-run is what keeps
    // CamillaDSP from wedging when outputd is down, and what makes an
    // `aplay -D jts_ring_playback ... /dev/zero` open probe terminate.
    char path[256];
    tmp_path(path, sizeof(path), "noreader");
    jts_ring_geometry_t g = proto_geometry();
    jts_ring_writer_t w;
    CHECK(jts_ring_writer_open(path, &g, &w) == 0, "writer open");

    size_t n = jts_ring_samples_per_slot(&w.geometry);
    int16_t *s = calloc(n, sizeof(int16_t));
    int ok = 0, dropped = 0;
    for (int i = 0; i < 10; i++) {
        jts_ring_publish_result_t pr = jts_ring_writer_publish(&w, s);
        if (pr == JTS_RING_PUBLISH_OK) ok++;
        else if (pr == JTS_RING_PUBLISH_DROPPED) dropped++;
    }
    CHECK(ok == (int)g.n_slots, "filled exactly n_slots before dropping");
    CHECK(dropped == 10 - (int)g.n_slots, "dropped the rest (no live reader)");
    CHECK(w.drop_no_reader == (uint64_t)dropped, "drop_no_reader counter");

    free(s);
    jts_ring_writer_close(&w);
    unlink(path);
}

// --- ioplug pointer/avail model ---
//
// ALSA grants `transfer` (publish's only playback caller) at most `avail`
// frames, so the wedge these tests reproduce lives at the `avail` gate: a test
// that calls publish UNCONDITIONALLY cannot reach it. The model
//
//   1. calls jts_ring_pointer_report, the function the plugin returns from
//      `pointer`;
//
//   2. models ALSA's hw_ptr inference (snd_pcm_ioplug_hw_ptr_update):
//      `pointer()` returns a value mod buffer_size; ALSA computes
//        delta = (ret >= last_hw) ? ret - last_hw : buffer_size + ret - last_hw
// and ADDS it to a running (boundary-space) hw_ptr, then stores ret as last_hw.
// avail comes from THAT accumulated hw_ptr, and the alias wedge lives there: a
// raw advance of exactly buffer_size gives delta 0, the accumulated hw_ptr
// falls a lap behind, and avail pins at 0. The raw pre-modulo hw_ptr cannot SEE
// the alias.
//
// stage_frames is 0 here: the ioplug stages, the writer core does not.
typedef struct {
    uint64_t appl_frames;
    jts_ring_pointer_state_t ptr;
    uint64_t alsa_hw_ptr;            // ALSA's accumulated (boundary-space) hw_ptr
    uint64_t alsa_last_hw;           // last pointer() return ALSA stored (mod-buffer)
    int alsa_last_hw_valid;          // 0 until the first pointer() read
    uint64_t buffer_size;            // n_slots * period_frames
    uint32_t period;
    // The plugin samples CLOCK_MONOTONIC_RAW here; the model lets the TEST
    // advance `now_ns`, so a rate property is checkable without sleeping.
    // pace_nominal 0 = ungoverned.
    int pace_nominal;
    uint64_t now_ns;
} ioplug_model_t;

// One `pointer` read + ALSA's hw_ptr inference, as snd_pcm_ioplug_hw_ptr_update
// does it (no BOUNDARY_WA flag, so wrap_point == buffer_size).
static void ioplug_model_pointer_tick(ioplug_model_t *m, jts_ring_writer_t *w) {
    jts_ring_pointer_inputs_t in = {
        .appl_frames = m->appl_frames,
        .occupancy_slots = jts_ring_writer_occupancy_slots(w),
        .stage_frames = 0,
        .period_frames = m->period,
        .buffer_size = m->buffer_size,
        .reader_live = jts_ring_writer_reader_is_live(w),
        .pace_nominal = m->pace_nominal,
        .now_ns = m->now_ns,
        .rate = 48000,
    };
    uint64_t raw = jts_ring_pointer_report(&m->ptr, &in);
    uint64_t ret = raw % m->buffer_size;
    if (!m->alsa_last_hw_valid) {
        // First read: ALSA seeds last_hw from it, hw_ptr stays 0.
        m->alsa_last_hw = ret;
        m->alsa_last_hw_valid = 1;
        return;
    }
    uint64_t delta = (ret >= m->alsa_last_hw) ? (ret - m->alsa_last_hw)
                                              : (m->buffer_size + ret - m->alsa_last_hw);
    m->alsa_hw_ptr += delta;
    m->alsa_last_hw = ret;
}

// ALSA hw_avail for a playback ioplug: buffer_size - (appl_ptr - hw_ptr).
static uint64_t ioplug_model_avail(ioplug_model_t *m, jts_ring_writer_t *w) {
    ioplug_model_pointer_tick(m, w);
    uint64_t used = (m->appl_frames >= m->alsa_hw_ptr) ? (m->appl_frames - m->alsa_hw_ptr)
                                                       : 0; // frames queued, not drained
    return (used <= m->buffer_size) ? (m->buffer_size - used) : 0;
}

static ioplug_model_t ioplug_model_new(const jts_ring_geometry_t *g) {
    ioplug_model_t m;
    memset(&m, 0, sizeof(m));
    m.buffer_size = (uint64_t)g->n_slots * g->period_frames;
    m.period = g->period_frames;
    return m;
}

static void test_no_reader_pointer_keeps_advancing(void) {
    // publish runs ONLY when a whole period of avail exists (the ALSA
    // discipline). With a dead reader an honest in_flight pins avail at 0 the
    // moment occupancy hits n_slots, and this loop makes no progress at all.
    char path[256];
    tmp_path(path, sizeof(path), "noreaderptr");
    jts_ring_geometry_t g = proto_geometry();
    g.n_slots = 4;
    jts_ring_writer_t w;
    CHECK(jts_ring_writer_open(path, &g, &w) == 0, "writer open");

    size_t n = jts_ring_samples_per_slot(&w.geometry);
    int16_t *s = calloc(n, sizeof(int16_t));
    const uint32_t period = g.period_frames;

    ioplug_model_t m = ioplug_model_new(&g);

    int publishes = 0;
    uint64_t prev_hw_ptr = 0;
    for (int tick = 0; tick < 200; tick++) {
        uint64_t avail = ioplug_model_avail(&m, &w);
        CHECK(avail >= period,
              "readerless avail stays >= one period (dual-mode pointer, no wedge)");
        uint64_t hw = m.alsa_hw_ptr;
        CHECK(hw >= prev_hw_ptr, "hw_ptr monotonic non-decreasing (never back-jumps)");
        prev_hw_ptr = hw;
        // The ioplug publishes whole slots, so model one period per tick.
        jts_ring_publish_result_t pr = jts_ring_writer_publish(&w, s);
        CHECK(pr == JTS_RING_PUBLISH_OK || pr == JTS_RING_PUBLISH_DROPPED,
              "publish returns (never hangs) with no reader");
        m.appl_frames += period;
        publishes++;
        CHECK(jts_ring_writer_occupancy_slots(&w) <= (uint64_t)g.n_slots,
              "occupancy bounded by ring depth (not pinned full-forever)");
    }
    CHECK(publishes == 200, "gate stayed open for every tick (no wedge)");
    CHECK(jts_ring_writer_occupancy_slots(&w) == (uint64_t)g.n_slots,
          "ring full at steady free-run");

    free(s);
    jts_ring_writer_close(&w);
    unlink(path);
}

static void test_gate_faithful_dead_ring_opens_without_publish(void) {
    // Probing avail without any publish isolates the gate to the pointer/avail
    // path.
    char path[256];
    tmp_path(path, sizeof(path), "gatefaithful");
    jts_ring_geometry_t g = proto_geometry();
    g.n_slots = 4;
    jts_ring_writer_t w;
    CHECK(jts_ring_writer_open(path, &g, &w) == 0, "writer open");

    size_t n = jts_ring_samples_per_slot(&w.geometry);
    int16_t *s = calloc(n, sizeof(int16_t));
    const uint32_t period = g.period_frames;

    // Tick the pointer on every publish: each step is then one period <
    // buffer_size, so the clamp lets the accumulated hw_ptr track appl.
    ioplug_model_t m = ioplug_model_new(&g);
    for (uint32_t i = 0; i < g.n_slots + 2; i++) { // +2 = force the full state
        (void)jts_ring_writer_publish(&w, s);
        m.appl_frames += period;
        (void)ioplug_model_avail(&m, &w);
    }
    CHECK(jts_ring_writer_occupancy_slots(&w) == (uint64_t)g.n_slots,
          "ring full (occupancy == n_slots) before the no-publish avail probe");
    CHECK(!jts_ring_writer_reader_is_live(&w), "reader is dead (never attached)");

    // With appl_frames frozen and the reader dead, the pointer returns the SAME
    // value each tick and ALSA's inference adds 0. The gate must stay open at
    // that steady value.
    uint64_t first_avail = ioplug_model_avail(&m, &w);
    CHECK(first_avail >= period,
          "full readerless ring: avail is OPEN (>= one period) without any publish");
    for (int tick = 0; tick < 8; tick++) {
        uint64_t avail = ioplug_model_avail(&m, &w);
        CHECK(avail > 0, "readerless avail stays OPEN across probe ticks (no alias to 0)");
        CHECK(avail == first_avail,
              "readerless avail is STABLE with no publish (frozen appl -> delta 0)");
    }

    free(s);
    jts_ring_writer_close(&w);
    unlink(path);
}

static void test_reader_attach_midplay_hw_ptr_monotonic(void) {
    // A reader that appears MID-WRITE must not make ALSA's hw_ptr jump backward
    // (ALSA requires it monotonic) nor alias a full-buffer step to a zero
    // delta. While dead, in_flight is 0 and hw_ptr runs near appl; once the
    // reader is live, occupancy re-grows and the honest hw_ptr would step BACK.
    // The reported-position clamp holds it.
    char path[256];
    tmp_path(path, sizeof(path), "attachmidplay");
    jts_ring_geometry_t g = proto_geometry();
    g.n_slots = 4;
    jts_ring_writer_t w;
    CHECK(jts_ring_writer_open(path, &g, &w) == 0, "writer open");

    size_t n = jts_ring_samples_per_slot(&w.geometry);
    int16_t *s = calloc(n, sizeof(int16_t));
    int16_t *out = calloc(n, sizeof(int16_t));
    const uint32_t period = g.period_frames;

    ioplug_model_t m = ioplug_model_new(&g);

    // Phase 1: readerless free-run, one period per tick, so no step can alias.
    uint64_t prev = 0;
    for (int i = 0; i < 12; i++) {
        (void)jts_ring_writer_publish(&w, s);
        m.appl_frames += period;
        uint64_t avail = ioplug_model_avail(&m, &w);
        CHECK(avail >= period, "phase1 avail open (dead reader, no wedge)");
        CHECK(m.alsa_hw_ptr >= prev, "phase1 hw_ptr monotonic (dead reader)");
        prev = m.alsa_hw_ptr;
    }

    test_reader_t r;
    reader_attach(&r, &w);
    CHECK(jts_ring_writer_occupancy_slots(&w) == 0, "occupancy collapses to 0 on attach");
    CHECK(jts_ring_writer_reader_is_live(&w), "reader now live");
    uint64_t avail_first_live = ioplug_model_avail(&m, &w);
    CHECK(avail_first_live > 0, "dead->live transition keeps avail open (no alias)");
    CHECK(m.alsa_hw_ptr >= prev, "dead->live transition is monotonic (no back-jump)");
    prev = m.alsa_hw_ptr;

    // Phase 3: the writer publishes ahead of an idle reader. A full ring with a
    // LIVE lagging reader is legitimately not-writable (back-pressure), so only
    // monotonicity is asserted here.
    for (int i = 0; i < 6; i++) {
        (void)jts_ring_writer_publish(&w, s); // occupancy climbs (reader idle)
        m.appl_frames += period;
        (void)ioplug_model_avail(&m, &w);
        CHECK(m.alsa_hw_ptr >= prev, "phase3 hw_ptr never regresses while reader lags (clamped)");
        prev = m.alsa_hw_ptr;
    }
    while (jts_ring_writer_occupancy_slots(&w) > 0) {
        CHECK(reader_consume(&r, out) == 1, "reader drains a slot");
        (void)ioplug_model_avail(&m, &w);
        CHECK(m.alsa_hw_ptr >= prev, "drain phase hw_ptr monotonic non-decreasing");
        prev = m.alsa_hw_ptr;
    }
    // avail settles to buffer minus ALSA's one-period first-read seed lag, a
    // constant of ALSA's own hw_ptr model, so assert near-full and STABLE.
    (void)ioplug_model_avail(&m, &w);
    uint64_t avail_a = ioplug_model_avail(&m, &w);
    uint64_t avail_b = ioplug_model_avail(&m, &w);
    CHECK(jts_ring_writer_occupancy_slots(&w) == 0, "ring empty after full drain");
    CHECK(avail_a >= m.buffer_size - period,
          "fully drained + settled: avail is near-full (honest accounting restored)");
    CHECK(avail_b == avail_a, "drained avail is STABLE across ticks (no residual alias)");

    free(s);
    free(out);
    jts_ring_writer_close(&w);
    unlink(path);
}

// --- mod-buffer full-lap ALIAS regressions ---
//
// Each test below builds the state where the HONEST position advances by one
// full buffer between two pointer reads, which ALSA's mod-buffer inference
// reads as zero, and asserts that an UNCLAMPED pointer WOULD alias there, so
// the clamp is what keeps these green.

// ALSA's mod-buffer delta for two raw positions (snd_pcm_ioplug_hw_ptr_update,
// no BOUNDARY_WA).
static uint64_t alsa_delta(uint64_t prev_raw, uint64_t cur_raw, uint64_t buffer) {
    uint64_t prev = prev_raw % buffer;
    uint64_t cur = cur_raw % buffer;
    return (cur >= prev) ? (cur - prev) : (buffer + cur - prev);
}

static void test_alias_live_reader_drain_gap(void) {
    // A LIVE reader drains a full ring during an app-side gap >= one buffer
    // duration: honest hw_ptr lags appl by a full buffer before the gap and
    // equals it after.
    char path[256];
    tmp_path(path, sizeof(path), "aliasdraingap");
    jts_ring_geometry_t g = proto_geometry();
    g.n_slots = 4;
    jts_ring_writer_t w;
    CHECK(jts_ring_writer_open(path, &g, &w) == 0, "writer open");
    test_reader_t r;
    reader_attach(&r, &w);

    size_t n = jts_ring_samples_per_slot(&w.geometry);
    int16_t *s = calloc(n, sizeof(int16_t));
    int16_t *out = calloc(n, sizeof(int16_t));
    const uint32_t period = g.period_frames;
    ioplug_model_t m = ioplug_model_new(&g);

    for (uint32_t i = 0; i < g.n_slots; i++) {
        CHECK(jts_ring_writer_publish(&w, s) == JTS_RING_PUBLISH_OK, "publish to brim");
        m.appl_frames += period;
        (void)ioplug_model_avail(&m, &w);
    }
    CHECK(jts_ring_writer_occupancy_slots(&w) == (uint64_t)g.n_slots, "ring full");
    uint64_t raw_before = m.ptr.last_reported;      // honest hw_ptr lags appl by one buffer
    uint64_t hw_before = m.alsa_hw_ptr;

    // The app-side GAP: no pointer read while the reader drains the WHOLE ring.
    while (jts_ring_writer_occupancy_slots(&w) > 0) {
        CHECK(reader_consume(&r, out) == 1, "reader drains during app gap");
    }
    CHECK(jts_ring_writer_occupancy_slots(&w) == 0, "reader emptied the ring in the gap");

    uint64_t honest_unclamped = m.appl_frames; // occ 0, stage 0, reader live
    CHECK(honest_unclamped - raw_before == m.buffer_size,
          "unclamped honest jump is exactly one buffer (the alias precondition)");
    CHECK(alsa_delta(raw_before, honest_unclamped, m.buffer_size) == 0,
          "unclamped: full-buffer jump aliases to ZERO delta (would wedge)");

    int saw_progress = 0;
    for (int tick = 0; tick < (int)g.n_slots + 2; tick++) {
        uint64_t hw_prev = m.alsa_hw_ptr;
        uint64_t avail = ioplug_model_avail(&m, &w);
        CHECK(avail > 0, "clamped: avail reopens after the full-drain gap (no alias wedge)");
        CHECK(m.alsa_hw_ptr >= hw_prev, "clamped: hw_ptr monotonic across catch-up");
        if (m.alsa_hw_ptr > hw_before) saw_progress = 1;
    }
    CHECK(saw_progress, "clamped: hw_ptr made real forward progress (unwedged)");
    CHECK(m.alsa_hw_ptr - hw_before == m.buffer_size,
          "clamped: the full buffer of drain is eventually reflected (spread, not lost)");

    free(s);
    free(out);
    jts_ring_writer_close(&w);
    unlink(path);
}

static void test_alias_dead_flip_at_full_ring(void) {
    // The outputd-restart case: the reader dies MID-PLAY at a full ring. When
    // its heartbeat goes stale, the dual-mode discount flips in_flight from a
    // full buffer to 0. No free-run has happened yet (drop_no_reader == 0 at
    // the flip), so this is purely the pointer's problem.
    char path[256];
    tmp_path(path, sizeof(path), "aliasdeadflip");
    jts_ring_geometry_t g = proto_geometry();
    g.n_slots = 4;
    jts_ring_writer_t w;
    CHECK(jts_ring_writer_open(path, &g, &w) == 0, "writer open");
    test_reader_t r;
    reader_attach(&r, &w);

    size_t n = jts_ring_samples_per_slot(&w.geometry);
    int16_t *s = calloc(n, sizeof(int16_t));
    const uint32_t period = g.period_frames;
    ioplug_model_t m = ioplug_model_new(&g);

    for (uint32_t i = 0; i < g.n_slots; i++) {
        CHECK(jts_ring_writer_publish(&w, s) == JTS_RING_PUBLISH_OK, "publish to brim");
        m.appl_frames += period;
        (void)ioplug_model_avail(&m, &w);
    }
    CHECK(jts_ring_writer_occupancy_slots(&w) == (uint64_t)g.n_slots, "ring full+live");
    CHECK(w.drop_no_reader == 0, "no free-run drops yet (pure pointer case)");
    uint64_t raw_before = m.ptr.last_reported;
    uint64_t hw_before = m.alsa_hw_ptr;

    jts_ring_header_t *h = (jts_ring_header_t *)w.base;
    atomic_store_explicit(&h->reader_heartbeat_ns,
                          jts_ring_monotonic_ns() + 1000000000ull, memory_order_relaxed);
    CHECK(jts_ring_writer_reader_is_live(&w), "a heartbeat ahead of the clock sample is live");

    // The reader DIES: read_seq does not change, so the discount is the only
    // thing that moves.
    atomic_store_explicit(&h->reader_heartbeat_ns, 1, memory_order_relaxed);
    CHECK(!jts_ring_writer_reader_is_live(&w), "reader now dead (stale heartbeat)");

    uint64_t honest_unclamped = m.appl_frames;
    CHECK(honest_unclamped - raw_before == m.buffer_size,
          "unclamped dead-flip jump is exactly one buffer (alias precondition)");
    CHECK(alsa_delta(raw_before, honest_unclamped, m.buffer_size) == 0,
          "unclamped: dead-flip full-buffer jump aliases to ZERO delta (would wedge)");

    int publishes = 0;
    for (int tick = 0; tick < 40; tick++) {
        uint64_t avail = ioplug_model_avail(&m, &w);
        CHECK(avail > 0, "clamped: dead-flip keeps avail open (no alias wedge)");
        if (avail >= period) {
            jts_ring_publish_result_t pr = jts_ring_writer_publish(&w, s);
            CHECK(pr == JTS_RING_PUBLISH_OK || pr == JTS_RING_PUBLISH_DROPPED,
                  "publish returns (free-run) after dead flip");
            m.appl_frames += period;
            publishes++;
        }
        CHECK(jts_ring_writer_occupancy_slots(&w) <= (uint64_t)g.n_slots,
              "occupancy bounded by free-run after dead flip");
    }
    CHECK(publishes > 0, "clamped: transfer/publish resumed after the reader died");
    CHECK(w.drop_no_reader > 0, "free-run reclaim engaged once the gate reopened");
    CHECK(m.alsa_hw_ptr > hw_before, "clamped: hw_ptr advanced past the pre-death lag");

    free(s);
    jts_ring_writer_close(&w);
    unlink(path);
}

static void test_alias_dead_to_live_recovery(void) {
    // A reader attaches to a readerless free-run but does NOT drain yet, so
    // occupancy grows and the honest hw_ptr would step back up to a full
    // buffer. hw_ptr must stay monotonic, and avail must reopen once the reader
    // paces.
    char path[256];
    tmp_path(path, sizeof(path), "aliasdeadtolive");
    jts_ring_geometry_t g = proto_geometry();
    g.n_slots = 4;
    jts_ring_writer_t w;
    CHECK(jts_ring_writer_open(path, &g, &w) == 0, "writer open");

    size_t n = jts_ring_samples_per_slot(&w.geometry);
    int16_t *s = calloc(n, sizeof(int16_t));
    int16_t *out = calloc(n, sizeof(int16_t));
    const uint32_t period = g.period_frames;
    ioplug_model_t m = ioplug_model_new(&g);

    for (int i = 0; i < 12; i++) {
        uint64_t avail = ioplug_model_avail(&m, &w);
        CHECK(avail >= period, "dead free-run avail open");
        (void)jts_ring_writer_publish(&w, s);
        m.appl_frames += period;
    }
    uint64_t hw_before = m.alsa_hw_ptr;

    test_reader_t r;
    reader_attach(&r, &w);
    CHECK(jts_ring_writer_reader_is_live(&w), "reader live after attach");
    uint64_t prev = m.alsa_hw_ptr;
    for (int i = 0; i < (int)g.n_slots; i++) {
        (void)jts_ring_writer_publish(&w, s); // reader idle: occupancy climbs
        m.appl_frames += period;
        (void)ioplug_model_avail(&m, &w);
        // The ring legitimately fills here and avail shrinks toward 0
        // (back-pressure), so assert only monotonicity; the paced phase below
        // proves avail reopens.
        CHECK(m.alsa_hw_ptr >= prev, "recovery: hw_ptr never regresses");
        prev = m.alsa_hw_ptr;
    }

    for (int i = 0; i < 12; i++) {
        if (jts_ring_writer_occupancy_slots(&w) > 0)
            CHECK(reader_consume(&r, out) == 1, "reader paces a drain");
        uint64_t avail = ioplug_model_avail(&m, &w);
        CHECK(avail > 0, "paced recovery: avail open");
        CHECK(m.alsa_hw_ptr >= prev, "paced recovery: hw_ptr monotonic");
        prev = m.alsa_hw_ptr;
        (void)jts_ring_writer_publish(&w, s);
        m.appl_frames += period;
    }
    CHECK(m.alsa_hw_ptr > hw_before, "recovery made real forward progress (never wedged)");

    free(s);
    free(out);
    jts_ring_writer_close(&w);
    unlink(path);
}

static void test_reader_returns_after_free_run_resyncs(void) {
    // The writer advanced read_seq on the absent reader's behalf; a reader
    // attaching then must resync to the writer tip.
    char path[256];
    tmp_path(path, sizeof(path), "resyncafterfreerun");
    jts_ring_geometry_t g = proto_geometry();
    g.n_slots = 4;
    jts_ring_writer_t w;
    CHECK(jts_ring_writer_open(path, &g, &w) == 0, "writer open");

    size_t n = jts_ring_samples_per_slot(&w.geometry);
    int16_t *s = calloc(n, sizeof(int16_t));
    int16_t *out = calloc(n, sizeof(int16_t));

    // write_seq and read_seq both climb (drop-oldest), so occupancy stays full
    // but bounded.
    for (int i = 0; i < 20; i++) (void)jts_ring_writer_publish(&w, s);
    jts_ring_header_t *h = (jts_ring_header_t *)w.base;
    uint64_t wseq_before_attach = atomic_load_explicit(&h->write_seq, memory_order_acquire);
    uint64_t rseq_before_attach = atomic_load_explicit(&h->read_seq, memory_order_acquire);
    CHECK(wseq_before_attach - rseq_before_attach == (uint64_t)g.n_slots,
          "occupancy bounded at n_slots after free-run (read_seq advanced)");
    CHECK(rseq_before_attach > 0, "read_seq advanced on absent reader's behalf");

    test_reader_t r;
    reader_attach(&r, &w);
    CHECK(r.read_seq == wseq_before_attach, "reader resynced read_seq to write tip");
    CHECK(jts_ring_writer_occupancy_slots(&w) == 0, "occupancy collapses to 0 on attach");
    CHECK(reader_consume(&r, out) == 0, "empty read immediately after resync");

    for (size_t i = 0; i < n; i++) s[i] = (int16_t)(i + 100);
    CHECK(jts_ring_writer_publish(&w, s) == JTS_RING_PUBLISH_OK,
          "publish OK to a live reader after free-run");
    CHECK(reader_consume(&r, out) == 1, "reader consumes the post-resync slot");
    CHECK(memcmp(out, s, n * sizeof(int16_t)) == 0, "post-resync payload is intact");

    free(s);
    free(out);
    jts_ring_writer_close(&w);
    unlink(path);
}

static void test_attach_second_writer_bumps_epoch(void) {
    char path[256];
    tmp_path(path, sizeof(path), "epoch");
    jts_ring_geometry_t g = proto_geometry();
    jts_ring_writer_t w1;
    CHECK(jts_ring_writer_open(path, &g, &w1) == 0, "writer 1 open");
    jts_ring_header_t *h = (jts_ring_header_t *)w1.base;
    uint64_t e1 = atomic_load_explicit(&h->writer_epoch, memory_order_acquire);
    uint64_t wseq1 = w1.write_seq;
    // Writer 1 is CLOSED first, as in production: a writer holds an EXCLUSIVE
    // flock for the life of its mapping, so two live writers on one ring are
    // refused. The epoch and write_seq live in the HEADER and survive the
    // close.
    jts_ring_writer_close(&w1);
    h = NULL; // w1's mapping is gone
    jts_ring_writer_t w2;
    CHECK(jts_ring_writer_open(path, &g, &w2) == 0, "writer 2 attach");
    uint64_t e2 = atomic_load_explicit(
        &((jts_ring_header_t *)w2.base)->writer_epoch, memory_order_acquire);
    CHECK(e2 > e1, "epoch bumped on second writer attach");
    CHECK(w2.write_seq == wseq1, "second writer continues from stored write_seq");
    jts_ring_writer_close(&w2);
    unlink(path);
}

static void test_geometry_mismatch_is_fatal(void) {
    char path[256];
    tmp_path(path, sizeof(path), "mismatch");
    jts_ring_geometry_t g = proto_geometry();
    jts_ring_writer_t w;
    CHECK(jts_ring_writer_open(path, &g, &w) == 0, "writer open 128");
    jts_ring_geometry_t wrong = g;
    wrong.period_frames = 256;
    jts_ring_writer_t w2;
    int rc = jts_ring_writer_open(path, &wrong, &w2);
    CHECK(rc < 0, "geometry mismatch is fatal (rc < 0)");
    CHECK(w2.base == NULL, "failed writer attach leaves mapping detached");
    CHECK(w2.fd == -1, "failed writer attach leaves fd detached");

    jts_ring_reader_t r2;
    rc = jts_ring_reader_open(path, &wrong, &r2);
    CHECK(rc < 0, "reader geometry mismatch is fatal (rc < 0)");
    CHECK(r2.base == NULL, "failed reader attach leaves mapping detached");
    CHECK(r2.fd == -1, "failed reader attach leaves fd detached");
    jts_ring_writer_close(&w);
    unlink(path);
}

static void test_writer_creates_missing_parent_dir(void) {
    // The tmpfs directory does not exist after a boot, and an O_EXCL create in
    // it would fail ENOENT.
    char dir[256];
    char path[320];
    snprintf(dir, sizeof(dir), "/tmp/jts-ring-ctest-%d-mkparent", (int)getpid());
    char rm[512];
    snprintf(rm, sizeof(rm), "rm -rf '%s'", dir);
    (void)!system(rm);
    snprintf(path, sizeof(path), "%s/nested/content.ring", dir);

    jts_ring_geometry_t g = proto_geometry();
    jts_ring_writer_t w;
    int rc = jts_ring_writer_open(path, &g, &w);
    CHECK(rc == 0, "writer_open creates the missing parent dir (no ENOENT)");
    if (rc == 0) jts_ring_writer_close(&w);
    (void)!system(rm);
}

static void test_reader_creates_missing_parent_then_writer_attaches(void) {
    // Ring A's capture reader may beat fanin's writer to an empty tmpfs. The
    // reader must create both the parent and the ring; a later writer must
    // apply only its own epoch/pid/heartbeat stamps.
    char dir[256];
    char path[320];
    snprintf(dir, sizeof(dir), "/tmp/jts-ring-ctest-%d-reader-first", (int)getpid());
    char rm[512];
    snprintf(rm, sizeof(rm), "rm -rf '%s'", dir);
    (void)!system(rm);
    snprintf(path, sizeof(path), "%s/nested/program.ring", dir);

    jts_ring_geometry_t g = proto_geometry();
    g.n_slots = 4;
    jts_ring_reader_t r;
    int rc = jts_ring_reader_open(path, &g, &r);
    CHECK(rc == 0, "reader-first open creates missing parent and ring");
    if (rc == 0) {
        jts_ring_header_t *h = (jts_ring_header_t *)r.base;
        uint64_t magic_version = atomic_load_explicit(
            (_Atomic uint64_t *)r.base, memory_order_acquire);
        CHECK(r.map_len == jts_ring_file_size(&g), "reader-created map has expected size");
        CHECK((uint32_t)magic_version == JTS_RING_MAGIC,
              "reader creator publishes ring magic");
        CHECK((uint32_t)(magic_version >> 32) == JTS_RING_VERSION,
              "reader creator publishes ring version");
        CHECK(atomic_load_explicit(&h->reader_pid, memory_order_relaxed) ==
                  (uint64_t)getpid(),
              "reader creator stamps reader ownership");

        jts_ring_writer_t w;
        int wrc = jts_ring_writer_open(path, &g, &w);
        CHECK(wrc == 0, "writer attaches to reader-created ring");
        if (wrc == 0) {
            CHECK(w.map_len == r.map_len, "both roles agree on reader-created map size");
            CHECK(w.geometry.n_slots == g.n_slots,
                  "writer sees reader-created geometry");
            CHECK(atomic_load_explicit(&h->writer_epoch, memory_order_acquire) == 1,
                  "writer attach bumps epoch on reader-created ring");
            CHECK(atomic_load_explicit(&h->writer_pid, memory_order_relaxed) ==
                      (uint64_t)getpid(),
                  "writer attaches with its own ownership stamp");
            CHECK(atomic_load_explicit(&h->reader_pid, memory_order_relaxed) ==
                      (uint64_t)getpid(),
                  "writer attach preserves reader ownership stamp");
            jts_ring_writer_close(&w);
        }
        jts_ring_reader_close(&r);
    }
    (void)!system(rm);
}

static void test_magicless_foreign_file_is_rejected_without_reclaim(void) {
    // A full-size file whose creator never published magic is torn. Under /tmp
    // it is foreign, so both roles must fail closed without unlinking it and
    // without leaking their temporary mapping/fd.
    char path[256];
    tmp_path(path, sizeof(path), "foreign-torn");
    jts_ring_geometry_t g = proto_geometry();
    int fd = open(path, O_RDWR | O_CREAT | O_TRUNC | O_CLOEXEC, 0660);
    CHECK(fd >= 0, "create full-size foreign torn file");
    if (fd < 0) return;
    int truncate_rc = ftruncate(fd, (off_t)jts_ring_file_size(&g));
    CHECK(truncate_rc == 0, "size foreign torn file without publishing magic");
    close(fd);
    if (truncate_rc != 0) {
        unlink(path);
        return;
    }

    jts_ring_writer_t w;
    int rc = jts_ring_writer_open(path, &g, &w);
    CHECK(rc == -EINVAL, "writer rejects non-owned magicless file");
    CHECK(w.base == NULL, "rejected writer mapping is detached");
    CHECK(w.fd == -1, "rejected writer fd is detached");
    CHECK(access(path, F_OK) == 0, "writer does not reclaim foreign torn file");

    jts_ring_reader_t r;
    rc = jts_ring_reader_open(path, &g, &r);
    CHECK(rc == -EINVAL, "reader rejects non-owned magicless file");
    CHECK(r.base == NULL, "rejected reader mapping is detached");
    CHECK(r.fd == -1, "rejected reader fd is detached");
    CHECK(access(path, F_OK) == 0, "reader does not reclaim foreign torn file");
    unlink(path);
}

static void test_simultaneous_first_open_waits_for_creator_ftruncate(void) {
    // A holds the transaction lock after O_EXCL create but before ftruncate; B
    // and C both prove they are blocked on that SAME lock, then attach serially
    // after A is released. Nobody may classify A's zero-size live inode as torn
    // or replace it.
    char path[320];
    owned_tmp_path(path, sizeof(path), "first-open-race");
    jts_ring_geometry_t g = proto_geometry();

    int creator_ready[2] = {-1, -1};
    int creator_release[2] = {-1, -1};
    int lock_wait_ready[2] = {-1, -1};
    CHECK(pipe(creator_ready) == 0, "create creator-ready barrier pipe");
    CHECK(pipe(creator_release) == 0, "create creator-release barrier pipe");
    CHECK(pipe(lock_wait_ready) == 0, "create lock-wait barrier pipe");
    if (creator_ready[0] < 0 || creator_release[0] < 0 || lock_wait_ready[0] < 0) {
        unlink(path);
        return;
    }

    char creator_ready_fd[32];
    char creator_release_fd[32];
    snprintf(creator_ready_fd, sizeof(creator_ready_fd), "%d", creator_ready[1]);
    snprintf(creator_release_fd, sizeof(creator_release_fd), "%d", creator_release[0]);
    CHECK(setenv("JTS_RING_TEST_CREATOR_READY_FD", creator_ready_fd, 1) == 0,
          "arm creator-ready hook");
    CHECK(setenv("JTS_RING_TEST_CREATOR_RELEASE_FD", creator_release_fd, 1) == 0,
          "arm creator-release hook");
    pid_t creator = fork();
    CHECK(creator >= 0, "fork barrier-held public creator");
    if (creator == 0) {
        close(creator_ready[0]);
        close(creator_release[1]);
        close(lock_wait_ready[0]);
        close(lock_wait_ready[1]);
        jts_ring_writer_t w;
        int rc = jts_ring_writer_open(path, &g, &w);
        if (rc == 0) jts_ring_writer_close(&w);
        _exit(rc == 0 ? 0 : 2);
    }
    unsetenv("JTS_RING_TEST_CREATOR_READY_FD");
    unsetenv("JTS_RING_TEST_CREATOR_RELEASE_FD");
    close(creator_ready[1]);
    close(creator_release[0]);
    if (creator < 0) {
        close(creator_ready[0]);
        close(creator_release[1]);
        close(lock_wait_ready[0]);
        close(lock_wait_ready[1]);
        unlink(path);
        return;
    }

    test_inode_observation_t creator_observation = {0};
    int creator_ready_rc = read_observation(creator_ready[0], &creator_observation);
    CHECK(creator_ready_rc == 0, "creator reports its O_EXCL inode before ftruncate");
    CHECK(creator_observation.size == 0, "O_EXCL creator inode is still zero-size");

    char lock_wait_fd[32];
    snprintf(lock_wait_fd, sizeof(lock_wait_fd), "%d", lock_wait_ready[1]);
    CHECK(setenv("JTS_RING_TEST_LOCK_WAIT_FD", lock_wait_fd, 1) == 0,
          "arm competitor lock-wait hook");

    pid_t attacher_b = fork();
    CHECK(attacher_b >= 0, "fork simultaneous public attacher B");
    if (attacher_b == 0) {
        close(lock_wait_ready[0]);
        close(creator_ready[0]);
        close(creator_release[1]);
        jts_ring_writer_t w;
        int rc = jts_ring_writer_open(path, &g, &w);
        if (rc == 0) jts_ring_writer_close(&w);
        _exit(rc == 0 ? 0 : 3);
    }
    pid_t attacher_c = fork();
    CHECK(attacher_c >= 0, "fork simultaneous public attacher C");
    if (attacher_c == 0) {
        close(lock_wait_ready[0]);
        close(creator_ready[0]);
        close(creator_release[1]);
        jts_ring_writer_t w;
        int rc = jts_ring_writer_open(path, &g, &w);
        if (rc == 0) jts_ring_writer_close(&w);
        _exit(rc == 0 ? 0 : 4);
    }
    unsetenv("JTS_RING_TEST_LOCK_WAIT_FD");
    close(lock_wait_ready[1]);
    if (attacher_b < 0 || attacher_c < 0) {
        CHECK(write(creator_release[1], "x", 1) == 1, "release creator after fork failure");
        int creator_status = 0;
        waitpid(creator, &creator_status, 0);
        close(creator_ready[0]);
        close(creator_release[1]);
        close(lock_wait_ready[0]);
        unlink(path);
        return;
    }

    char waits[2] = {0};
    CHECK(read_bytes_bounded(lock_wait_ready[0], waits, sizeof(waits)) == 0,
          "B and C both report production open-lock contention");

    CHECK(write(creator_release[1], "x", 1) == 1,
          "release creator only after B and C are serialized behind it");
    close(creator_ready[0]);
    close(creator_release[1]);
    close(lock_wait_ready[0]);

    int creator_status = 0;
    int attacher_b_status = 0;
    int attacher_c_status = 0;
    CHECK(waitpid(creator, &creator_status, 0) == creator,
          "join delayed public creator");
    CHECK(waitpid(attacher_b, &attacher_b_status, 0) == attacher_b,
          "join simultaneous public attacher B");
    CHECK(waitpid(attacher_c, &attacher_c_status, 0) == attacher_c,
          "join simultaneous public attacher C");
    CHECK(WIFEXITED(creator_status) && WEXITSTATUS(creator_status) == 0,
          "O_EXCL-winning public opener succeeds");
    CHECK(WIFEXITED(attacher_b_status) && WEXITSTATUS(attacher_b_status) == 0,
          "competing public opener B waits and attaches");
    CHECK(WIFEXITED(attacher_c_status) && WEXITSTATUS(attacher_c_status) == 0,
          "competing public opener C waits and attaches");
    struct stat path_st;
    CHECK(creator_ready_rc == 0 && stat(path, &path_st) == 0 &&
              (uint64_t)path_st.st_dev == creator_observation.dev &&
              (uint64_t)path_st.st_ino == creator_observation.ino,
          "owned path still names the original creator inode");

    unlink(path);
}

static void test_stale_reclaimer_a_cannot_delete_replacement_for_b_and_c(void) {
    char path[320];
    owned_tmp_path(path, sizeof(path), "stale-reclaimer-a-b-c");
    jts_ring_geometry_t g = proto_geometry();
    int torn_fd = open(path, O_RDWR | O_CREAT | O_EXCL | O_CLOEXEC, 0660);
    CHECK(torn_fd >= 0, "create stale-reclaimer torn inode");
    if (torn_fd < 0) return;
    CHECK(ftruncate(torn_fd, (off_t)jts_ring_file_size(&g)) == 0,
          "size stale-reclaimer torn inode");
    struct stat torn_st;
    CHECK(fstat(torn_fd, &torn_st) == 0, "stat stale-reclaimer torn inode");

    int reclaim_ready[2] = {-1, -1};
    int reclaim_release[2] = {-1, -1};
    int lock_wait[2] = {-1, -1};
    int results[2] = {-1, -1};
    CHECK(pipe(reclaim_ready) == 0, "create reclaim-ready pipe");
    CHECK(pipe(reclaim_release) == 0, "create reclaim-release pipe");
    CHECK(pipe(lock_wait) == 0, "create stale-reclaimer lock-wait pipe");
    CHECK(pipe(results) == 0, "create stale-reclaimer result pipe");
    if (reclaim_ready[0] < 0 || reclaim_release[0] < 0 || lock_wait[0] < 0 ||
        results[0] < 0) {
        close(torn_fd);
        unlink(path);
        return;
    }

    char ready_fd[32], release_fd[32], result_fd[32];
    snprintf(ready_fd, sizeof(ready_fd), "%d", reclaim_ready[1]);
    snprintf(release_fd, sizeof(release_fd), "%d", reclaim_release[0]);
    snprintf(result_fd, sizeof(result_fd), "%d", results[1]);
    CHECK(setenv("JTS_RING_TEST_RECLAIM_READY_FD", ready_fd, 1) == 0,
          "arm reclaimer A ready hook");
    CHECK(setenv("JTS_RING_TEST_RECLAIM_RELEASE_FD", release_fd, 1) == 0,
          "arm reclaimer A release hook");
    pid_t a = fork();
    CHECK(a >= 0, "fork stale reclaimer A");
    if (a == 0) {
        jts_ring_writer_t w;
        int rc = jts_ring_writer_open(path, &g, &w);
        if (rc == 0) {
            test_inode_observation_t observed;
            struct stat st;
            if (fstat(w.fd, &st) == 0) {
                observed = (test_inode_observation_t){.dev = (uint64_t)st.st_dev,
                                                      .ino = (uint64_t)st.st_ino,
                                                      .size = (int64_t)st.st_size};
                if (write_bytes(results[1], &observed, sizeof(observed)) < 0) rc = -1;
            }
            jts_ring_writer_close(&w);
        }
        _exit(rc == 0 ? 0 : 6);
    }
    unsetenv("JTS_RING_TEST_RECLAIM_READY_FD");
    unsetenv("JTS_RING_TEST_RECLAIM_RELEASE_FD");
    close(reclaim_ready[1]);
    close(reclaim_release[0]);
    char reclaim_signal = 0;
    CHECK(read_bytes_bounded(reclaim_ready[0], &reclaim_signal, 1) == 0,
          "A holds lock after torn classification and before reclaim");

    char lock_fd_text[32];
    snprintf(lock_fd_text, sizeof(lock_fd_text), "%d", lock_wait[1]);
    CHECK(setenv("JTS_RING_TEST_LOCK_WAIT_FD", lock_fd_text, 1) == 0,
          "arm stale B/C lock-wait hook");
    pid_t b = fork();
    if (b == 0) {
        jts_ring_writer_t w;
        int rc = jts_ring_writer_open(path, &g, &w);
        if (rc == 0) {
            if (report_fd_identity(results[1], w.fd) < 0) rc = -1;
            jts_ring_writer_close(&w);
        }
        _exit(rc == 0 ? 0 : 7);
    }
    pid_t c = fork();
    if (c == 0) {
        jts_ring_writer_t w;
        int rc = jts_ring_writer_open(path, &g, &w);
        if (rc == 0) {
            if (report_fd_identity(results[1], w.fd) < 0) rc = -1;
            jts_ring_writer_close(&w);
        }
        _exit(rc == 0 ? 0 : 8);
    }
    unsetenv("JTS_RING_TEST_LOCK_WAIT_FD");
    close(lock_wait[1]);
    char waits[2] = {0};
    CHECK(read_bytes_bounded(lock_wait[0], waits, sizeof(waits)) == 0,
          "stale B and C serialize behind reclaimer A");
    CHECK(write(reclaim_release[1], "x", 1) == 1, "release reclaimer A");
    close(reclaim_ready[0]);
    close(reclaim_release[1]);
    close(lock_wait[0]);
    close(results[1]);

    test_inode_observation_t observed[3] = {{0}};
    CHECK(read_bytes_bounded(results[0], observed, sizeof(observed)) == 0,
          "A, B, and C report their final mapped inode");
    close(results[0]);
    int sa = 0, sb = 0, sc = 0;
    CHECK(waitpid(a, &sa, 0) == a && WIFEXITED(sa) && WEXITSTATUS(sa) == 0,
          "stale reclaimer A succeeds");
    CHECK(waitpid(b, &sb, 0) == b && WIFEXITED(sb) && WEXITSTATUS(sb) == 0,
          "stale contender B succeeds");
    CHECK(waitpid(c, &sc, 0) == c && WIFEXITED(sc) && WEXITSTATUS(sc) == 0,
          "stale contender C succeeds");
    CHECK(observed[0].dev == observed[1].dev &&
              observed[0].ino == observed[1].ino &&
              observed[0].dev == observed[2].dev &&
              observed[0].ino == observed[2].ino,
          "A, B, and C all map one replacement inode");
    CHECK(observed[0].dev != (uint64_t)torn_st.st_dev ||
              observed[0].ino != (uint64_t)torn_st.st_ino,
          "serialized reclaim replaced the original torn inode once");
    close(torn_fd);
    unlink(path);
}

static void test_creator_refuses_success_after_path_replacement(void) {
    char path[320];
    char orphan[352];
    owned_tmp_path(path, sizeof(path), "creator-path-replaced");
    snprintf(orphan, sizeof(orphan), "%s.orphan", path);
    jts_ring_geometry_t g = proto_geometry();
    int ready[2] = {-1, -1};
    int release[2] = {-1, -1};
    CHECK(pipe(ready) == 0, "create post-init ready pipe");
    CHECK(pipe(release) == 0, "create post-init release pipe");
    if (ready[0] < 0 || release[0] < 0) return;

    char ready_fd[32];
    char release_fd[32];
    snprintf(ready_fd, sizeof(ready_fd), "%d", ready[1]);
    snprintf(release_fd, sizeof(release_fd), "%d", release[0]);
    CHECK(setenv("JTS_RING_TEST_POST_INIT_READY_FD", ready_fd, 1) == 0,
          "arm post-init ready hook");
    CHECK(setenv("JTS_RING_TEST_POST_INIT_RELEASE_FD", release_fd, 1) == 0,
          "arm post-init release hook");
    pid_t creator = fork();
    CHECK(creator >= 0, "fork path-replaced creator");
    if (creator == 0) {
        close(ready[0]);
        close(release[1]);
        jts_ring_writer_t w;
        int rc = jts_ring_writer_open(path, &g, &w);
        if (rc == 0) jts_ring_writer_close(&w);
        _exit(rc == 0 ? 0 : 5);
    }
    unsetenv("JTS_RING_TEST_POST_INIT_READY_FD");
    unsetenv("JTS_RING_TEST_POST_INIT_RELEASE_FD");
    close(ready[1]);
    close(release[0]);
    if (creator < 0) {
        close(ready[0]);
        close(release[1]);
        return;
    }

    test_inode_observation_t created = {0};
    CHECK(read_observation(ready[0], &created) == 0,
          "creator reports initialized fd before ownership verification");
    CHECK(rename(path, orphan) == 0, "replace linked creator pathname");
    CHECK(mkdir(path, 0770) == 0, "install non-ring replacement at pathname");
    CHECK(write(release[1], "x", 1) == 1,
          "release creator after pathname replacement");
    close(ready[0]);
    close(release[1]);
    int status = 0;
    CHECK(waitpid(creator, &status, 0) == creator, "join path-replaced creator");
    CHECK(WIFEXITED(status) && WEXITSTATUS(status) != 0,
          "creator never reports success for an fd no longer linked at path");
    struct stat orphan_st;
    CHECK(stat(orphan, &orphan_st) == 0 &&
              (uint64_t)orphan_st.st_dev == created.dev &&
              (uint64_t)orphan_st.st_ino == created.ino,
          "initialized orphan is the creator fd that failed ownership proof");
    rmdir(path);
    unlink(orphan);
}

static void test_open_retry_exhaustion_releases_lock(void) {
    char path[320];
    owned_tmp_path(path, sizeof(path), "retry-exhaustion");
    jts_ring_geometry_t g = proto_geometry();
    CHECK(setenv("JTS_RING_TEST_FORCE_RETRY", "1", 1) == 0,
          "arm deterministic retry exhaustion");
    jts_ring_writer_t exhausted;
    int rc = jts_ring_writer_open(path, &g, &exhausted);
    unsetenv("JTS_RING_TEST_FORCE_RETRY");
    CHECK(rc == -EAGAIN, "eight open attempts exhaust with stable EAGAIN");
    CHECK(exhausted.base == NULL && exhausted.fd == -1,
          "retry exhaustion leaves public mapping detached");

    jts_ring_writer_t recovered;
    rc = jts_ring_writer_open(path, &g, &recovered);
    CHECK(rc == 0, "lock is released after retry-exhaustion error");
    if (rc == 0) jts_ring_writer_close(&recovered);
    char lock_path[384];
    snprintf(lock_path, sizeof(lock_path), "%s%s", path,
             JTS_RING_OPEN_LOCK_SUFFIX);
    struct stat lock_st;
    CHECK(stat(lock_path, &lock_st) == 0 && (lock_st.st_mode & 0777) == 0660,
          "C opener heals transaction lock mode to group-writable 0660");
    unlink(path);
}

static void test_owned_magicless_file_is_reclaimed(void) {
    char path[320];
    owned_tmp_path(path, sizeof(path), "owned-torn");
    jts_ring_geometry_t g = proto_geometry();
    int fd = open(path, O_RDWR | O_CREAT | O_EXCL | O_CLOEXEC, 0660);
    CHECK(fd >= 0, "create owned magicless file");
    if (fd < 0) return;
    CHECK(ftruncate(fd, (off_t)jts_ring_file_size(&g)) == 0,
          "size owned magicless file");
    struct stat old_st;
    int stat_rc = fstat(fd, &old_st);
    CHECK(stat_rc == 0, "stat owned magicless inode");
    if (stat_rc != 0) {
        close(fd);
        unlink(path);
        return;
    }

    jts_ring_reader_t r;
    int rc = jts_ring_reader_open(path, &g, &r);
    CHECK(rc == 0, "reader reclaims owned magicless file");
    if (rc == 0) {
        struct stat new_st;
        CHECK(fstat(r.fd, &new_st) == 0 &&
                  (new_st.st_dev != old_st.st_dev || new_st.st_ino != old_st.st_ino),
              "owned reclaim replaced the torn inode");
        uint64_t magic_version = atomic_load_explicit(
            (_Atomic uint64_t *)r.base, memory_order_acquire);
        CHECK((uint32_t)magic_version == JTS_RING_MAGIC,
              "reclaimed owned ring publishes valid magic");
        jts_ring_reader_close(&r);
    }
    close(fd);
    unlink(path);
}

static void test_owned_reclaim_enoent_retries_after_concurrent_reclaimer(void) {
    // The test seam removes the torn inode as a competing reclaimer would, then
    // reports ENOENT to this opener.
    char path[320];
    owned_tmp_path(path, sizeof(path), "reclaim-enoent");
    jts_ring_geometry_t g = proto_geometry();
    int fd = open(path, O_RDWR | O_CREAT | O_EXCL | O_CLOEXEC, 0660);
    CHECK(fd >= 0, "create owned ring for concurrent-reclaimer retry");
    if (fd < 0) return;
    CHECK(ftruncate(fd, (off_t)jts_ring_file_size(&g)) == 0,
          "size owned ring for concurrent-reclaimer retry");
    struct stat old_st;
    int stat_rc = fstat(fd, &old_st);
    CHECK(stat_rc == 0, "stat pre-reclaim torn inode");
    if (stat_rc != 0) {
        close(fd);
        unlink(path);
        return;
    }

    char forced_errno[32];
    snprintf(forced_errno, sizeof(forced_errno), "%d", ENOENT);
    CHECK(setenv("JTS_RING_TEST_UNLINK_ERRNO", forced_errno, 1) == 0,
          "arm one-shot concurrent-reclaimer ENOENT");
    jts_ring_reader_t r;
    int rc = jts_ring_reader_open(path, &g, &r);
    unsetenv("JTS_RING_TEST_UNLINK_ERRNO");
    CHECK(rc == 0, "ENOENT from a concurrent reclaimer retries and succeeds");
    if (rc == 0) {
        struct stat new_st;
        CHECK(fstat(r.fd, &new_st) == 0 &&
                  (new_st.st_dev != old_st.st_dev || new_st.st_ino != old_st.st_ino),
              "concurrent-reclaimer retry maps a replacement inode");
        uint64_t magic_version = atomic_load_explicit(
            (_Atomic uint64_t *)r.base, memory_order_acquire);
        CHECK((uint32_t)magic_version == JTS_RING_MAGIC,
              "concurrent-reclaimer retry publishes valid magic");
        jts_ring_reader_close(&r);
    }
    close(fd);
    unlink(path);
}

static void test_owned_reclaim_failure_is_logged_and_fail_closed(void) {
    // The unlink seam fails after the full attach/magic timeout.
    char path[320];
    char log_path[320];
    owned_tmp_path(path, sizeof(path), "reclaim-failure");
    snprintf(log_path, sizeof(log_path), "%s/reclaim-failure.log", g_owned_dir);
    unlink(log_path);
    jts_ring_geometry_t g = proto_geometry();
    int fd = open(path, O_RDWR | O_CREAT | O_EXCL | O_CLOEXEC, 0660);
    CHECK(fd >= 0, "create owned ring for unlink failure");
    if (fd < 0) return;
    CHECK(ftruncate(fd, (off_t)jts_ring_file_size(&g)) == 0,
          "size owned ring for unlink failure");
    close(fd);

    int log_fd = open(log_path, O_RDWR | O_CREAT | O_TRUNC | O_CLOEXEC, 0660);
    CHECK(log_fd >= 0, "open reclaim failure event capture");
    int saved_stderr = dup(STDERR_FILENO);
    CHECK(saved_stderr >= 0, "save stderr for reclaim failure event");
    if (log_fd >= 0 && saved_stderr >= 0) {
        char forced_errno[32];
        snprintf(forced_errno, sizeof(forced_errno), "%d", EACCES);
        CHECK(setenv("JTS_RING_TEST_UNLINK_ERRNO", forced_errno, 1) == 0,
              "force owned unlink failure");
        fflush(stderr);
        CHECK(dup2(log_fd, STDERR_FILENO) >= 0, "capture reclaim failure event");
        jts_ring_writer_t w;
        int rc = jts_ring_writer_open(path, &g, &w);
        fflush(stderr);
        CHECK(dup2(saved_stderr, STDERR_FILENO) >= 0, "restore stderr");
        unsetenv("JTS_RING_TEST_UNLINK_ERRNO");
        CHECK(rc == -EACCES, "unlink failure returns its permission errno");
        CHECK(w.base == NULL && w.fd == -1,
              "unlink failure leaves writer detached");
        CHECK(access(path, F_OK) == 0, "unlink failure preserves torn file");

        CHECK(lseek(log_fd, 0, SEEK_SET) == 0, "rewind reclaim failure event");
        char log_buf[512] = {0};
        ssize_t got = read(log_fd, log_buf, sizeof(log_buf) - 1);
        CHECK(got > 0 && strstr(log_buf,
                                "event=jts_ring.writer.reclaim_failed errno=") != NULL,
              "unlink failure emits stable reclaim_failed event");
    }
    if (saved_stderr >= 0) close(saved_stderr);
    if (log_fd >= 0) close(log_fd);
    unlink(path);
    unlink(log_path);
}

static void test_can_accept_semantics(void) {
    // Full WITH a live reader is the case where the ioplug withholds POLLOUT.
    char path[256];
    tmp_path(path, sizeof(path), "canaccept");
    jts_ring_geometry_t g = proto_geometry();
    jts_ring_writer_t w;
    CHECK(jts_ring_writer_open(path, &g, &w) == 0, "writer open");

    size_t n = jts_ring_samples_per_slot(&w.geometry);
    int16_t *s = calloc(n, sizeof(int16_t));

    CHECK(jts_ring_writer_can_accept(&w) == 1, "empty ring accepts");

    test_reader_t r;
    reader_attach(&r, &w); // live reader, fresh heartbeat
    CHECK(jts_ring_writer_publish(&w, s) == JTS_RING_PUBLISH_OK, "publish 0");
    CHECK(jts_ring_writer_publish(&w, s) == JTS_RING_PUBLISH_OK, "publish 1");
    CHECK(jts_ring_writer_occupancy_slots(&w) == 2, "full");
    CHECK(jts_ring_writer_can_accept(&w) == 0, "full+live-reader does NOT accept");

    jts_ring_header_t *h = (jts_ring_header_t *)w.base;
    atomic_store_explicit(&h->reader_heartbeat_ns, 1, memory_order_relaxed);
    CHECK(jts_ring_writer_can_accept(&w) == 1, "full+dead-reader accepts (free-run drop)");

    free(s);
    jts_ring_writer_close(&w);
    unlink(path);
}

static void test_deep_ring_16_slots(void) {
    // The 16-slot ceiling gives CamillaDSP an ALSA buffer (16*128 = 2048
    // frames) that clears its negotiated buffer and target_level.
    char path[256];
    tmp_path(path, sizeof(path), "deep16");
    jts_ring_geometry_t g = proto_geometry();
    g.n_slots = 16;
    const char *reason = NULL;
    CHECK(jts_ring_geometry_validate(&g, &reason) == 0, "16 slots is valid");
    CHECK(jts_ring_file_size(&g) == 128 + 16 * 512, "16-slot file size");

    jts_ring_writer_t w;
    CHECK(jts_ring_writer_open(path, &g, &w) == 0, "writer open 16 slots");
    test_reader_t r;
    reader_attach(&r, &w);

    size_t n = jts_ring_samples_per_slot(&w.geometry);
    int16_t *s = calloc(n, sizeof(int16_t));
    int16_t *out = calloc(n, sizeof(int16_t));

    for (uint32_t i = 0; i < 16; i++) {
        CHECK(jts_ring_writer_publish(&w, s) == JTS_RING_PUBLISH_OK, "publish to brim");
        CHECK(jts_ring_writer_occupancy_slots(&w) == (uint64_t)(i + 1), "occupancy climbs");
    }
    CHECK(jts_ring_writer_can_accept(&w) == 0, "16/16 full+live does NOT accept");
    CHECK(reader_consume(&r, out) == 1, "drain one from a deep ring");
    CHECK(jts_ring_writer_occupancy_slots(&w) == 15, "occupancy drops after drain");
    CHECK(jts_ring_writer_can_accept(&w) == 1, "space freed -> writable");
    CHECK(jts_ring_writer_publish(&w, s) == JTS_RING_PUBLISH_OK, "publish after drain");
    CHECK(jts_ring_writer_occupancy_slots(&w) == 16, "back to full");

    free(s);
    free(out);
    jts_ring_writer_close(&w);
    unlink(path);
}

static void test_occupancy_tracks_reader_drain(void) {
    // The ioplug `pointer` derives
    //   hw_ptr = appl_frames - (occupancy_slots * period_frames + stage_frames)
    // so ALSA's avail/delay reflect the READER's drain progress. An
    // accept-tracking pointer makes camilla see delay ~= 0 and flap between
    // stalled and resumed.
    char path[256];
    tmp_path(path, sizeof(path), "drainptr");
    jts_ring_geometry_t g = proto_geometry();
    g.n_slots = 4;
    jts_ring_writer_t w;
    CHECK(jts_ring_writer_open(path, &g, &w) == 0, "writer open");
    test_reader_t r;
    reader_attach(&r, &w);

    size_t n = jts_ring_samples_per_slot(&w.geometry);
    int16_t *s = calloc(n, sizeof(int16_t));
    int16_t *out = calloc(n, sizeof(int16_t));

    const uint32_t period = g.period_frames;
    uint64_t appl_frames = 0;

    for (int i = 0; i < 3; i++) {
        CHECK(jts_ring_writer_publish(&w, s) == JTS_RING_PUBLISH_OK, "publish");
        appl_frames += period;
    }
    uint64_t in_flight = jts_ring_writer_occupancy_slots(&w) * (uint64_t)period;
    CHECK(in_flight == 3ull * period, "in_flight == 3 periods before any drain");
    uint64_t hw_ptr = appl_frames - in_flight;
    CHECK(hw_ptr == 0, "hw_ptr still 0 (reader has drained nothing)");

    CHECK(reader_consume(&r, out) == 1, "drain one");
    in_flight = jts_ring_writer_occupancy_slots(&w) * (uint64_t)period;
    CHECK(in_flight == 2ull * period, "in_flight fell one period");
    hw_ptr = appl_frames - in_flight;
    CHECK(hw_ptr == (uint64_t)period, "hw_ptr advanced one period on drain");

    CHECK(reader_consume(&r, out) == 1, "drain two");
    CHECK(reader_consume(&r, out) == 1, "drain three");
    in_flight = jts_ring_writer_occupancy_slots(&w) * (uint64_t)period;
    CHECK(in_flight == 0, "ring empty -> in_flight 0");
    hw_ptr = appl_frames - in_flight;
    CHECK(hw_ptr == appl_frames, "hw_ptr caught appl_frames when fully drained");

    free(s);
    free(out);
    jts_ring_writer_close(&w);
    unlink(path);
}

static void test_drain_flush_partial_slot(void) {
    // The building blocks of the ioplug's `.drain`; its flush + bounded-wait
    // loop is ALSA-linked and Pi-only.
    char path[256];
    tmp_path(path, sizeof(path), "drainflush");
    jts_ring_geometry_t g = proto_geometry();
    g.n_slots = 4;
    jts_ring_writer_t w;
    CHECK(jts_ring_writer_open(path, &g, &w) == 0, "writer open");
    test_reader_t r;
    reader_attach(&r, &w);

    size_t n = jts_ring_samples_per_slot(&w.geometry);            // frames*channels
    const uint32_t period = g.period_frames;
    // A PARTIAL stage: k real frames, the rest zero-padded as jts_ring_drain
    // does.
    const uint32_t k = period / 3; // not slot-aligned
    int16_t *stage = calloc(n, sizeof(int16_t));
    for (uint32_t f = 0; f < k; f++)
        for (uint32_t c = 0; c < g.channels; c++)
            stage[f * g.channels + c] = (int16_t)(f + 1);

    CHECK(jts_ring_writer_publish(&w, stage) == JTS_RING_PUBLISH_OK,
          "padded partial slot publishes as a whole slot");
    CHECK(jts_ring_writer_occupancy_slots(&w) == 1, "one slot in flight after flush");

    int16_t *out = calloc(n, sizeof(int16_t));
    CHECK(reader_consume(&r, out) == 1, "reader consumes the flushed slot");
    int real_ok = 1, pad_ok = 1;
    for (uint32_t f = 0; f < k; f++)
        for (uint32_t c = 0; c < g.channels; c++)
            if (out[f * g.channels + c] != (int16_t)(f + 1)) real_ok = 0;
    for (uint32_t f = k; f < period; f++)
        for (uint32_t c = 0; c < g.channels; c++)
            if (out[f * g.channels + c] != 0) pad_ok = 0;
    CHECK(real_ok, "flushed slot preserves the real (pre-pad) frames");
    CHECK(pad_ok, "flushed slot zero-pads the tail (no stale/garbage frames)");
    CHECK(jts_ring_writer_occupancy_slots(&w) == 0, "ring empty after drain flush+consume");

    free(stage);
    free(out);
    jts_ring_writer_close(&w);
    unlink(path);
}

// Ring A CAPTURE-direction tests: the REAL writer and reader cores against each
// other, plus a capture ioplug model that drives
// jts_ring_capture_pointer_report.

// A distinct per-slot marker, so a roundtrip proves the CORRECT (oldest-first)
// slot came out.
static void mark_slot(int16_t *buf, size_t samples, int16_t marker) {
    for (size_t i = 0; i < samples; i++) buf[i] = (int16_t)(marker + (int16_t)(i & 0x7));
}

static void test_reader_roundtrip_vs_writer(void) {
    char path[256];
    tmp_path(path, sizeof(path), "rdr-roundtrip");
    jts_ring_geometry_t g = proto_geometry();
    g.n_slots = 4;
    jts_ring_writer_t w;
    CHECK(jts_ring_writer_open(path, &g, &w) == 0, "writer open");
    jts_ring_reader_t r;
    CHECK(jts_ring_reader_open(path, &g, &r) == 0, "reader open");

    size_t n = jts_ring_samples_per_slot(&w.geometry);
    int16_t *s = calloc(n, sizeof(int16_t));
    int16_t *out = calloc(n, sizeof(int16_t));

    for (int16_t k = 0; k < 3; k++) {
        mark_slot(s, n, (int16_t)(1000 + k * 100));
        CHECK(jts_ring_writer_publish(&w, s) == JTS_RING_PUBLISH_OK, "publish marked slot");
    }
    CHECK(jts_ring_reader_occupancy_slots(&r) == 3, "reader sees 3 unread slots");
    for (int16_t k = 0; k < 3; k++) {
        mark_slot(s, n, (int16_t)(1000 + k * 100));
        CHECK(jts_ring_reader_consume(&r, out) == JTS_RING_SLOT_FILLED, "consume filled");
        CHECK(memcmp(out, s, n * sizeof(int16_t)) == 0, "oldest-first payload fidelity");
    }
    CHECK(jts_ring_reader_consume(&r, out) == JTS_RING_SLOT_EMPTY, "empty after drain");
    int all_zero = 1;
    for (size_t i = 0; i < n; i++) if (out[i] != 0) all_zero = 0;
    CHECK(all_zero, "empty read zero-fills out");
    CHECK(r.frames_read_slots == 3, "frames_read_slots counter");

    free(s);
    free(out);
    jts_ring_reader_close(&r);
    jts_ring_writer_close(&w);
    unlink(path);
}

static void test_reader_attach_resync_drops_stale(void) {
    // The writer fills the ring with no reader. A reader attaching LATER must
    // see it as EMPTY, not replay old audio.
    char path[256];
    tmp_path(path, sizeof(path), "rdr-resync");
    jts_ring_geometry_t g = proto_geometry();
    g.n_slots = 4;
    jts_ring_writer_t w;
    CHECK(jts_ring_writer_open(path, &g, &w) == 0, "writer open");

    size_t n = jts_ring_samples_per_slot(&w.geometry);
    int16_t *s = calloc(n, sizeof(int16_t));
    for (int i = 0; i < 10; i++) {
        mark_slot(s, n, (int16_t)(i * 10));
        (void)jts_ring_writer_publish(&w, s);
    }
    uint64_t wseq_at_attach =
        atomic_load_explicit(&((jts_ring_header_t *)w.base)->write_seq, memory_order_acquire);
    CHECK(wseq_at_attach == 10, "writer advanced write_seq to 10 (free-run)");

    jts_ring_reader_t r;
    CHECK(jts_ring_reader_open(path, &g, &r) == 0, "reader attach after writer ran ahead");
    CHECK(r.read_seq == wseq_at_attach, "reader resynced read_seq = write_seq");
    int16_t *out = calloc(n, sizeof(int16_t));
    CHECK(jts_ring_reader_consume(&r, out) == JTS_RING_SLOT_EMPTY,
          "post-resync ring is EMPTY (stale slots dropped, no replay)");

    free(s);
    free(out);
    jts_ring_reader_close(&r);
    jts_ring_writer_close(&w);
    unlink(path);
}

static void test_reader_defensive_resync_on_overrun(void) {
    // A wedged reader's read_seq fell far behind while the writer free-ran
    // drop-oldest: never read a slot the writer may be mid-overwriting.
    char path[256];
    tmp_path(path, sizeof(path), "rdr-defensive");
    jts_ring_geometry_t g = proto_geometry();
    g.n_slots = 4;
    jts_ring_writer_t w;
    CHECK(jts_ring_writer_open(path, &g, &w) == 0, "writer open");
    jts_ring_reader_t r;
    CHECK(jts_ring_reader_open(path, &g, &r) == 0, "reader open");

    size_t n = jts_ring_samples_per_slot(&w.geometry);
    int16_t *s = calloc(n, sizeof(int16_t));
    int16_t *out = calloc(n, sizeof(int16_t));

    // Force W - R > n_slots by hand through the header.
    jts_ring_header_t *h = (jts_ring_header_t *)w.base;
    atomic_store_explicit(&h->write_seq, (uint64_t)g.n_slots + 3, memory_order_release);
    r.read_seq = 0; // wedged mirror
    CHECK(jts_ring_reader_consume(&r, out) == JTS_RING_SLOT_EMPTY,
          "defensive resync fast-forwards to tip -> empty (not a torn slot)");
    CHECK(r.reader_resyncs == 1, "counted one defensive resync");
    CHECK(r.read_seq == (uint64_t)g.n_slots + 3, "read_seq fast-forwarded to write_seq");

    free(s);
    free(out);
    jts_ring_reader_close(&r);
    jts_ring_writer_close(&w);
    unlink(path);
}

static void test_reader_ebusy_second_reader(void) {
    // A stray `arecord -D jts_ring_capture` while camilla is attached.
    char path[256];
    tmp_path(path, sizeof(path), "rdr-ebusy");
    jts_ring_geometry_t g = proto_geometry();
    g.n_slots = 4;
    jts_ring_writer_t w;
    CHECK(jts_ring_writer_open(path, &g, &w) == 0, "writer open");

    jts_ring_reader_t r1;
    CHECK(jts_ring_reader_open(path, &g, &r1) == 0, "reader 1 attaches");
    // A nonzero read_seq makes a corrupting second attach observable.
    jts_ring_header_t *h = (jts_ring_header_t *)r1.base;
    uint64_t pid1 = atomic_load_explicit(&h->reader_pid, memory_order_relaxed);
    uint64_t rseq_before = atomic_load_explicit(&h->read_seq, memory_order_relaxed);

    // Our own pid never blocks (re-prepare in the SAME process), so stamp a
    // foreign pid with a fresh heartbeat to model another process.
    uint64_t foreign = (uint64_t)getpid() + 1; // definitely not us
    atomic_store_explicit(&h->reader_pid, foreign, memory_order_relaxed);
    atomic_store_explicit(&h->reader_heartbeat_ns, jts_ring_monotonic_ns(),
                          memory_order_relaxed);

    jts_ring_reader_t r2;
    memset(&r2, 0, sizeof(r2));
    int rc = jts_ring_reader_open(path, &g, &r2);
    CHECK(rc == -EBUSY, "second live reader refused with -EBUSY");
    // The guard refused BEFORE any resync/stamp.
    CHECK(atomic_load_explicit(&h->reader_pid, memory_order_relaxed) == foreign,
          "EBUSY did not clobber the incumbent reader_pid");
    CHECK(atomic_load_explicit(&h->read_seq, memory_order_relaxed) == rseq_before,
          "EBUSY did not clobber read_seq");
    CHECK(r2.base == NULL, "refused reader struct left detached");
    CHECK(r2.fd == -1, "refused reader fd left detached");

    atomic_store_explicit(&h->reader_heartbeat_ns, 1, memory_order_relaxed); // ancient
    jts_ring_reader_t r3;
    CHECK(jts_ring_reader_open(path, &g, &r3) == 0,
          "dead foreign reader does not block a fresh attach");
    CHECK(atomic_load_explicit(&h->reader_pid, memory_order_relaxed) == (uint64_t)getpid(),
          "fresh attach took ownership (our pid)");
    jts_ring_reader_t r4;
    CHECK(jts_ring_reader_open(path, &g, &r4) == 0,
          "our own live pid does not block a re-prepare");
    jts_ring_reader_close(&r4);

    (void)pid1;
    jts_ring_reader_close(&r3);
    // r1's pid was overwritten above; close only clears ours.
    jts_ring_reader_close(&r1);
    jts_ring_writer_close(&w);
    unlink(path);
}

static void test_writer_ebusy_second_writer(void) {
    // Without this guard a second `aplay -D <device>` would open, and two
    // writers advancing write_seq would interleave their slots.
    char path[256];
    tmp_path(path, sizeof(path), "wtr-ebusy");
    jts_ring_geometry_t g = proto_geometry();
    g.n_slots = 4;

    jts_ring_writer_t w1;
    CHECK(jts_ring_writer_open(path, &g, &w1) == 0, "writer 1 attaches");
    jts_ring_header_t *h = (jts_ring_header_t *)w1.base;
    // Nonzero write_seq/epoch make a corrupting second open observable.
    unsigned char slot[JTS_RING_MAX_SLOT_BYTES];
    memset(slot, 0x5A, jts_ring_slot_bytes(&g));
    (void)jts_ring_writer_publish(&w1, slot);
    uint64_t wseq_before = atomic_load_explicit(&h->write_seq, memory_order_relaxed);
    uint64_t epoch_before =
        atomic_load_explicit(&h->writer_epoch, memory_order_relaxed);
    CHECK(wseq_before > 0, "writer 1 advanced write_seq");

    // (1) THE LOCK, in isolation: writer 1 is still open and its pid is OURS,
    // so `foreign_writer_is_live` returns 0 and only the flock can refuse.
    jts_ring_writer_t w2;
    memset(&w2, 0, sizeof(w2));
    // TIME the refusal: nothing else here pins that the wait is FINITE. One
    // lock wait is JTS_RING_OPEN_LOCK_WAIT_TIMEOUT_MS = 500 ms; 1.5 s leaves
    // room for a loaded CI box without admitting a 10x regression.
    uint64_t t0 = jts_ring_monotonic_ns();
    int rc = jts_ring_writer_open(path, &g, &w2);
    uint64_t elapsed_ms = (jts_ring_monotonic_ns() - t0) / 1000000ull;
    CHECK(rc == -EBUSY, "a second live writer is refused with -EBUSY by the lock");
    CHECK(elapsed_ms < 1500,
          "the writer-lock wait must be BOUNDED — a refusal took too long, "
          "which means the deadline was raised or removed (an unbounded wait "
          "hangs the daemon inside snd_pcm_prepare, not just this test)");
    CHECK(elapsed_ms >= 400,
          "...and it must actually WAIT: a refusal that returns instantly means "
          "the bounded wait became fail-fast again, which spuriously fails the "
          "transient concurrent-open case this suite also covers");
    CHECK(w2.base == NULL, "refused writer struct left detached");
    CHECK(w2.fd == -1, "refused writer fd left detached");
    CHECK(atomic_load_explicit(&h->write_seq, memory_order_relaxed) == wseq_before,
          "EBUSY did not clobber write_seq");
    CHECK(atomic_load_explicit(&h->writer_epoch, memory_order_relaxed) == epoch_before,
          "EBUSY did not bump writer_epoch (a reader must not see a phantom "
          "reattach because someone probed the device)");

    // (2) A PAUSED-BUT-OPEN writer stays protected: its heartbeat goes stale
    // because it is stamped only on publish, but the lock is held for the LIFE
    // OF THE MAPPING.
    atomic_store_explicit(&h->writer_heartbeat_ns, 1, memory_order_relaxed); // ancient
    jts_ring_writer_t w_paused;
    memset(&w_paused, 0, sizeof(w_paused));
    CHECK(jts_ring_writer_open(path, &g, &w_paused) == -EBUSY,
          "a PAUSED but still-open writer keeps its ring (the heartbeat has gone "
          "stale; the fd-scoped lock has not)");
    CHECK(w_paused.base == NULL, "refused paused-case writer left detached");

    // (3) A DEAD writer's ring IS reclaimable: closing is what a crash or
    // SIGKILL does to the lock, so the takeover does not depend on heartbeat
    // timing.
    jts_ring_writer_close(&w1);
    jts_ring_writer_t w3;
    CHECK(jts_ring_writer_open(path, &g, &w3) == 0,
          "a dead writer's ring is reclaimable");
    jts_ring_header_t *h3 = (jts_ring_header_t *)w3.base;
    CHECK(atomic_load_explicit(&h3->writer_pid, memory_order_relaxed)
              == (uint64_t)getpid(),
          "fresh attach took ownership (our pid)");
    // Assert the WRITER'S OWN mirror, not the header's, which an open never
    // resets. A writer that zeroed `out->write_seq` would compute a huge
    // occupancy on its next publish and free-run drop-oldest against a healthy
    // reader.
    CHECK(w3.write_seq == wseq_before,
          "the takeover writer's own seq continues from the header rather than "
          "resetting to 0");
    CHECK(atomic_load_explicit(&h3->write_seq, memory_order_relaxed) == wseq_before,
          "the header's file-lifetime write_seq is untouched by a takeover");

    // (4) The HEARTBEAT guard covers a Rust `RingWriter`, which does not take
    // this lock. Model that: release the lock (close), then stamp a FOREIGN
    // live pid + fresh heartbeat through a reader's mapping.
    jts_ring_writer_close(&w3);
    jts_ring_reader_t rr;
    CHECK(jts_ring_reader_open(path, &g, &rr) == 0, "reader mapping for step 4");
    jts_ring_header_t *hf = (jts_ring_header_t *)rr.base;
    uint64_t foreign = (uint64_t)getpid() + 1; // definitely not us
    atomic_store_explicit(&hf->writer_pid, foreign, memory_order_relaxed);
    atomic_store_explicit(&hf->writer_heartbeat_ns, jts_ring_monotonic_ns(),
                          memory_order_relaxed);
    jts_ring_writer_t w4;
    memset(&w4, 0, sizeof(w4));
    CHECK(jts_ring_writer_open(path, &g, &w4) == -EBUSY,
          "a live FOREIGN writer with no lock (the Rust writer) is still refused "
          "by the heartbeat guard");
    CHECK(atomic_load_explicit(&hf->writer_pid, memory_order_relaxed) == foreign,
          "EBUSY did not clobber the incumbent writer_pid");

    // (5) A DEAD foreign writer must NOT block: the same foreign pid with a
    // STALE heartbeat is a crashed writer or a ring left by a previous boot.
    atomic_store_explicit(&hf->writer_heartbeat_ns, 1, memory_order_relaxed);
    jts_ring_writer_t w5;
    CHECK(jts_ring_writer_open(path, &g, &w5) == 0,
          "a DEAD foreign writer (stale heartbeat) does not block a fresh attach");
    CHECK(atomic_load_explicit(&hf->writer_pid, memory_order_relaxed)
              == (uint64_t)getpid(),
          "the fresh attach took ownership from the dead foreign writer");
    jts_ring_writer_close(&w5);

    // (6) Our OWN pid, with the heartbeat that w5 just stamped, does not block.
    atomic_store_explicit(&hf->writer_pid, (uint64_t)getpid(), memory_order_relaxed);
    jts_ring_writer_t w6;
    CHECK(jts_ring_writer_open(path, &g, &w6) == 0,
          "our own live pid does not block a fresh attach");
    jts_ring_writer_close(&w6);

    jts_ring_reader_close(&rr);
    unlink(path);
}

static void test_writer_lock_unopenable_fails_open_and_is_logged(void) {
    // An out-of-unit first creator without UMask=0007 (an operator shell)
    // leaves the lock file 0640 under a different uid. The open then runs
    // without fd-scoped exclusivity, so it must be LOUD: a box in that state
    // otherwise looks healthy.
    char path[256];
    tmp_path(path, sizeof(path), "wtr-lock-unopenable");
    char lock_path[320];
    snprintf(lock_path, sizeof(lock_path), "%s%s", path,
             JTS_RING_WRITER_LOCK_SUFFIX);
    char log_path[320];
    snprintf(log_path, sizeof(log_path), "%s.log", path);
    unlink(lock_path);
    unlink(log_path);

    // A directory where the file must go: open(O_RDWR) on it returns EISDIR.
    CHECK(mkdir(lock_path, 0700) == 0, "stage an unopenable writer-lock path");

    jts_ring_geometry_t g = proto_geometry();
    int log_fd = open(log_path, O_RDWR | O_CREAT | O_TRUNC | O_CLOEXEC, 0660);
    CHECK(log_fd >= 0, "open fail-open event capture");
    int saved_stderr = dup(STDERR_FILENO);
    CHECK(saved_stderr >= 0, "save stderr");
    jts_ring_writer_t w;
    int rc = -1;
    if (log_fd >= 0 && saved_stderr >= 0) {
        fflush(stderr);
        CHECK(dup2(log_fd, STDERR_FILENO) >= 0, "capture fail-open event");
        rc = jts_ring_writer_open(path, &g, &w);
        fflush(stderr);
        CHECK(dup2(saved_stderr, STDERR_FILENO) >= 0, "restore stderr");
    }

    CHECK(rc == 0, "an unopenable lock file FAILS OPEN rather than refusing "
                   "(a renderer must not die over a lock file)");
    CHECK(w.writer_lock_fd == -1,
          "the fail-open writer records that it holds NO lock, so the sentinel "
          "cannot be mistaken for a held fd (0 would be stdin)");

    if (log_fd >= 0) {
        CHECK(lseek(log_fd, 0, SEEK_SET) == 0, "rewind fail-open event");
        char log_buf[1024] = {0};
        ssize_t got = read(log_fd, log_buf, sizeof(log_buf) - 1);
        CHECK(got > 0 &&
                  strstr(log_buf, "event=jts_ring.writer.lock_unavailable") != NULL,
              "losing fd-scoped exclusivity emits a stable, greppable event — "
              "a box running without it must be VISIBLE");
        // ...and the errno must be the REAL cause, not whatever close(2) last
        // set.
        char want_errno[32];
        snprintf(want_errno, sizeof(want_errno), "errno=%d", EISDIR);
        CHECK(got > 0 && strstr(log_buf, want_errno) != NULL,
              "the fail-open event must carry the REAL errno (EISDIR here); "
              "close(2) clobbers errno, so every -2 path has to preserve it");
    }

    if (rc == 0) jts_ring_writer_close(&w);
    if (saved_stderr >= 0) close(saved_stderr);
    if (log_fd >= 0) close(log_fd);
    rmdir(lock_path);
    unlink(log_path);
    unlink(path);
}

static void test_writer_lock_survives_a_sigkilled_incumbent(void) {
    // The kernel drops the lock with the fd, but SIGKILL leaves writer_pid
    // stamped and the heartbeat frozen, so a fresh writer is refused for up to
    // JTS_RING_WRITER_LIVENESS_TIMEOUT_NS. A close() model would clear
    // writer_pid and hide that. It is why a ring writer's RestartSec must not
    // fall below the window.
    char path[256];
    tmp_path(path, sizeof(path), "wtr-sigkill");
    jts_ring_geometry_t g = proto_geometry();

    // No lock held (the kill dropped it), but a FOREIGN pid with a FRESH
    // heartbeat.
    jts_ring_writer_t seed;
    CHECK(jts_ring_writer_open(path, &g, &seed) == 0, "seed the ring");
    jts_ring_writer_close(&seed);

    jts_ring_reader_t rr;
    CHECK(jts_ring_reader_open(path, &g, &rr) == 0, "reader mapping");
    jts_ring_header_t *h = (jts_ring_header_t *)rr.base;
    uint64_t killed = (uint64_t)getpid() + 11;
    atomic_store_explicit(&h->writer_pid, killed, memory_order_relaxed);
    atomic_store_explicit(&h->writer_heartbeat_ns, jts_ring_monotonic_ns(),
                          memory_order_relaxed);

    jts_ring_writer_t w;
    memset(&w, 0, sizeof(w));
    CHECK(jts_ring_writer_open(path, &g, &w) == -EBUSY,
          "a SIGKILLed incumbent's frozen-fresh heartbeat still refuses a new "
          "writer even though its lock is already free — the secondary guard's "
          "<=2s window is real, and this is where RestartSec matters");

    atomic_store_explicit(&h->writer_heartbeat_ns, 1, memory_order_relaxed);
    CHECK(jts_ring_writer_open(path, &g, &w) == 0,
          "past the liveness window the killed writer's ring is reclaimable");
    jts_ring_writer_close(&w);

    jts_ring_reader_close(&rr);
    unlink(path);
}

static void test_reader_close_clears_pid_only_if_ours(void) {
    char path[256];
    tmp_path(path, sizeof(path), "rdr-close-guard");
    jts_ring_geometry_t g = proto_geometry();
    jts_ring_writer_t w;
    CHECK(jts_ring_writer_open(path, &g, &w) == 0, "writer open");
    jts_ring_reader_t r;
    CHECK(jts_ring_reader_open(path, &g, &r) == 0, "reader open");
    // Read the header through the WRITER's mapping of the same file: close()
    // munmaps r.base.
    jts_ring_header_t *h = (jts_ring_header_t *)w.base;
    uint64_t other = (uint64_t)getpid() + 7;
    atomic_store_explicit(&h->reader_pid, other, memory_order_relaxed);
    jts_ring_reader_close(&r);
    CHECK(atomic_load_explicit(&h->reader_pid, memory_order_relaxed) == other,
          "close did not clear a foreign reader_pid (takeover safe)");
    jts_ring_writer_close(&w);
    unlink(path);
}

static void test_reader_epoch_reset_on_writer_reattach(void) {
    char path[256];
    tmp_path(path, sizeof(path), "rdr-epoch");
    jts_ring_geometry_t g = proto_geometry();
    jts_ring_writer_t w1;
    CHECK(jts_ring_writer_open(path, &g, &w1) == 0, "writer 1 open");
    jts_ring_reader_t r;
    CHECK(jts_ring_reader_open(path, &g, &r) == 0, "reader open");
    int16_t *out = calloc(g.period_frames * g.channels, sizeof(int16_t));
    (void)jts_ring_reader_consume(&r, out); // observes epoch 1
    CHECK(r.epoch_resets == 0, "no epoch reset yet");

    // Writer 1 is CLOSED first: two live writers on one ring are refused, and
    // the epoch lives in the HEADER and survives the close.
    jts_ring_writer_close(&w1);
    jts_ring_writer_t w2;
    CHECK(jts_ring_writer_open(path, &g, &w2) == 0, "writer 2 reattach (epoch++)");
    (void)jts_ring_reader_consume(&r, out); // observes the epoch change
    CHECK(r.epoch_resets == 1, "reader counted the writer reattach epoch reset");

    free(out);
    jts_ring_reader_close(&r);
    jts_ring_writer_close(&w2);
    jts_ring_writer_close(&w1);
    unlink(path);
}

// --- capture ioplug model ---
//
// The MIRROR of ioplug_model_t: CAPTURE avail = hw_ptr - appl_ptr (readable),
// through jts_ring_capture_pointer_report. It tracks the plugin's DESTAGE and
// ARMED-silence state: the poll tick (cap_model_poll_arm) arms one period of
// silence when the writer is dead and the ring is empty; the transfer consumes
// it.
typedef struct {
    uint64_t appl_frames;         // frames the app has READ
    jts_ring_pointer_state_t ptr;
    uint64_t alsa_hw_ptr;         // ALSA's accumulated (boundary-space) hw_ptr
    uint64_t alsa_last_hw;        // last pointer() return ALSA stored (mod-buffer)
    int alsa_last_hw_valid;
    uint64_t buffer_size;
    uint32_t period;
    uint64_t pending_silence_frames; // armed but not yet consumed
    uint64_t silence_periods;
    uint64_t destage_frames;         // unread frames in the current destage slot
} cap_model_t;

static cap_model_t cap_model_new(const jts_ring_geometry_t *g) {
    cap_model_t m;
    memset(&m, 0, sizeof(m));
    m.buffer_size = (uint64_t)g->n_slots * g->period_frames;
    m.period = g->period_frames;
    return m;
}

// capture_service_tick's arm step. The emptiness check uses the BOUNDED
// occupancy: an out-of-range W - R resolves to a resync, so it counts as empty.
static void cap_model_poll_arm(cap_model_t *m, jts_ring_reader_t *r) {
    jts_ring_reader_resync_if_overrun(r);
    int writer_live = jts_ring_reader_writer_is_live(r);
    uint64_t occ = jts_ring_capture_occupancy_bounded(
        jts_ring_reader_occupancy_slots(r), (uint32_t)(m->buffer_size / m->period));
    int real_empty = (occ == 0) && (m->destage_frames == 0);
    if (!writer_live && real_empty && m->pending_silence_frames < (uint64_t)m->period) {
        m->pending_silence_frames = (uint64_t)m->period;
    }
}

// One capture `pointer` read + ALSA's accumulation, as
// snd_pcm_ioplug_hw_ptr_update does it.
static void cap_model_pointer_tick(cap_model_t *m, jts_ring_reader_t *r) {
    jts_ring_capture_pointer_inputs_t in = {
        .appl_frames = m->appl_frames,
        .occupancy_slots = jts_ring_reader_occupancy_slots(r),
        .destage_frames = m->destage_frames,
        .pending_silence_frames = m->pending_silence_frames,
        .period_frames = m->period,
        .buffer_size = m->buffer_size,
    };
    uint64_t raw = jts_ring_capture_pointer_report(&m->ptr, &in);
    uint64_t ret = raw % m->buffer_size;
    if (!m->alsa_last_hw_valid) {
        m->alsa_last_hw = ret;
        m->alsa_last_hw_valid = 1;
        return;
    }
    uint64_t delta = (ret >= m->alsa_last_hw) ? (ret - m->alsa_last_hw)
                                              : (m->buffer_size + ret - m->alsa_last_hw);
    m->alsa_hw_ptr += delta;
    m->alsa_last_hw = ret;
}

// A PURE pointer read: the plugin's `pointer` also runs capture_service_tick,
// which the model keeps apart in cap_model_poll_arm. That preserves the ALSA
// rw-loop order the silence tests need: a baseline read (hw_ptr == 0) BEFORE
// the first arming, so armed silence only shows up as a POSITIVE delta. At
// baseline (writer live, occupancy 0) the plugin's service tick is a no-op too.
static uint64_t cap_model_avail(cap_model_t *m, jts_ring_reader_t *r) {
    cap_model_pointer_tick(m, r);
    uint64_t readable =
        (m->alsa_hw_ptr >= m->appl_frames) ? (m->alsa_hw_ptr - m->appl_frames) : 0;
    return (readable <= m->buffer_size) ? readable : m->buffer_size;
}

// A poll tick THEN an avail read: the ALSA rw-loop order while the app waits.
static uint64_t cap_model_poll_then_avail(cap_model_t *m, jts_ring_reader_t *r) {
    cap_model_poll_arm(m, r);
    return cap_model_avail(m, r);
}

// The plugin's capture transfer of ONE period: refill the destage buffer (armed
// silence first, then real data), then the app reads. Returns 1 if a period was
// delivered, 0 if the app must block. Arms first because a service tick
// precedes every transfer.
static int cap_model_read_period(cap_model_t *m, jts_ring_reader_t *r, int16_t *out) {
    cap_model_poll_arm(m, r);
    if (m->destage_frames == 0) {
        if (m->pending_silence_frames >= m->period) {
            // Mirror capture_refill_destage: an armed period MUST be served
            // first.
            memset(out, 0, (size_t)m->period * 2 * sizeof(int16_t));
            m->pending_silence_frames -= m->period;
            m->destage_frames = m->period;
            m->silence_periods++;
        } else {
            jts_ring_slot_read_t got = jts_ring_reader_consume(r, out);
            if (got == JTS_RING_SLOT_FILLED) {
                m->destage_frames = m->period;
            } else {
                return 0;
            }
        }
    }
    m->destage_frames -= m->period;
    m->appl_frames += m->period;
    return 1;
}

static void test_capture_pointer_advances_on_publish(void) {
    char path[256];
    tmp_path(path, sizeof(path), "cap-pointer");
    jts_ring_geometry_t g = proto_geometry();
    g.n_slots = 4;
    jts_ring_writer_t w;
    CHECK(jts_ring_writer_open(path, &g, &w) == 0, "writer open");
    jts_ring_reader_t r;
    CHECK(jts_ring_reader_open(path, &g, &r) == 0, "reader open");
    cap_model_t m = cap_model_new(&g);
    size_t n = jts_ring_samples_per_slot(&w.geometry);
    int16_t *s = calloc(n, sizeof(int16_t));
    int16_t *out = calloc(n, sizeof(int16_t));

    // ALSA seeds last_hw from the first pointer read; hw stays 0.
    (void)cap_model_avail(&m, &r);
    CHECK(cap_model_avail(&m, &r) == 0, "empty ring + live writer: avail 0 (block=pacing)");

    for (int i = 0; i < 3; i++) {
        jts_ring_writer_publish(&w, s);
    }
    uint64_t avail = 0;
    for (int tick = 0; tick < 6; tick++) avail = cap_model_avail(&m, &r); // let the clamp catch up
    CHECK(avail == 3 * (uint64_t)g.period_frames, "avail == 3 periods after 3 publishes");

    for (int i = 0; i < 3; i++) CHECK(cap_model_read_period(&m, &r, out) == 1, "read a period");
    for (int tick = 0; tick < 6; tick++) avail = cap_model_avail(&m, &r);
    CHECK(avail == 0, "avail back to 0 after reading everything");

    free(s);
    free(out);
    jts_ring_reader_close(&r);
    jts_ring_writer_close(&w);
    unlink(path);
}

static void test_capture_alias_writer_burst_gap(void) {
    // The WRITER publishes a full buffer while the app makes no pointer read.
    char path[256];
    tmp_path(path, sizeof(path), "cap-alias-burst");
    jts_ring_geometry_t g = proto_geometry();
    g.n_slots = 4;
    jts_ring_writer_t w;
    CHECK(jts_ring_writer_open(path, &g, &w) == 0, "writer open");
    jts_ring_reader_t r;
    CHECK(jts_ring_reader_open(path, &g, &r) == 0, "reader open");
    cap_model_t m = cap_model_new(&g);
    size_t n = jts_ring_samples_per_slot(&w.geometry);
    int16_t *s = calloc(n, sizeof(int16_t));

    (void)cap_model_avail(&m, &r);
    uint64_t raw_before = m.ptr.last_reported;

    for (uint32_t i = 0; i < g.n_slots; i++) jts_ring_writer_publish(&w, s);
    CHECK(jts_ring_reader_occupancy_slots(&r) == (uint64_t)g.n_slots, "ring full after burst");

    uint64_t honest_unclamped = m.appl_frames + (uint64_t)g.n_slots * g.period_frames;
    CHECK(honest_unclamped - raw_before == m.buffer_size,
          "unclamped capture burst jump is exactly one buffer (alias precondition)");
    CHECK(alsa_delta(raw_before, honest_unclamped, m.buffer_size) == 0,
          "unclamped: full-buffer writer burst aliases to ZERO delta (would wedge)");

    uint64_t avail = 0;
    int saw_open = 0;
    for (int tick = 0; tick < (int)g.n_slots + 2; tick++) {
        uint64_t hw_prev = m.alsa_hw_ptr;
        avail = cap_model_avail(&m, &r);
        CHECK(m.alsa_hw_ptr >= hw_prev, "clamped: capture hw_ptr monotonic across catch-up");
        if (avail > 0) saw_open = 1;
    }
    CHECK(saw_open, "clamped: avail reopens after the writer-burst gap (no alias wedge)");
    CHECK(avail == m.buffer_size, "clamped: full buffer of readable eventually reflected");

    free(s);
    jts_ring_reader_close(&r);
    jts_ring_writer_close(&w);
    unlink(path);
}

static void test_capture_alias_writer_death_flip(void) {
    // fanin restarts while the ring is full of unread slots: the app must keep
    // pulling those real slots, then move to fabricated silence, with avail
    // open the whole time.
    char path[256];
    tmp_path(path, sizeof(path), "cap-alias-death");
    jts_ring_geometry_t g = proto_geometry();
    g.n_slots = 4;
    jts_ring_writer_t w;
    CHECK(jts_ring_writer_open(path, &g, &w) == 0, "writer open");
    jts_ring_reader_t r;
    CHECK(jts_ring_reader_open(path, &g, &r) == 0, "reader open");
    cap_model_t m = cap_model_new(&g);
    size_t n = jts_ring_samples_per_slot(&w.geometry);
    int16_t *s = calloc(n, sizeof(int16_t));
    int16_t *out = calloc(n, sizeof(int16_t));

    (void)cap_model_avail(&m, &r);
    for (uint32_t i = 0; i < g.n_slots; i++) jts_ring_writer_publish(&w, s);
    for (int tick = 0; tick < (int)g.n_slots + 2; tick++) (void)cap_model_avail(&m, &r);

    // The WRITER dies with n_slots real slots still unread.
    jts_ring_header_t *h = (jts_ring_header_t *)w.base;
    atomic_store_explicit(&h->writer_heartbeat_ns, 1, memory_order_relaxed);
    CHECK(!jts_ring_reader_writer_is_live(&r), "writer now dead (stale heartbeat)");

    int silence_seen = 0, real_seen = 0;
    for (int i = 0; i < 3 * (int)g.n_slots; i++) {
        uint64_t before_sil = m.silence_periods;
        CHECK(cap_model_read_period(&m, &r, out) == 1,
              "read a period through writer death (real or fabricated silence)");
        if (m.silence_periods > before_sil) silence_seen = 1;
        else real_seen = 1;
        uint64_t avail = cap_model_poll_then_avail(&m, &r);
        CHECK(avail > 0, "clamped: writer-dead keeps capture avail open (no wedge)");
    }
    CHECK(real_seen, "read the real slots that were in the ring at death");
    CHECK(silence_seen, "transitioned to fabricated silence once the ring drained");

    free(s);
    free(out);
    jts_ring_reader_close(&r);
    jts_ring_writer_close(&w);
    unlink(path);
}

static void test_capture_alias_dead_to_live_recovery(void) {
    // The app free-runs on fabricated silence, then a NEW writer reattaches
    // (epoch++).
    char path[256];
    tmp_path(path, sizeof(path), "cap-alias-recover");
    jts_ring_geometry_t g = proto_geometry();
    g.n_slots = 4;
    jts_ring_writer_t w1;
    CHECK(jts_ring_writer_open(path, &g, &w1) == 0, "writer 1 open");
    jts_ring_reader_t r;
    CHECK(jts_ring_reader_open(path, &g, &r) == 0, "reader open");
    cap_model_t m = cap_model_new(&g);
    size_t n = jts_ring_samples_per_slot(&w1.geometry);
    int16_t *s = calloc(n, sizeof(int16_t));
    int16_t *out = calloc(n, sizeof(int16_t));

    // Closing the writer clears writer_pid, so the reader sees a dead writer
    // through the `pid == 0` branch; test_capture_alias_writer_death_flip
    // covers the heartbeat-age branch.
    jts_ring_writer_close(&w1);
    (void)cap_model_avail(&m, &r);
    uint64_t hw_before = m.alsa_hw_ptr;
    uint64_t prev = m.alsa_hw_ptr;
    int silence_periods = 0;
    for (int i = 0; i < 6; i++) {
        CHECK(cap_model_read_period(&m, &r, out) == 1, "free-run on silence");
        silence_periods++;
        uint64_t avail = cap_model_poll_then_avail(&m, &r);
        CHECK(avail > 0 && avail <= m.buffer_size, "silence free-run: avail open + bounded");
        CHECK(m.alsa_hw_ptr >= prev, "silence free-run: hw_ptr never regresses");
        prev = m.alsa_hw_ptr;
    }
    CHECK(silence_periods == 6, "fabricated silence periods while writer dead");

    jts_ring_writer_t w2;
    CHECK(jts_ring_writer_open(path, &g, &w2) == 0, "writer 2 reattach (epoch++)");
    for (int i = 0; i < 3; i++) {
        mark_slot(s, n, (int16_t)(2000 + i));
        jts_ring_writer_publish(&w2, s);
    }
    CHECK(jts_ring_reader_writer_is_live(&r), "writer live again after reattach");

    int real_periods = 0;
    for (int i = 0; i < 6; i++) {
        uint64_t before_sil = m.silence_periods;
        if (cap_model_read_period(&m, &r, out) == 1) {
            if (m.silence_periods == before_sil) real_periods++;
        }
        CHECK(m.alsa_hw_ptr >= prev, "recovery: hw_ptr monotonic across writer reattach");
        prev = m.alsa_hw_ptr;
        (void)cap_model_avail(&m, &r);
    }
    CHECK(real_periods >= 3, "real audio resumed after writer reattach (no silence)");
    CHECK(m.alsa_hw_ptr > hw_before, "recovery made real forward progress (never wedged)");

    free(s);
    free(out);
    jts_ring_reader_close(&r);
    jts_ring_writer_close(&w2);
    jts_ring_writer_close(&w1);
    unlink(path);
}

static void test_capture_silence_mode_entry_exit(void) {
    char path[256];
    tmp_path(path, sizeof(path), "cap-silence");
    jts_ring_geometry_t g = proto_geometry();
    g.n_slots = 4;
    jts_ring_writer_t w;
    CHECK(jts_ring_writer_open(path, &g, &w) == 0, "writer open");
    jts_ring_reader_t r;
    CHECK(jts_ring_reader_open(path, &g, &r) == 0, "reader open");
    cap_model_t m = cap_model_new(&g);
    size_t n = jts_ring_samples_per_slot(&w.geometry);
    int16_t *s = calloc(n, sizeof(int16_t));
    int16_t *out = calloc(n, sizeof(int16_t));

    CHECK(cap_model_read_period(&m, &r, out) == 0,
          "empty + writer alive: block (no silence), that IS the pacing");
    CHECK(m.silence_periods == 0, "no silence fabricated while writer is alive");

    jts_ring_header_t *h = (jts_ring_header_t *)w.base;
    atomic_store_explicit(&h->writer_heartbeat_ns, 1, memory_order_relaxed);
    CHECK(cap_model_read_period(&m, &r, out) == 1, "writer dead: fabricate a silence period");
    CHECK(m.silence_periods == 1, "one silence period fabricated");
    int all_zero = 1;
    for (size_t i = 0; i < n; i++) if (out[i] != 0) all_zero = 0;
    CHECK(all_zero, "fabricated silence is zeros");

    atomic_store_explicit(&h->writer_heartbeat_ns, jts_ring_monotonic_ns(),
                          memory_order_relaxed);
    mark_slot(s, n, 4242);
    jts_ring_writer_publish(&w, s);
    uint64_t sil_before = m.silence_periods;
    CHECK(cap_model_read_period(&m, &r, out) == 1, "writer back: read a real slot");
    CHECK(m.silence_periods == sil_before, "no new silence fabricated once the writer is back");
    CHECK(memcmp(out, s, n * sizeof(int16_t)) == 0, "real audio resumes seamlessly");

    free(s);
    free(out);
    jts_ring_reader_close(&r);
    jts_ring_writer_close(&w);
    unlink(path);
}

// capture_service_tick's arm predicate on a clock the test drives.
static int cap_pacing_arm_tick(uint64_t now, uint64_t period_ns,
                               int writer_dead, int ring_empty,
                               uint64_t *pending, uint64_t *last_silence_ns,
                               uint32_t period_frames) {
    if (writer_dead && ring_empty && *pending < (uint64_t)period_frames) {
        if (*last_silence_ns == 0 || now - *last_silence_ns >= period_ns) {
            *pending = (uint64_t)period_frames;
            *last_silence_ns = now;
            return 1;
        }
    }
    return 0;
}

static void test_capture_silence_pacing_never_faster_than_realtime(void) {
    // The arm step's two rules: pending silence never exceeds one period, and
    // over any window silence is never armed FASTER than realtime, which would
    // consume a returning writer's audio as silence. Slow is fine.
    const uint32_t period_frames = 128;
    const uint64_t period_ns = (uint64_t)period_frames * 1000000000ull / 48000; // 2666666 ns
    const uint64_t tick_ns = period_ns / 4; // the plugin's arm_timer cadence
    uint64_t pending = 0;
    uint64_t last_silence_ns = 0;

    // Consume the armed period on the tick AFTER it is armed, as the transfer
    // does.
    const int ticks = 4000; // 4000 * tick_ns ~= 2.667 s of simulated time
    uint64_t window_ns = 0;
    int arms = 0;
    for (int t = 0; t < ticks; t++) {
        uint64_t now = (uint64_t)t * tick_ns;
        window_ns = now;
        arms += cap_pacing_arm_tick(now, period_ns, /*writer_dead=*/1,
                                    /*ring_empty=*/1, &pending, &last_silence_ns,
                                    period_frames);
        CHECK(pending <= (uint64_t)period_frames, "pending silence bounded to <= one period");
        if (pending >= (uint64_t)period_frames) pending -= (uint64_t)period_frames;
    }
    // + 1 for the immediate first arm.
    uint64_t realtime_periods = window_ns / period_ns + 1;
    CHECK((uint64_t)arms <= realtime_periods,
          "silence armed no FASTER than realtime (safe direction; slow is fine)");
    CHECK((uint64_t)arms >= realtime_periods / 2,
          "silence pacing actually advances (not wedged)");
}

static void test_capture_armed_silence_commitment_no_phantom_avail(void) {
    // A refill that DISCARDS an armed period when the writer's first slot races
    // in leaves hw_ptr one period ahead of anything it can serve: PERMANENT
    // phantom avail, and a hot 0-frame-transfer spin on camilla's SCHED_FIFO
    // capture thread (see capture_refill_destage).
    char path[256];
    tmp_path(path, sizeof(path), "cap-armed-commitment");
    jts_ring_geometry_t g = proto_geometry();
    g.n_slots = 4;
    jts_ring_writer_t w;
    CHECK(jts_ring_writer_open(path, &g, &w) == 0, "writer open");
    jts_ring_reader_t r;
    CHECK(jts_ring_reader_open(path, &g, &r) == 0, "reader open");
    cap_model_t m = cap_model_new(&g);
    size_t n = jts_ring_samples_per_slot(&w.geometry);
    int16_t *s = calloc(n, sizeof(int16_t));
    int16_t *out = calloc(n, sizeof(int16_t));
    jts_ring_header_t *h = (jts_ring_header_t *)w.base;

    // ALSA's first read establishes last_hw.
    (void)cap_model_avail(&m, &r);

    // 1. Writer DIES with an empty ring: a service tick ARMS one period and the
    //    pointer REPORTS it, not yet consumed.
    atomic_store_explicit(&h->writer_heartbeat_ns, 1, memory_order_relaxed);
    uint64_t avail = cap_model_poll_then_avail(&m, &r);
    CHECK(m.pending_silence_frames == g.period_frames, "silence armed while writer dead");
    CHECK(avail == g.period_frames, "armed period REPORTED readable (hw advanced)");
    CHECK(m.silence_periods == 0, "armed but not yet consumed");

    // 2. Writer RETURNS and PUBLISHES a real slot BEFORE the armed silence is
    //    consumed.
    atomic_store_explicit(&h->writer_heartbeat_ns, jts_ring_monotonic_ns(),
                          memory_order_relaxed);
    mark_slot(s, n, 1717);
    CHECK(jts_ring_writer_publish(&w, s) == JTS_RING_PUBLISH_OK, "writer publishes a real slot");

    CHECK(cap_model_read_period(&m, &r, out) == 1, "read the committed silence period");
    CHECK(m.silence_periods == 1, "the armed period was SERVED, not discarded");
    int all_zero = 1;
    for (size_t i = 0; i < n; i++) if (out[i] != 0) all_zero = 0;
    CHECK(all_zero, "committed period is zeros");
    CHECK(m.pending_silence_frames == 0, "commitment consumed");

    CHECK(cap_model_read_period(&m, &r, out) == 1, "read the real slot");
    CHECK(memcmp(out, s, n * sizeof(int16_t)) == 0, "real audio intact after the boundary");

    // Everything reported was delivered, so avail must return to EXACTLY 0 and
    // stay there. Under a discard it stays pinned at period_frames while
    // read_period returns 0.
    for (int tick = 0; tick < 6; tick++) avail = cap_model_poll_then_avail(&m, &r);
    CHECK(avail == 0, "books exact after the boundary: avail 0, no phantom debt");
    CHECK(cap_model_read_period(&m, &r, out) == 0,
          "empty + writer alive: BLOCK (pacing) — no spurious silence spliced in");
    CHECK(m.silence_periods == 1, "no fabricated silence in steady-state live audio");

    free(s);
    free(out);
    jts_ring_reader_close(&r);
    jts_ring_writer_close(&w);
    unlink(path);
}

static void test_capture_avail_implies_deliverable(void) {
    // Whenever the reported avail is > 0, the transfer path MUST be able to
    // deliver at least one period: alsa-lib's rw loop only poll-waits at avail
    // == 0, so any other state is a spin.
    char path[256];
    tmp_path(path, sizeof(path), "cap-avail-deliverable");
    jts_ring_geometry_t g = proto_geometry();
    g.n_slots = 4;
    jts_ring_writer_t w;
    CHECK(jts_ring_writer_open(path, &g, &w) == 0, "writer open");
    jts_ring_reader_t r;
    CHECK(jts_ring_reader_open(path, &g, &r) == 0, "reader open");
    cap_model_t m = cap_model_new(&g);
    size_t n = jts_ring_samples_per_slot(&w.geometry);
    int16_t *s = calloc(n, sizeof(int16_t));
    int16_t *out = calloc(n, sizeof(int16_t));
    jts_ring_header_t *h = (jts_ring_header_t *)w.base;
    (void)cap_model_avail(&m, &r);

    for (int step = 0; step < 24; step++) {
        switch (step) {
            case 0: case 1: case 2:
                jts_ring_writer_publish(&w, s);
                break;
            case 5: // writer dies mid-drain (slots may remain)
                atomic_store_explicit(&h->writer_heartbeat_ns, 1, memory_order_relaxed);
                break;
            case 14: // writer returns AND publishes into the armed window
                atomic_store_explicit(&h->writer_heartbeat_ns, jts_ring_monotonic_ns(),
                                      memory_order_relaxed);
                jts_ring_writer_publish(&w, s);
                break;
            case 18: case 19:
                jts_ring_writer_publish(&w, s); // live steady state again
                break;
            default:
                break;
        }
        uint64_t avail = cap_model_poll_then_avail(&m, &r);
        if (avail > 0) {
            CHECK(cap_model_read_period(&m, &r, out) == 1,
                  "avail > 0 implies a period is deliverable (no poll-less spin state)");
        } else {
            // alsa-lib poll-waits here, so an armed period must not be hidden.
            CHECK(m.pending_silence_frames == 0,
                  "avail == 0 implies no invisible armed commitment");
        }
    }

    free(s);
    free(out);
    jts_ring_reader_close(&r);
    jts_ring_writer_close(&w);
    unlink(path);
}

static void test_capture_occupancy_clamp_prevents_phantom_avail(void) {
    // An out-of-range occupancy (a wedged reader whose heartbeat staled while
    // the writer free-ran) must be REPORTED as 0 readable and must SELF-HEAL on
    // the per-wake service tick: at avail 0 alsa-lib never calls transfer, so a
    // resync living only in consume leaves the reader silent for good.
    CHECK(jts_ring_capture_occupancy_bounded(0, 4) == 0, "bounded: 0 -> 0");
    CHECK(jts_ring_capture_occupancy_bounded(4, 4) == 4, "bounded: n_slots passes");
    CHECK(jts_ring_capture_occupancy_bounded(5, 4) == 0, "bounded: n_slots+1 -> 0 (resync outcome)");
    CHECK(jts_ring_capture_occupancy_bounded(UINT64_MAX, 4) == 0, "bounded: underflow garbage -> 0");

    char path[256];
    tmp_path(path, sizeof(path), "cap-occ-clamp");
    jts_ring_geometry_t g = proto_geometry();
    g.n_slots = 4;
    jts_ring_writer_t w;
    CHECK(jts_ring_writer_open(path, &g, &w) == 0, "writer open");
    jts_ring_reader_t r;
    CHECK(jts_ring_reader_open(path, &g, &r) == 0, "reader open");
    cap_model_t m = cap_model_new(&g);
    size_t n = jts_ring_samples_per_slot(&w.geometry);
    int16_t *s = calloc(n, sizeof(int16_t));
    int16_t *out = calloc(n, sizeof(int16_t));
    jts_ring_header_t *h = (jts_ring_header_t *)w.base;
    (void)cap_model_avail(&m, &r);

    // Wedge the reader (stale heartbeat, local read_seq frozen at 0) and let
    // the writer free-run: the header read_seq advances but the reader's LOCAL
    // mirror does not. The writer STAYS ALIVE.
    atomic_store_explicit(&h->reader_heartbeat_ns, 1, memory_order_relaxed);
    for (uint32_t i = 0; i < g.n_slots + 3; i++) jts_ring_writer_publish(&w, s);
    CHECK(jts_ring_reader_occupancy_slots(&r) > (uint64_t)g.n_slots,
          "precondition: raw local occupancy out of range");

    uint64_t avail = cap_model_poll_then_avail(&m, &r);
    CHECK(avail == 0, "out-of-range occupancy reports 0 readable (no phantom avail)");
    CHECK(r.reader_resyncs == 1, "the per-wake service tick self-healed via resync");
    CHECK(jts_ring_reader_occupancy_slots(&r) == 0, "local read_seq caught up to the tip");

    jts_ring_writer_publish(&w, s);
    for (int tick = 0; tick < 3; tick++) avail = cap_model_poll_then_avail(&m, &r);
    CHECK(avail == g.period_frames, "post-resync: honest readable resumes");
    CHECK(cap_model_read_period(&m, &r, out) == 1, "post-resync: delivery resumes");
    CHECK(r.reader_resyncs == 1, "no repeated resync once healed (not a resync loop)");

    free(s);
    free(out);
    jts_ring_reader_close(&r);
    jts_ring_writer_close(&w);
    unlink(path);
}

static void test_capture_destage_partial_reads(void) {
    // The app reads FEWER frames than a slot at a time. cap_model reads whole
    // periods, so this drives the real reader plus a hand destage with
    // jts_ring_capture_transfer's copy arithmetic.
    char path[256];
    tmp_path(path, sizeof(path), "cap-partial");
    jts_ring_geometry_t g = proto_geometry();
    g.period_frames = 128;
    g.n_slots = 4;
    jts_ring_writer_t w;
    CHECK(jts_ring_writer_open(path, &g, &w) == 0, "writer open");
    jts_ring_reader_t r;
    CHECK(jts_ring_reader_open(path, &g, &r) == 0, "reader open");
    size_t spp = jts_ring_samples_per_slot(&w.geometry); // 128 * 2 = 256
    int16_t *s = calloc(spp, sizeof(int16_t));
    for (size_t f = 0; f < g.period_frames; f++) {
        s[f * 2 + 0] = (int16_t)(f + 1);       // L
        s[f * 2 + 1] = (int16_t)(-(int)(f + 1)); // R
    }
    CHECK(jts_ring_writer_publish(&w, s) == JTS_RING_PUBLISH_OK, "publish one slot");

    // 30-frame chunks: 128 = 30*4 + 8.
    int16_t *destage = calloc(spp, sizeof(int16_t));
    CHECK(jts_ring_reader_consume(&r, destage) == JTS_RING_SLOT_FILLED, "destage the slot");
    size_t remaining = g.period_frames; // frames unread in destage
    size_t total_read = 0;
    int16_t *appbuf = calloc(g.period_frames * 2, sizeof(int16_t));
    while (remaining > 0) {
        size_t chunk = remaining < 30 ? remaining : 30;
        size_t origin = g.period_frames - remaining; // frames already read
        memcpy(appbuf + total_read * 2, destage + origin * 2, chunk * 2 * sizeof(int16_t));
        remaining -= chunk;
        total_read += chunk;
    }
    CHECK(total_read == g.period_frames, "read the whole slot in sub-slot chunks");
    CHECK(memcmp(appbuf, s, spp * sizeof(int16_t)) == 0,
          "sub-slot destage preserved every frame in order (no boundary bug)");

    free(s);
    free(destage);
    free(appbuf);
    jts_ring_reader_close(&r);
    jts_ring_writer_close(&w);
    unlink(path);
}


// PACING GOVERNOR (jts_ring_pace_apply, PLAYBACK only). The hardware numbers
// these tests stand in for are in jts_ring_shm.h and ADR-0261.

// The geometry of the PCMs that declare pace_nominal (the grouping and
// dac-content rings).
#define PACE_PERIOD 128u
#define PACE_BUFFER (16ull * PACE_PERIOD) /* n_slots 16 */
#define PACE_RATE 48000u
#define PACE_NS_PER_S 1000000000ull
// JTS_RING_PACE_TOKENS_PER_FRAME, longhand: the bounds below must FAIL when the
// constant they bound moves.
#define PACE_TOKENS_PER_FRAME 1024ull
#define PACE_BUCKET_CAP (PACE_BUFFER * PACE_TOKENS_PER_FRAME)
// Demand no refill can cover, so `honest` is never the binding term.
#define PACE_GREEDY 1000000000000ull

// One playback `pointer` call. occupancy and stage are 0, so honest ==
// appl_frames: a direct knob on the governor.
static uint64_t pace_report_rl(jts_ring_pointer_state_t *st, uint64_t honest,
                               uint64_t buffer, uint32_t period, int pace_nominal,
                               uint64_t now_ns, int reader_live) {
    jts_ring_pointer_inputs_t in = {
        .appl_frames = honest,
        .occupancy_slots = 0,
        .stage_frames = 0,
        .period_frames = period,
        .buffer_size = buffer,
        .reader_live = reader_live,
        .pace_nominal = pace_nominal,
        .now_ns = now_ns,
        .rate = PACE_RATE,
    };
    return jts_ring_pointer_report(st, &in);
}

static uint64_t pace_report(jts_ring_pointer_state_t *st, uint64_t honest,
                            uint64_t buffer, uint32_t period, int pace_nominal,
                            uint64_t now_ns) {
    return pace_report_rl(st, honest, buffer, period, pace_nominal, now_ns, 0);
}

// Anchored at t=1 ns (jts_ring_pace_arm's forced-nonzero floor), so a test's
// first call has a well-defined dt.
static jts_ring_pointer_state_t pace_state_started(void) {
    jts_ring_pointer_state_t st;
    memset(&st, 0, sizeof(st));
    jts_ring_pace_arm(&st, 1, 1, 1, PACE_BUFFER);
    return st;
}

// FROZEN copy of the ungoverned reported-position clamp. It deliberately does
// NOT call the header, which would make the comparison a tautology; never
// "share" it.
static uint64_t legacy_clamp(jts_ring_pointer_state_t *st, uint64_t honest,
                             uint64_t buffer_size, uint32_t period_frames) {
    uint64_t last = st->last_reported;
    uint64_t reported;
    if (honest <= last) {
        reported = last;
    } else {
        uint64_t advance = honest - last;
        uint64_t max_advance = (buffer_size > (uint64_t)period_frames)
                                   ? (buffer_size - (uint64_t)period_frames)
                                   : 0;
        if (advance > max_advance) advance = max_advance;
        reported = last + advance;
    }
    st->last_reported = reported;
    return reported;
}

static uint64_t pace_lcg(uint64_t *s) {
    *s = *s * 6364136223846793005ull + 1442695040888963407ull;
    return *s >> 11;
}

// Nominal frames plus the headroom, longhand, so a widened
// JTS_RING_PACE_HEADROOM_PPM fails the bounds below.
static uint64_t pace_expected_frames(uint64_t seconds) {
    uint64_t base = seconds * PACE_RATE;
    return base + (base * 2500ull) / 1000000ull;
}

typedef enum {
    PACE_DEMAND_CONST = 0, // a fixed `honest`
    PACE_DEMAND_NOMINAL,   // one period per period of wall clock: a DAC-paced app
    PACE_DEMAND_DRIFT,     // nominal plus this fleet's measured 667 ppm crystal error
    PACE_DEMAND_RANDOM,    // an LCG sweep: honest collapses and regrows
} pace_demand_t;

#define PACE_CK_INERT     0x01u // report matches legacy_clamp
#define PACE_CK_HONEST    0x02u // ...and the honest value itself
#define PACE_CK_QUANTIZED 0x04u // a binding grant lands on a period multiple
#define PACE_CK_REWIND    0x08u // step the clock BACKWARD every 37th call
#define PACE_CK_FLIP      0x10u // flip pace_nominal under the state
#define PACE_CK_PAIR      0x20u // bound_ns must agree with the previous row's

typedef struct {
    const char *name;
    pace_demand_t demand;
    uint64_t honest;    // PACE_DEMAND_CONST only
    uint64_t calls;
    uint64_t step_ns;
    unsigned spins;     // calls per step; >1 shows a per-CALL leak as frames
    uint64_t from_call; // first step of the measured window
    unsigned checks;
    uint64_t frames_lo, frames_hi; // the window's reported advance
    uint64_t bound_lo, bound_hi;   // pace_bound_ns after the run
    uint64_t stall_frames;         // then a clock gap this wide and ONE more call
    uint64_t stall_lo, stall_hi;   // that call's advance
} pace_case_t;

// The sustained row's 9 s window must be HEADROOM-dominated: two periods of
// grant quantization is 592 ppm against 2500 ppm.
_Static_assert(2ull * PACE_PERIOD * 1000000ull / (9ull * PACE_RATE) <
                   JTS_RING_PACE_HEADROOM_PPM,
               "the sustained-rate window must stay headroom-dominated");

static void test_pace_refill_is_exact_and_grants_track_the_clock(void) {
    // A raw clock stuck at a constant WEDGES the bucket: every dt is 0 and
    // nothing refills. (That the clock is CLOCK_MONOTONIC_RAW is a choice a
    // host test cannot observe.)
    uint64_t first = jts_ring_monotonic_raw_ns();
    CHECK(first > 0, "raw monotonic clock is nonzero");
    uint64_t later = first;
    for (int i = 0; i < 1000000 && later == first; i++) later = jts_ring_monotonic_raw_ns();
    CHECK(later > first, "raw monotonic clock advances");

    // REFILL, exact over the whole u64 nanosecond range: a naive
    // `elapsed_ns * rate / 1e9` wraps past 4.4 days and silently zeroes a
    // refill.
    const uint64_t tpf = PACE_TOKENS_PER_FRAME;
    const struct { uint64_t elapsed_ns, frames; const char *what; } refills[] = {
        {0, 0, "zero elapsed, zero tokens"},
        {PACE_NS_PER_S, 48000ull, "one second == 48000 frames + 2500 ppm, in tokens"},
        // 5 days: the first round number PAST the naive form's overflow point.
        {432000ull * PACE_NS_PER_S, 20736000000ull, "5 days is still exact"},
        {15552000ull * PACE_NS_PER_S, 746496000000ull, "180 days is still exact"},
    };
    for (size_t i = 0; i < sizeof(refills) / sizeof(refills[0]); i++) {
        uint64_t want = refills[i].frames * tpf + (refills[i].frames * tpf) / 400ull;
        CHECK(jts_ring_pace_refill_tokens(refills[i].elapsed_ns, PACE_RATE) == want,
              refills[i].what);
    }
    // Sub-frame resolution: one poll period refills MORE than the whole frames
    // it contains.
    CHECK(jts_ring_pace_refill_tokens(2666666ull, PACE_RATE) > (uint64_t)PACE_PERIOD * tpf,
          "one period of elapsed refills more than one period of frames");
    CHECK(jts_ring_pace_refill_tokens(PACE_NS_PER_S, 0) == 0, "rate 0 answers 0");

    // A wrap anywhere in the range shows up here as a value that went DOWN.
    const uint64_t marks[] = {
        PACE_NS_PER_S,
        380000000000000ull,          // 4.4 days: the naive wrap point
        432000ull * PACE_NS_PER_S,   // 5 days
        15552000ull * PACE_NS_PER_S, // 180 days
        31536000ull * PACE_NS_PER_S, // 1 year
        UINT64_MAX,
    };
    uint64_t prev_tokens = 0;
    for (size_t i = 0; i < sizeof(marks) / sizeof(marks[0]); i++) {
        uint64_t f = jts_ring_pace_refill_tokens(marks[i], PACE_RATE);
        CHECK(f > prev_tokens, "refill tokens strictly increase with elapsed (no wrap)");
        prev_tokens = f;
    }
    CHECK(jts_ring_pace_refill_tokens(UINT64_MAX, PACE_RATE) < UINT64_MAX / 16ull,
          "even the u64 elapsed ceiling keeps the 20x margin the proof claims");

    // GRANTS. Bounds are longhand frame arithmetic so a widened constant fails
    // here.
    const uint64_t period_ns = (uint64_t)PACE_PERIOD * PACE_NS_PER_S / PACE_RATE;
    const uint64_t drift_frames =
        20000ull * PACE_PERIOD + (20000ull * PACE_PERIOD * 667ull) / 1000000ull;
    const uint64_t nominal_9s = 9ull * PACE_RATE;
    const uint64_t burst = PACE_BUFFER + PACE_PERIOD; // standing bucket + quantization
    const uint64_t window_10s = 10ull * PACE_NS_PER_S;
    const pace_case_t cases[] = {
        // The bucket is refilled 1 ms per call: the report tracks the refill,
        // and still gets the WHOLE refill.
        {.name = "a greedy app is held to the refill rate, not its demand",
         .demand = PACE_DEMAND_CONST, .honest = PACE_GREEDY,
         .calls = 1000, .step_ns = 1000000ull, .spins = 4,
         .frames_lo = pace_expected_frames(1) - burst,
         .frames_hi = pace_expected_frames(1) + burst,
         .bound_lo = 1, .bound_hi = PACE_NS_PER_S},
        // A DAC-clocked reader already holds the writer at nominal.
        {.name = "the governor is inert while the device binds first",
         .demand = PACE_DEMAND_NOMINAL,
         .calls = 500, .step_ns = period_ns, .spins = 1,
         .checks = PACE_CK_INERT | PACE_CK_HONEST,
         .frames_lo = 500ull * PACE_PERIOD, .frames_hi = 500ull * PACE_PERIOD,
         .bound_lo = 0, .bound_hi = 0},
        // Headroom sized off a crystal's +-100 ppm datasheet line would bind
        // here.
        {.name = "a 667 ppm fast device — this fleet's measured drift — never binds",
         .demand = PACE_DEMAND_DRIFT,
         .calls = 20000, .step_ns = period_ns, .spins = 1,
         .checks = PACE_CK_HONEST,
         .frames_lo = drift_frames, .frames_hi = drift_frames,
         .bound_lo = 0, .bound_hi = 0},
        // `want` is a STANDING backlog re-presented every call, so a
        // frames-withheld sum would grow with the poll rate. Same 10 simulated
        // seconds of solid binding at two call rates two orders apart.
        {.name = "bound time reads the wall-clock window at the poll cadence",
         .demand = PACE_DEMAND_CONST, .honest = PACE_GREEDY,
         .calls = 10ull * 375, .step_ns = PACE_NS_PER_S / 375, .spins = 1,
         .frames_hi = UINT64_MAX,
         .bound_lo = window_10s - PACE_NS_PER_S / 375, .bound_hi = window_10s},
        {.name = "bound time reads the same window when a spinner drives it",
         .demand = PACE_DEMAND_CONST, .honest = PACE_GREEDY,
         .calls = 10ull * 50000, .step_ns = PACE_NS_PER_S / 50000, .spins = 1,
         .checks = PACE_CK_PAIR, .frames_hi = UINT64_MAX,
         .bound_lo = window_10s - PACE_NS_PER_S / 50000, .bound_hi = window_10s},
        // Between two INTERIOR marks, so the startup burst is outside the
        // window:
        //   observed <= nominal*T*(1 + headroom) + 2*period_frames
        // Over 9 s that is 2500 + 592 = 3092 ppm.
        {.name = "sustained rate stays within nominal plus the derived headroom",
         .demand = PACE_DEMAND_CONST, .honest = PACE_GREEDY,
         .calls = 10000, .step_ns = 1000000ull, .spins = 4, .from_call = 1000,
         .frames_lo = nominal_9s - 2ull * PACE_PERIOD,
         .frames_hi = nominal_9s + (nominal_9s * 2500ull) / 1000000ull + 2ull * PACE_PERIOD,
         .bound_lo = 1, .bound_hi = window_10s},
        // A PARTIAL grant is floored to a period multiple. The 1 ms step is 48
        // frames, deliberately NOT a period multiple.
        {.name = "a binding bucket reports whole periods only",
         .demand = PACE_DEMAND_CONST, .honest = PACE_GREEDY,
         .calls = 500, .step_ns = 1000000ull, .spins = 1,
         .checks = PACE_CK_QUANTIZED, .frames_hi = UINT64_MAX,
         .bound_lo = 1, .bound_hi = PACE_NS_PER_S},
        // One second of refill, then a 7-frame advance is reported as 7.
        {.name = "an unbound grant is exact, not period-floored",
         .demand = PACE_DEMAND_CONST, .honest = 7,
         .calls = 1, .step_ns = PACE_NS_PER_S, .spins = 1,
         .frames_lo = 7, .frames_hi = 7, .bound_lo = 0, .bound_hi = 0},
        // 1024 frames is under one buffer (2048) and under the alias clamp's
        // per-call cap (buffer - period = 1920), so this measures the bucket.
        {.name = "a sub-buffer stall is caught up in ONE call, not rationed",
         .demand = PACE_DEMAND_CONST, .honest = PACE_GREEDY,
         .calls = 100, .step_ns = 1000000ull, .spins = 1,
         .frames_hi = UINT64_MAX, .bound_lo = 1, .bound_hi = PACE_NS_PER_S,
         .stall_frames = 1024,
         .stall_lo = 1024 - PACE_PERIOD, .stall_hi = 1024 + PACE_PERIOD},
        // honest collapsing (a reader dying mid-play), the bucket binding and
        // releasing, the governor switched under it, and a clock that goes
        // BACKWARD.
        {.name = "the report survives arbitrary mode and clock changes",
         .demand = PACE_DEMAND_RANDOM,
         .calls = 2000, .step_ns = 500000ull, .spins = 1,
         .checks = PACE_CK_REWIND | PACE_CK_FLIP,
         .frames_hi = UINT64_MAX, .bound_hi = UINT64_MAX},
    };

    uint64_t prev_bound = 0;
    for (size_t i = 0; i < sizeof(cases) / sizeof(cases[0]); i++) {
        const pace_case_t *c = &cases[i];
        jts_ring_pointer_state_t st = pace_state_started();
        jts_ring_pointer_state_t ref;
        memset(&ref, 0, sizeof(ref));
        uint64_t seed = 0x5eed1234u, now = 1, prev = 0, mark = 0, got = 0;
        for (uint64_t call = 1; call <= c->calls; call++) {
            now += c->step_ns;
            if ((c->checks & PACE_CK_REWIND) && call % 37 == 0 && now > 20 * c->step_ns)
                now -= 10 * c->step_ns;
            int governed = (c->checks & PACE_CK_FLIP) ? ((call % 3) != 0) : 1;
            uint64_t honest = c->honest;
            if (c->demand == PACE_DEMAND_NOMINAL) {
                honest = call * PACE_PERIOD;
            } else if (c->demand == PACE_DEMAND_DRIFT) {
                honest = call * PACE_PERIOD + (call * PACE_PERIOD * 667ull) / 1000000ull;
            } else if (c->demand == PACE_DEMAND_RANDOM) {
                honest = pace_lcg(&seed) % (8ull * PACE_BUFFER);
            }
            for (unsigned spin = 0; spin < c->spins; spin++)
                got = pace_report(&st, honest, PACE_BUFFER, PACE_PERIOD, governed, now);
            if (c->checks & PACE_CK_INERT) {
                uint64_t want = legacy_clamp(&ref, honest, PACE_BUFFER, PACE_PERIOD);
                CHECK(got == want && st.last_reported == ref.last_reported,
                      "an inert governor matches the pre-governor core, carried state included");
            }
            if (c->checks & PACE_CK_HONEST) CHECK(got == honest, "and reports honestly");
            if (c->checks & PACE_CK_QUANTIZED)
                CHECK(got % PACE_PERIOD == 0, "a binding bucket reports whole periods only");
            CHECK(got >= prev, "the reported position is non-decreasing");
            CHECK(st.pace_tokens <= PACE_BUCKET_CAP,
                  "the bucket never holds more than one buffer");
            prev = got;
            if (call == c->from_call) mark = got;
        }
        CHECK(got - mark >= c->frames_lo && got - mark <= c->frames_hi, c->name);
        CHECK(st.pace_bound_ns >= c->bound_lo && st.pace_bound_ns <= c->bound_hi,
              "bound time matches the window the scenario was bound for");
        if (c->checks & PACE_CK_PAIR) {
            uint64_t hi = prev_bound > st.pace_bound_ns ? prev_bound : st.pace_bound_ns;
            uint64_t lo = prev_bound > st.pace_bound_ns ? st.pace_bound_ns : prev_bound;
            CHECK(hi - lo < PACE_NS_PER_S / 100,
                  "the two call rates agree — bound time is not O(call rate)");
        }
        prev_bound = st.pace_bound_ns;
        if (c->stall_frames) {
            now += c->stall_frames * PACE_NS_PER_S / PACE_RATE;
            uint64_t after = pace_report(&st, c->honest, PACE_BUFFER, PACE_PERIOD, 1, now);
            CHECK(after - got >= c->stall_lo && after - got <= c->stall_hi,
                  "the stall's frames land in the one call after it");
        }
    }
}

static void test_pace_reader_reattach_reseeds_the_prefill_and_flapping_stays_bounded(void) {
    // The device was re-prepared, so it gets its prefill again. Without the
    // re-seed, recovery after a stall is rationed at the ceiling.
    jts_ring_pointer_state_t st = pace_state_started();
    uint64_t now = 1;
    for (uint64_t ms = 1; ms <= 200; ms++) {
        now = 1 + ms * 1000000ull;
        pace_report_rl(&st, PACE_GREEDY, PACE_BUFFER, PACE_PERIOD, 1, now, 0);
    }
    CHECK(st.pace_tokens < PACE_BUCKET_CAP, "the stall left the bucket drained");
    uint64_t before = st.last_reported;
    now += 1000; // essentially no time passes: only a re-seed can pay for this
    pace_report_rl(&st, PACE_GREEDY, PACE_BUFFER, PACE_PERIOD, 1, now, 1);
    CHECK(st.last_reported - before == PACE_BUFFER - PACE_PERIOD,
          "reattach catch-up lands in one call, not rationed at the ceiling");

    // EDGE-only: a flap adds at most one buffer per transition (N buffers over
    // N*2 s is 1024 f/s against 48000). A re-seed on every live call would
    // grant a buffer live_calls times per transition.
    jts_ring_pointer_state_t flap = pace_state_started();
    const uint64_t transitions = 30, dead_calls = 100, live_calls = 50;
    const uint64_t cycle_ns = 2 * PACE_NS_PER_S; // the liveness floor
    now = 1;
    for (uint64_t i = 0; i < transitions; i++) {
        for (uint64_t k = 0; k < dead_calls + live_calls; k++) {
            now += cycle_ns / (dead_calls + live_calls);
            pace_report_rl(&flap, PACE_GREEDY, PACE_BUFFER, PACE_PERIOD, 1, now,
                           k >= dead_calls);
        }
    }
    CHECK(flap.last_reported - pace_expected_frames(transitions * 2) <=
              transitions * (PACE_BUFFER + PACE_PERIOD),
          "flapping adds at most one buffer per transition, never one per call");
}

static void test_pace_burst_is_capped_at_one_buffer_however_long_the_idle(void) {
    // Driven as a real app catches up: ONE PERIOD PER CALL with the clock
    // FROZEN. A single enormous jump would measure the alias clamp (buffer -
    // period per call) and drain the bucket in that call, so an UNCAPPED bucket
    // would look capped.
    const uint64_t idles_s[] = {1, 10, 60, 600};
    for (size_t i = 0; i < sizeof(idles_s) / sizeof(idles_s[0]); i++) {
        jts_ring_pointer_state_t st = pace_state_started();
        uint64_t now = 1 + 1000000ull;
        pace_report(&st, 0, PACE_BUFFER, PACE_PERIOD, 1, now);
        uint64_t before = st.last_reported;
        now += idles_s[i] * PACE_NS_PER_S;
        uint64_t honest = before;
        for (int spin = 0; spin < 200; spin++) {
            honest += PACE_PERIOD;
            pace_report(&st, honest, PACE_BUFFER, PACE_PERIOD, 1, now);
        }
        CHECK(st.last_reported - before <= PACE_BUFFER,
              "any idle, then a burst of wakes at one instant: at most one buffer");
        CHECK(st.pace_tokens <= PACE_BUCKET_CAP, "and the bucket itself stays capped");
    }
}

static void test_pace_prepare_and_start_anchor_a_governed_playback_pcm(void) {
    // `start` is shared by both directions and by every ungoverned PCM, so the
    // gate lives inside jts_ring_pace_arm.
    const struct { int governed, playback, anchors; } arm_cases[] = {
        {1, 1, 1}, // a governed ring's playback direction
        {1, 0, 0}, // same PCM, capture direction
        {0, 1, 0}, // an ungoverned ring's playback
        {0, 0, 0}, // an ungoverned ring's capture
    };
    for (size_t i = 0; i < sizeof(arm_cases) / sizeof(arm_cases[0]); i++) {
        jts_ring_pointer_state_t st;
        memset(&st, 0, sizeof(st));
        jts_ring_pace_arm(&st, arm_cases[i].governed, arm_cases[i].playback,
                          7 * PACE_NS_PER_S, PACE_BUFFER);
        if (arm_cases[i].anchors) {
            CHECK(st.pace_last_ns == 7 * PACE_NS_PER_S && st.pace_tokens == PACE_BUCKET_CAP,
                  "governed playback anchors at now, seeded FULL with one buffer of prefill");
        } else {
            CHECK(st.pace_last_ns == 0 && st.pace_tokens == 0,
                  "an ungoverned or capture stream leaves the bucket untouched");
        }
    }
    jts_ring_pointer_state_t zero_st;
    memset(&zero_st, 0, sizeof(zero_st));
    jts_ring_pace_arm(&zero_st, 1, 1, 0, PACE_BUFFER);
    CHECK(zero_st.pace_last_ns != 0, "arming forces a nonzero anchor");

    // NEVER ANCHORED: no binding on a garbage dt measured from zero.
    jts_ring_pointer_state_t st, ref;
    memset(&st, 0, sizeof(st));
    memset(&ref, 0, sizeof(ref));
    for (int tick = 0; tick < 8; tick++) {
        uint64_t got = pace_report(&st, PACE_GREEDY, PACE_BUFFER, PACE_PERIOD, 1,
                                   (uint64_t)(tick + 1) * PACE_NS_PER_S);
        uint64_t want = legacy_clamp(&ref, PACE_GREEDY, PACE_BUFFER, PACE_PERIOD);
        CHECK(got == want, "an UNARMED stream is ungoverned — the hole prepare-arming closes");
    }
    CHECK(st.pace_bound_ns == 0, "an unarmed governor accrues no bound time");

    // ARMED: 100 ms of refill grants several whole periods; one millisecond
    // buys 48 frames, under a period, and would grant nothing.
    jts_ring_pointer_state_reset(&st);
    jts_ring_pace_arm(&st, 1, 1, 5 * PACE_NS_PER_S, PACE_BUFFER);
    uint64_t got = pace_report(&st, PACE_GREEDY, PACE_BUFFER, PACE_PERIOD, 1,
                               5 * PACE_NS_PER_S + 100000000ull);
    CHECK(got > 0 && got < PACE_GREEDY,
          "an armed governor binds a greedy app and still grants what the refill paid for");
    CHECK(st.pace_bound_ns > 0, "and accrues bound time");
    // A token surplus too, so a reset that skipped `pace_tokens` alone is
    // caught.
    pace_report(&st, st.last_reported, PACE_BUFFER, PACE_PERIOD, 1, 7 * PACE_NS_PER_S);
    CHECK(st.pace_last_ns != 0 && st.pace_bound_ns != 0 && st.last_reported != 0 &&
              st.pace_tokens != 0,
          "the state really is dirty before the reset (the assertion below is live)");
    jts_ring_pointer_state_reset(&st);
    CHECK(st.last_reported == 0 && st.pace_last_ns == 0 && st.pace_tokens == 0 &&
              st.pace_bound_ns == 0,
          "prepare clears the reported position and the whole bucket");

    // A PCM can transfer while still PREPARED (with start_threshold > period
    // and a dead reader, ALSA's start condition never trips), and pace_apply
    // early-returns on an unarmed bucket. Driven as the plugin's prepare
    // callback does, with NO start step after it.
    jts_ring_pointer_state_t prepared;
    memset(&prepared, 0, sizeof(prepared));
    jts_ring_pointer_prepare(&prepared, 1, 1, 1, PACE_BUFFER);
    uint64_t reported = 0;
    for (uint64_t ms = 1; ms <= 1000; ms++) {
        for (int spin = 0; spin < 4; spin++) {
            reported = pace_report_rl(&prepared, PACE_GREEDY, PACE_BUFFER, PACE_PERIOD, 1,
                                      1 + ms * 1000000ull, 0);
        }
    }
    // One second of refill plus the one-time seed; ungoverned it would be 4000
    // * (buffer - period) frames.
    CHECK(reported <= pace_expected_frames(1) + PACE_BUFFER + PACE_PERIOD,
          "a PREPARED writer is paced, not free-running");
    CHECK(prepared.pace_bound_ns > 0, "and the governor is demonstrably engaged there");

    // A clean start absorbs its prefill at once, with no bind edge; an empty
    // bucket rations it (a 57 s startup bind measured on hardware, against ~5 s
    // to back-pressure ungoverned). Demand is one buffer LESS ONE PERIOD, the
    // most one call can report, so this measures the governor and not the alias
    // clamp.
    jts_ring_pointer_state_t started = pace_state_started();
    jts_ring_pace_log_state_t ls;
    memset(&ls, 0, sizeof(ls));
    const uint64_t prefill = PACE_BUFFER - PACE_PERIOD;
    CHECK(pace_report_rl(&started, prefill, PACE_BUFFER, PACE_PERIOD, 1, 1 + 1000, 1) ==
              prefill,
          "the prefill lands in ONE call, ungated");
    CHECK(started.pace_bound_ns == 0, "and the governor never bound doing it");
    CHECK(jts_ring_pace_log_step(&ls, started.pace_bound_ns, 1 + 1000,
                                 60 * PACE_NS_PER_S) == JTS_RING_PACE_LOG_NONE,
          "a clean start with a live reader produces NO edge at all");
}

static void test_pace_timer_cadence(void) {
    // A governed PLAYBACK PCM polls at the period, the grain the bucket
    // releases in; everything else keeps period/4, including a governed PCM's
    // CAPTURE direction, whose wake drives the wall-clock silence gate.
    const uint64_t period_ns = jts_ring_period_ns(PACE_PERIOD, PACE_RATE);
    const uint64_t tick_ns = jts_ring_tick_ns(PACE_PERIOD, PACE_RATE);
    CHECK(period_ns == 2666666ull, "128 frames at 48 kHz is 2.667 ms");
    CHECK(tick_ns == period_ns / 4, "the oversampled tick is period/4 here");
    CHECK(jts_ring_timer_cadence_ns(1, 1, PACE_PERIOD, PACE_RATE) == period_ns,
          "governed PLAYBACK polls at the period");
    CHECK(jts_ring_timer_cadence_ns(1, 0, PACE_PERIOD, PACE_RATE) == tick_ns,
          "governed CAPTURE keeps period/4 (its wake drives the silence gate)");
    CHECK(jts_ring_timer_cadence_ns(0, 1, PACE_PERIOD, PACE_RATE) == tick_ns,
          "ungoverned playback keeps period/4");
    CHECK(jts_ring_timer_cadence_ns(0, 0, PACE_PERIOD, PACE_RATE) == tick_ns,
          "ungoverned capture keeps period/4");
    // The governed cadence is deliberately NOT clamped, which is why arm_timer
    // must split tv_sec/tv_nsec above 48000 frames.
    CHECK(jts_ring_tick_ns(8, PACE_RATE) == 250000ull, "tick floors at 0.25 ms");
    CHECK(jts_ring_tick_ns(65536, PACE_RATE) == 2000000ull, "tick ceilings at 2 ms");
    CHECK(jts_ring_timer_cadence_ns(1, 1, 65536, PACE_RATE) > PACE_NS_PER_S,
          "a governed cadence CAN exceed one second (the itimerspec split's reason)");
    CHECK(jts_ring_period_ns(PACE_PERIOD, 0) == 0, "rate 0 answers 0");
}

static void test_pace_log_edges_are_rate_limited_and_cleared_by_a_reprepare(void) {
    const uint64_t interval = 60 * PACE_NS_PER_S;
    jts_ring_pace_log_state_t ls;
    memset(&ls, 0, sizeof(ls));

    for (int i = 0; i < 10; i++) {
        CHECK(jts_ring_pace_log_step(&ls, 0, (uint64_t)i * PACE_NS_PER_S, interval) ==
                  JTS_RING_PACE_LOG_NONE,
              "a governor that never binds says nothing");
    }
    // BOOT WINDOW: `now` is CLOCK_MONOTONIC_RAW, so a PCM opened seconds after
    // boot sits well inside `interval` of zero.
    CHECK(jts_ring_pace_log_step(&ls, 100, 5 * PACE_NS_PER_S, interval) ==
              JTS_RING_PACE_LOG_BIND,
          "the first bind is announced even seconds after boot");
    CHECK(jts_ring_pace_log_step(&ls, 200, 6 * PACE_NS_PER_S, interval) ==
              JTS_RING_PACE_LOG_NONE,
          "a standing bind is not re-announced per call");
    CHECK(jts_ring_pace_log_step(&ls, 200, 7 * PACE_NS_PER_S, interval) ==
              JTS_RING_PACE_LOG_RELEASE,
          "the release is announced when binding stops, never rate-limited");
    // A re-bind inside the window is SUPPRESSED, and so is its release, or the
    // journal shows an unmatched release.
    CHECK(jts_ring_pace_log_step(&ls, 300, 8 * PACE_NS_PER_S, interval) ==
              JTS_RING_PACE_LOG_NONE,
          "a re-bind inside the window is suppressed");
    CHECK(jts_ring_pace_log_step(&ls, 300, 9 * PACE_NS_PER_S, interval) ==
              JTS_RING_PACE_LOG_NONE,
          "and its release is suppressed with it — pairs stay balanced");
    CHECK(jts_ring_pace_log_step(&ls, 400, 5 * PACE_NS_PER_S + interval + 1, interval) ==
              JTS_RING_PACE_LOG_BIND,
          "the next window's bind is announced");

    // A (re)prepare while a bind is STANDING zeroes pace_bound_ns. A log state
    // left behind reads that as a release edge, with a delta that underflows to
    // ~584 years.
    memset(&ls, 0, sizeof(ls));
    CHECK(jts_ring_pace_log_step(&ls, 1000000, 5 * PACE_NS_PER_S, interval) ==
              JTS_RING_PACE_LOG_BIND,
          "a bind is standing before the re-prepare");
    uint64_t bind_bound_ns = 1000000; // what the plugin anchors its delta on
    jts_ring_pace_log_state_t stale = ls;
    CHECK(jts_ring_pace_log_step(&stale, 0, 6 * PACE_NS_PER_S, interval) ==
              JTS_RING_PACE_LOG_RELEASE,
          "a stale log state turns the counter reset into a phantom release");
    CHECK(0ull - bind_bound_ns > 100ull * 365 * 24 * 3600 * PACE_NS_PER_S,
          "...and its delta underflows to a centuries-long duration");

    // Both cleared together, as jts_ring_prepare does it.
    memset(&ls, 0, sizeof(ls));
    bind_bound_ns = 0;
    for (int tick = 0; tick < 8; tick++) {
        CHECK(jts_ring_pace_log_step(&ls, 0, (uint64_t)(6 + tick) * PACE_NS_PER_S,
                                     interval) == JTS_RING_PACE_LOG_NONE,
              "after a re-prepare clears both, no release is manufactured");
    }
    CHECK(0ull - bind_bound_ns == 0, "and the delta anchor cannot underflow");
    CHECK(jts_ring_pace_log_step(&ls, 500, 14 * PACE_NS_PER_S, interval) ==
              JTS_RING_PACE_LOG_BIND,
          "the fresh incarnation's first bind is not swallowed by the old window");
}

static void test_pace_off_and_capture_are_byte_identical_to_the_pre_governor_core(void) {
    // Every ring PCM except the grouping and dac-content ones omits
    // `pace_nominal`. The state is ANCHORED and the clock is driven, so a
    // leaked governor would bind.
    static const uint32_t periods[] = {128, 256};
    static const uint32_t slots[] = {2, 16, 1}; // 1 = the degenerate buffer == period
    for (size_t pi = 0; pi < sizeof(periods) / sizeof(periods[0]); pi++) {
        for (size_t si = 0; si < sizeof(slots) / sizeof(slots[0]); si++) {
            uint32_t period = periods[pi];
            uint64_t buffer = (uint64_t)slots[si] * period;
            jts_ring_pointer_state_t got_st = pace_state_started();
            jts_ring_pointer_state_t want_st;
            memset(&want_st, 0, sizeof(want_st));
            uint64_t seed = 0xabcdef01u + pi * 7 + si * 13;
            for (int tick = 0; tick < 500; tick++) {
                uint64_t honest = pace_lcg(&seed) % (8ull * buffer + 1);
                uint64_t now = 1 + (uint64_t)tick * 1000ull; // 1 us/call: a starved bucket
                uint64_t got = pace_report(&got_st, honest, buffer, period, 0, now);
                uint64_t want = legacy_clamp(&want_st, honest, buffer, period);
                CHECK(got == want && got_st.last_reported == want_st.last_reported,
                      "pace_nominal 0 is byte-identical to the pre-governor core, state included");
            }
            // pace_state_started seeded this state, so "untouched" means still
            // holding its seed.
            CHECK(got_st.pace_tokens == PACE_BUCKET_CAP && got_st.pace_bound_ns == 0,
                  "an ungoverned call never touches the bucket");
        }
    }

    // Capture inputs carry no governor fields. The sweep includes the shape a
    // governor would throttle: a huge readable arriving in one step.
    for (size_t si = 0; si < sizeof(slots) / sizeof(slots[0]); si++) {
        uint64_t buffer = (uint64_t)slots[si] * PACE_PERIOD;
        jts_ring_pointer_state_t got_st, want_st;
        memset(&got_st, 0, sizeof(got_st));
        memset(&want_st, 0, sizeof(want_st));
        uint64_t seed = 0x1234abcdu + si;
        uint64_t appl = 0;
        for (int tick = 0; tick < 500; tick++) {
            uint64_t occ = pace_lcg(&seed) % (uint64_t)(slots[si] + 1);
            uint64_t destage = pace_lcg(&seed) % PACE_PERIOD;
            uint64_t silence = (pace_lcg(&seed) % 2) ? PACE_PERIOD : 0;
            appl += pace_lcg(&seed) % (2ull * PACE_PERIOD);
            jts_ring_capture_pointer_inputs_t in = {
                .appl_frames = appl,
                .occupancy_slots = occ,
                .destage_frames = destage,
                .pending_silence_frames = silence,
                .period_frames = PACE_PERIOD,
                .buffer_size = buffer,
            };
            uint64_t got = jts_ring_capture_pointer_report(&got_st, &in);
            uint64_t readable = jts_ring_capture_occupancy_bounded(occ, slots[si]) *
                                    PACE_PERIOD + destage + silence;
            uint64_t want = legacy_clamp(&want_st, appl + readable, buffer, PACE_PERIOD);
            CHECK(got == want, "the capture core is byte-identical to its pre-wave self");
        }
        CHECK(got_st.pace_tokens == 0 && got_st.pace_last_ns == 0 &&
                  got_st.pace_bound_ns == 0,
              "the capture core never touches the governor's bucket");
    }
}

static void test_pace_readerless_writer_is_clock_paced_not_free_running(void) {
    // The governor at the ALSA gate. The model's loop never sleeps, the shape
    // that stormed on hardware. The gate must also REOPEN on every clock
    // advance, so the writer is paced, never blocked.
    char path[256];
    tmp_path(path, sizeof(path), "pace-noreader");
    jts_ring_geometry_t g = proto_geometry();
    g.n_slots = 16;
    jts_ring_writer_t w;
    CHECK(jts_ring_writer_open(path, &g, &w) == 0, "writer open");
    size_t n = jts_ring_samples_per_slot(&w.geometry);
    int16_t *s = calloc(n, sizeof(int16_t));

    ioplug_model_t m = ioplug_model_new(&g);
    m.pace_nominal = 1;
    m.now_ns = 1;
    jts_ring_pace_arm(&m.ptr, 1, 1, m.now_ns, m.buffer_size);
    const uint64_t buffer = m.buffer_size;
    uint64_t accepted = 0, accepted_at_half = 0;
    const uint64_t window_ms = 200;
    for (uint64_t ms = 1; ms <= window_ms; ms++) {
        m.now_ns = 1 + ms * 1000000ull;
        for (int spin = 0; spin < 50; spin++) {
            uint64_t avail = ioplug_model_avail(&m, &w);
            if (avail < g.period_frames) break; // the gate closed: this is the pacing
            jts_ring_publish_result_t pr = jts_ring_writer_publish(&w, s);
            CHECK(pr == JTS_RING_PUBLISH_OK || pr == JTS_RING_PUBLISH_DROPPED,
                  "publish still returns (never hangs) with no reader");
            m.appl_frames += g.period_frames;
            accepted += g.period_frames;
            CHECK(jts_ring_writer_occupancy_slots(&w) <= (uint64_t)g.n_slots,
                  "occupancy stays bounded by the free-run drop");
        }
        if (ms == window_ms / 2) accepted_at_half = accepted;
    }

    // STANDING SLACK IS TWO BUFFERS: ALSA lets appl lead the reported position
    // by one buffer, and the bucket can release another. Ungoverned, this loop
    // would accept 200 * 50 * 128 = 1 280 000 frames.
    const uint64_t nominal = (window_ms * PACE_RATE) / 1000; // 9600 frames in 200 ms
    const uint64_t slack = 2ull * g.period_frames;
    const uint64_t bound =
        nominal + (nominal * 2500ull) / 1000000ull + 2ull * buffer + slack;
    CHECK(accepted <= bound, "a governed readerless writer is paced, not free-running");
    // Past the startup burst the standing slack cancels and what is left is
    // rate.
    const uint64_t half_nominal = nominal / 2;
    CHECK(accepted - accepted_at_half <=
              half_nominal + (half_nominal * 2500ull) / 1000000ull + slack,
          "the second half of the window runs at nominal, not at burst rate");
    CHECK(accepted >= half_nominal,
          "the gate reopened on every clock advance (paced, never wedged)");
    CHECK(m.ptr.pace_bound_ns > 0,
          "the throttle counter records the storm the log line announces");

    free(s);
    jts_ring_writer_close(&w);
    unlink(path);
}
int main(void) {
    // BACKSTOP for a wait whose holder never releases, where the elapsed CHECK
    // is never reached. A lost or raised deadline is caught by the elapsed
    // bound in test_writer_ebusy_second_writer. The whole suite is ~1 s
    // wall-clock.
    alarm(120);
    snprintf(g_owned_dir, sizeof(g_owned_dir), "/tmp/jts-ring-ctest-owned-%d",
             (int)getpid());
    CHECK(setenv("JTS_RING_TEST_OWNED_DIR", g_owned_dir, 1) == 0,
          "configure per-process test-owned ring root");
    test_geometry_math_and_validation();
    test_golden_byte_math_table();
    test_wide_slot_publish_consume_roundtrip();
    test_publish_consume_roundtrip();
    test_ping_pong_bounding();
    test_no_reader_free_run_drop();
    test_no_reader_pointer_keeps_advancing();
    test_gate_faithful_dead_ring_opens_without_publish();
    test_reader_attach_midplay_hw_ptr_monotonic();
    test_header_matches_the_generated_ring_abi();
    test_alias_live_reader_drain_gap();
    test_alias_dead_flip_at_full_ring();
    test_alias_dead_to_live_recovery();
    test_reader_returns_after_free_run_resyncs();
    test_attach_second_writer_bumps_epoch();
    test_geometry_mismatch_is_fatal();
    test_writer_creates_missing_parent_dir();
    test_reader_creates_missing_parent_then_writer_attaches();
    test_magicless_foreign_file_is_rejected_without_reclaim();
    test_simultaneous_first_open_waits_for_creator_ftruncate();
    test_stale_reclaimer_a_cannot_delete_replacement_for_b_and_c();
    test_creator_refuses_success_after_path_replacement();
    test_open_retry_exhaustion_releases_lock();
    test_owned_magicless_file_is_reclaimed();
    test_owned_reclaim_enoent_retries_after_concurrent_reclaimer();
    test_owned_reclaim_failure_is_logged_and_fail_closed();
    test_can_accept_semantics();
    test_deep_ring_16_slots();
    test_occupancy_tracks_reader_drain();
    test_drain_flush_partial_slot();
    test_reader_roundtrip_vs_writer();
    test_reader_attach_resync_drops_stale();
    test_reader_defensive_resync_on_overrun();
    test_reader_ebusy_second_reader();
    test_writer_ebusy_second_writer();
    test_writer_lock_unopenable_fails_open_and_is_logged();
    test_writer_lock_survives_a_sigkilled_incumbent();
    test_reader_close_clears_pid_only_if_ours();
    test_reader_epoch_reset_on_writer_reattach();
    test_capture_pointer_advances_on_publish();
    test_capture_alias_writer_burst_gap();
    test_capture_alias_writer_death_flip();
    test_capture_alias_dead_to_live_recovery();
    test_capture_silence_mode_entry_exit();
    test_capture_silence_pacing_never_faster_than_realtime();
    test_capture_armed_silence_commitment_no_phantom_avail();
    test_capture_avail_implies_deliverable();
    test_capture_occupancy_clamp_prevents_phantom_avail();
    test_capture_destage_partial_reads();
    test_pace_refill_is_exact_and_grants_track_the_clock();
    test_pace_reader_reattach_reseeds_the_prefill_and_flapping_stays_bounded();
    test_pace_burst_is_capped_at_one_buffer_however_long_the_idle();
    test_pace_prepare_and_start_anchor_a_governed_playback_pcm();
    test_pace_timer_cadence();
    test_pace_log_edges_are_rate_limited_and_cleared_by_a_reprepare();
    test_pace_off_and_capture_are_byte_identical_to_the_pre_governor_core();
    test_pace_readerless_writer_is_clock_paced_not_free_running();
    cleanup_all_test_paths();
    cleanup_owned_test_locks();
    rmdir(g_owned_dir);

    if (g_failures == 0) {
        printf("ok: all jts_ring core tests passed\n");
        return 0;
    }
    fprintf(stderr, "FAILED: %d check(s)\n", g_failures);
    return 1;
}
