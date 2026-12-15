// SPDX-FileCopyrightText: 2026 Jasper Curry
//
// SPDX-License-Identifier: Apache-2.0
//
// SPIKE: protocol-core cases of test_ring_core.c, run against the Rust
// jasper-ring behind its C ABI (jts_ring_rs.h), plus interop with the C core
// (jts_ring_shm.c) in both directions. Host-only: no ALSA.

#include "jts_ring_rs.h"
#include "jts_ring_shm.h"

#include <errno.h>
#include <fcntl.h>
#include <stdatomic.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/file.h>
#include <sys/mman.h>
#include <unistd.h>

static int g_failures = 0;
static char g_dir[256];

#define CHECK(cond, msg)                                                        \
    do {                                                                        \
        if (!(cond)) {                                                          \
            fprintf(stderr, "FAIL: %s (%s:%d)\n", msg, __FILE__, __LINE__);     \
            g_failures++;                                                       \
        }                                                                       \
    } while (0)

static void tmp_path(char *buf, size_t n, const char *name) {
    if (snprintf(buf, n, "%s/%s.ring", g_dir, name) >= (int)n) abort();
    unlink(buf);
}

static jts_rs_geometry_t rs_geometry(void) {
    jts_rs_geometry_t g = {.rate = JTS_RING_RATE_HZ,
                           .channels = 2,
                           .sample_format = JTS_RING_SAMPLE_FORMAT_S16LE,
                           .period_frames = 128,
                           .n_slots = 2};
    return g;
}

static jts_ring_geometry_t c_geometry(const jts_rs_geometry_t *g) {
    jts_ring_geometry_t c = {.rate = g->rate,
                             .channels = g->channels,
                             .sample_format = g->sample_format,
                             .period_frames = g->period_frames,
                             .n_slots = g->n_slots};
    return c;
}

static size_t slot_bytes(const jts_rs_geometry_t *g) {
    jts_ring_geometry_t c = c_geometry(g);
    return jts_ring_slot_bytes(&c);
}

// A second mapping of the ring file, to poke the header as another process would.
static jts_ring_header_t *map_header(const char *path, size_t *len) {
    int fd = open(path, O_RDWR);
    if (fd < 0) return NULL;
    *len = JTS_RING_HEADER_BYTES;
    void *base = mmap(NULL, *len, PROT_READ | PROT_WRITE, MAP_SHARED, fd, 0);
    close(fd);
    return base == MAP_FAILED ? NULL : (jts_ring_header_t *)base;
}

static void fill(uint8_t *buf, size_t n, uint8_t seed) {
    for (size_t i = 0; i < n; i++) buf[i] = (uint8_t)(seed + i * 7);
}

static void test_roundtrip(void) {
    char path[256];
    tmp_path(path, sizeof(path), "roundtrip");
    jts_rs_geometry_t g = rs_geometry();
    size_t sb = slot_bytes(&g);
    jts_rs_writer_t *w = NULL;
    jts_rs_reader_t *r = NULL;
    CHECK(jts_rs_writer_open(path, &g, &w) == 0, "writer open");
    CHECK(jts_rs_reader_open(path, &g, &r) == 0, "reader open");
    uint8_t *in = malloc(sb), *out = calloc(1, sb);
    fill(in, sb, 3);
    CHECK(jts_rs_writer_publish(w, in, sb) == 0, "publish ok");
    CHECK(jts_rs_reader_consume(r, out, sb) == 1, "consume filled");
    CHECK(memcmp(in, out, sb) == 0, "payload roundtrip");
    CHECK(jts_rs_reader_consume(r, out, sb) == 0, "consume empty after drain");
    CHECK(jts_rs_writer_publish(w, in, sb - 1) == -EINVAL, "short slot is -EINVAL, not a panic");
    CHECK(jts_rs_reader_consume(r, out, sb + 1) == -EINVAL, "long buffer is -EINVAL");
    jts_rs_writer_counters_t wc;
    jts_rs_writer_counters(w, &wc);
    CHECK(wc.published_slots == 1, "published_slots == 1");
    free(in);
    free(out);
    jts_rs_reader_close(r);
    jts_rs_writer_close(w);
    unlink(path);
}

static void test_wide_slot_roundtrip(void) {
    char path[256];
    tmp_path(path, sizeof(path), "wide");
    jts_rs_geometry_t g = rs_geometry();
    g.channels = 8;
    g.sample_format = JTS_RING_SAMPLE_FORMAT_S32LE;
    g.n_slots = 16;
    size_t sb = slot_bytes(&g);
    jts_rs_writer_t *w = NULL;
    jts_rs_reader_t *r = NULL;
    CHECK(jts_rs_writer_open(path, &g, &w) == 0, "wide writer open");
    CHECK(jts_rs_reader_open(path, &g, &r) == 0, "wide reader open");
    uint8_t *in = malloc(sb), *out = calloc(1, sb);
    for (int i = 0; i < 20; i++) {
        fill(in, sb, (uint8_t)i);
        CHECK(jts_rs_writer_publish(w, in, sb) == 0, "wide publish");
        CHECK(jts_rs_reader_consume(r, out, sb) == 1, "wide consume");
        CHECK(memcmp(in, out, sb) == 0, "wide payload");
    }
    free(in);
    free(out);
    jts_rs_reader_close(r);
    jts_rs_writer_close(w);
    unlink(path);
}

static void test_ping_pong_bounding(void) {
    char path[256];
    tmp_path(path, sizeof(path), "pingpong");
    jts_rs_geometry_t g = rs_geometry();
    size_t sb = slot_bytes(&g);
    jts_rs_writer_t *w = NULL;
    jts_rs_reader_t *r = NULL;
    CHECK(jts_rs_writer_open(path, &g, &w) == 0, "writer open");
    CHECK(jts_rs_reader_open(path, &g, &r) == 0, "reader open");
    uint8_t *s = calloc(1, sb), *out = calloc(1, sb);
    CHECK(jts_rs_writer_publish(w, s, sb) == 0, "publish slot 0");
    CHECK(jts_rs_writer_publish(w, s, sb) == 0, "publish slot 1");
    CHECK(jts_rs_writer_occupancy_slots(w) == 2, "occupancy 2 (full)");
    CHECK(jts_rs_reader_occupancy_slots(r) == 2, "reader sees occupancy 2 between consumes");
    CHECK(jts_rs_writer_can_accept(w) == 0, "full ring with a live reader is not writable");
    CHECK(jts_rs_writer_publish(w, s, sb) == 1, "full-ring bounded wait -> drop");
    jts_rs_writer_counters_t wc;
    jts_rs_writer_counters(w, &wc);
    CHECK(wc.full_waits >= 1, "counted a full wait");
    CHECK(jts_rs_reader_consume(r, out, sb) == 1, "consume one");
    CHECK(jts_rs_writer_publish(w, s, sb) == 0, "publish after consume");
    free(s);
    free(out);
    jts_rs_reader_close(r);
    jts_rs_writer_close(w);
    unlink(path);
}

static void test_no_reader_free_run(void) {
    char path[256];
    tmp_path(path, sizeof(path), "freerun");
    jts_rs_geometry_t g = rs_geometry();
    size_t sb = slot_bytes(&g);
    jts_rs_writer_t *w = NULL;
    CHECK(jts_rs_writer_open(path, &g, &w) == 0, "writer open");
    uint8_t *s = calloc(1, sb);
    CHECK(jts_rs_writer_reader_is_live(w) == 0, "no reader");
    CHECK(jts_rs_writer_can_accept(w) == 1, "readerless ring always accepts");
    int dropped = 0;
    for (int i = 0; i < 10; i++) dropped += jts_rs_writer_publish(w, s, sb) == 1;
    CHECK(dropped == 8, "every publish past n_slots free-runs (drop-oldest)");
    CHECK(jts_rs_writer_occupancy_slots(w) == g.n_slots, "occupancy bounded at n_slots");
    free(s);
    jts_rs_writer_close(w);
    unlink(path);
}

static void test_geometry_mismatch_is_fatal(void) {
    char path[256];
    tmp_path(path, sizeof(path), "mismatch");
    jts_rs_geometry_t g = rs_geometry();
    jts_rs_writer_t *w = NULL;
    CHECK(jts_rs_writer_open(path, &g, &w) == 0, "writer open");
    jts_rs_geometry_t other = g;
    other.n_slots = 4;
    jts_rs_reader_t *r = NULL;
    int rc = jts_rs_reader_open(path, &other, &r);
    CHECK(rc < 0 && r == NULL, "mismatched geometry refused");
    jts_rs_geometry_t bad = g;
    bad.n_slots = 99;
    CHECK(jts_rs_reader_open(path, &bad, &r) == -EINVAL, "invalid geometry is -EINVAL");
    jts_rs_writer_close(w);
    unlink(path);
}

static void test_magicless_foreign_file_rejected(void) {
    char path[256];
    tmp_path(path, sizeof(path), "magicless");
    int fd = open(path, O_RDWR | O_CREAT | O_TRUNC, 0660);
    char junk[4096];
    memset(junk, 0x5a, sizeof(junk));
    CHECK(write(fd, junk, sizeof(junk)) == (ssize_t)sizeof(junk), "seed junk");
    close(fd);
    jts_rs_geometry_t g = rs_geometry();
    jts_rs_reader_t *r = NULL;
    CHECK(jts_rs_reader_open(path, &g, &r) < 0, "magicless file outside the owned root refused");
    CHECK(access(path, F_OK) == 0, "and not reclaimed");
    unlink(path);
}

static void test_reader_ebusy_second_reader(void) {
    char path[256];
    tmp_path(path, sizeof(path), "rdr-ebusy");
    jts_rs_geometry_t g = rs_geometry();
    jts_rs_reader_t *r1 = NULL, *r2 = NULL, *r3 = NULL;
    CHECK(jts_rs_reader_open(path, &g, &r1) == 0, "reader 1");
    size_t len;
    jts_ring_header_t *h = map_header(path, &len);
    uint64_t foreign = (uint64_t)getpid() + 1;
    atomic_store(&h->reader_pid, foreign);
    atomic_store(&h->reader_heartbeat_ns, jts_ring_monotonic_ns());
    CHECK(jts_rs_reader_open(path, &g, &r2) == -EBUSY, "live foreign reader -> -EBUSY");
    CHECK(atomic_load(&h->reader_pid) == foreign, "refusal left the incumbent pid");
    atomic_store(&h->reader_heartbeat_ns, 1);
    CHECK(jts_rs_reader_open(path, &g, &r3) == 0, "dead foreign reader is takeable");
    CHECK(atomic_load(&h->reader_pid) == (uint64_t)getpid(), "took ownership");
    munmap(h, len);
    jts_rs_reader_close(r3);
    jts_rs_reader_close(r1);
    unlink(path);
}

static void test_writer_ebusy_second_writer(void) {
    char path[256];
    tmp_path(path, sizeof(path), "wr-ebusy");
    jts_rs_geometry_t g = rs_geometry();
    jts_rs_writer_t *w1 = NULL, *w2 = NULL;
    CHECK(jts_rs_writer_open(path, &g, &w1) == 0, "writer 1");
    // flock is per open file description: a second open in this process conflicts.
    CHECK(jts_rs_writer_open(path, &g, &w2) == -EBUSY, "held writer lock -> -EBUSY");
    jts_rs_writer_close(w1);
    CHECK(jts_rs_writer_open(path, &g, &w2) == 0, "lock released on close");
    jts_rs_writer_close(w2);

    // Heartbeat half: a live foreign writer stamped in the header refuses us
    // even with the lock free.
    size_t len;
    jts_ring_header_t *h = map_header(path, &len);
    atomic_store(&h->writer_pid, (uint64_t)getpid() + 1);
    atomic_store(&h->writer_heartbeat_ns, jts_ring_monotonic_ns());
    CHECK(jts_rs_writer_open(path, &g, &w2) == -EBUSY, "live foreign heartbeat -> -EBUSY");
    atomic_store(&h->writer_heartbeat_ns, 1);
    CHECK(jts_rs_writer_open(path, &g, &w2) == 0, "stale foreign writer is takeable");
    jts_rs_writer_close(w2);
    munmap(h, len);
    unlink(path);
}

static void test_writer_reattach_bumps_epoch(void) {
    char path[256];
    tmp_path(path, sizeof(path), "epoch");
    jts_rs_geometry_t g = rs_geometry();
    size_t sb = slot_bytes(&g);
    jts_rs_writer_t *w = NULL;
    jts_rs_reader_t *r = NULL;
    uint8_t *s = calloc(1, sb);
    CHECK(jts_rs_writer_open(path, &g, &w) == 0, "writer open");
    CHECK(jts_rs_reader_open(path, &g, &r) == 0, "reader open");
    CHECK(jts_rs_writer_publish(w, s, sb) == 0, "publish");
    jts_rs_writer_close(w);
    CHECK(jts_rs_writer_open(path, &g, &w) == 0, "writer reattach");
    CHECK(jts_rs_reader_consume(r, s, sb) == 1, "the slot survives the reattach");
    jts_rs_reader_counters_t rc;
    jts_rs_reader_counters(r, &rc);
    CHECK(rc.epoch_resets == 1, "reader saw one epoch change");
    free(s);
    jts_rs_reader_close(r);
    jts_rs_writer_close(w);
    unlink(path);
}

static void test_reader_attach_resyncs_stale(void) {
    char path[256];
    tmp_path(path, sizeof(path), "resync");
    jts_rs_geometry_t g = rs_geometry();
    size_t sb = slot_bytes(&g);
    jts_rs_writer_t *w = NULL;
    jts_rs_reader_t *r = NULL;
    uint8_t *s = calloc(1, sb);
    CHECK(jts_rs_writer_open(path, &g, &w) == 0, "writer open");
    jts_rs_writer_publish(w, s, sb);
    jts_rs_writer_publish(w, s, sb);
    CHECK(jts_rs_reader_open(path, &g, &r) == 0, "reader open");
    CHECK(jts_rs_reader_occupancy_slots(r) == 0, "attach jumped to the writer's tip");
    CHECK(jts_rs_reader_consume(r, s, sb) == 0, "stale slots are not delivered");
    CHECK(jts_rs_reader_writer_is_live(r) == 1, "writer is live");
    free(s);
    jts_rs_reader_close(r);
    jts_rs_writer_close(w);
    unlink(path);
}

// Interop: today's production pairs are C writer -> Rust reader (Ring B,
// dac-content) and Rust writer -> C reader (Ring A).
static void test_interop_both_directions(void) {
    char path[256];
    jts_rs_geometry_t g = rs_geometry();
    g.sample_format = JTS_RING_SAMPLE_FORMAT_S32LE;
    g.n_slots = 4;
    jts_ring_geometry_t cg = c_geometry(&g);
    size_t sb = slot_bytes(&g);
    uint8_t *in = malloc(sb), *out = calloc(1, sb);

    tmp_path(path, sizeof(path), "c2rs");
    jts_ring_writer_t cw;
    jts_rs_reader_t *rr = NULL;
    CHECK(jts_ring_writer_open(path, &cg, &cw) == 0, "C writer open");
    CHECK(jts_rs_reader_open(path, &g, &rr) == 0, "Rust reader attaches to the C ring");
    fill(in, sb, 11);
    CHECK(jts_ring_writer_publish(&cw, in) == JTS_RING_PUBLISH_OK, "C publish");
    CHECK(jts_rs_reader_consume(rr, out, sb) == 1 && memcmp(in, out, sb) == 0,
          "C -> Rust payload");
    // The C writer's lock excludes a Rust writer: one lock across languages.
    jts_rs_writer_t *rw2 = NULL;
    CHECK(jts_rs_writer_open(path, &g, &rw2) == -EBUSY, "C-held writer lock refuses Rust");
    jts_rs_reader_close(rr);
    jts_ring_writer_close(&cw);
    unlink(path);

    tmp_path(path, sizeof(path), "rs2c");
    jts_rs_writer_t *rw = NULL;
    jts_ring_reader_t cr;
    CHECK(jts_rs_writer_open(path, &g, &rw) == 0, "Rust writer open");
    CHECK(jts_ring_reader_open(path, &cg, &cr) == 0, "C reader attaches to the Rust ring");
    fill(in, sb, 29);
    CHECK(jts_rs_writer_publish(rw, in, sb) == 0, "Rust publish");
    CHECK(jts_ring_reader_consume(&cr, out) == JTS_RING_SLOT_FILLED && memcmp(in, out, sb) == 0,
          "Rust -> C payload");
    jts_ring_writer_t cw2;
    CHECK(jts_ring_writer_open(path, &cg, &cw2) == -EBUSY, "Rust-held writer lock refuses C");
    jts_ring_reader_close(&cr);
    jts_rs_writer_close(rw);
    unlink(path);
    free(in);
    free(out);
}

int main(void) {
    const char *tmp = getenv("TMPDIR");
    snprintf(g_dir, sizeof(g_dir), "%s/jts-ring-ffi.XXXXXX", tmp && *tmp ? tmp : "/tmp");
    if (!mkdtemp(g_dir)) {
        perror("mkdtemp");
        return 2;
    }
    test_roundtrip();
    test_wide_slot_roundtrip();
    test_ping_pong_bounding();
    test_no_reader_free_run();
    test_geometry_mismatch_is_fatal();
    test_magicless_foreign_file_rejected();
    test_reader_ebusy_second_reader();
    test_writer_ebusy_second_writer();
    test_writer_reattach_bumps_epoch();
    test_reader_attach_resyncs_stale();
    test_interop_both_directions();
    if (g_failures) {
        fprintf(stderr, "%d failure(s)\n", g_failures);
        return 1;
    }
    printf("ALL OK: test_ring_ffi\n");
    return 0;
}
