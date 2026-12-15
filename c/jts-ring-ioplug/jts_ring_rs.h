// SPDX-FileCopyrightText: 2026 Jasper Curry
//
// SPDX-License-Identifier: Apache-2.0
//
// SPIKE: the C ABI of rust/jasper-ring-ffi (the jasper-ring protocol as a
// static library). Hand-written; the Rust side is the definition.

#ifndef JTS_RING_RS_H
#define JTS_RING_RS_H

#include <stddef.h>
#include <stdint.h>

typedef struct {
    uint32_t rate;
    uint32_t channels;
    uint32_t sample_format;
    uint32_t period_frames;
    uint32_t n_slots;
} jts_rs_geometry_t;

typedef struct {
    uint64_t published_slots;
    uint64_t drop_no_reader;
    uint64_t full_waits;
    uint64_t stuck_reader_drops;
} jts_rs_writer_counters_t;

typedef struct {
    uint64_t frames_read_slots;
    uint64_t empty_reads;
    uint64_t startup_empty_reads;
    uint64_t reader_resyncs;
    uint64_t epoch_resets;
} jts_rs_reader_counters_t;

typedef struct JtsRsWriter jts_rs_writer_t;
typedef struct JtsRsReader jts_rs_reader_t;

// Open: 0 or -errno (-EBUSY: a live writer/reader holds the ring).
int jts_rs_writer_open(const char *path, const jts_rs_geometry_t *g, jts_rs_writer_t **out);
// 0 published, 1 dropped, -EINVAL when len is not one slot.
int jts_rs_writer_publish(jts_rs_writer_t *w, const void *slot, size_t len);
uint64_t jts_rs_writer_occupancy_slots(const jts_rs_writer_t *w);
int jts_rs_writer_reader_is_live(const jts_rs_writer_t *w);
int jts_rs_writer_can_accept(const jts_rs_writer_t *w);
void jts_rs_writer_counters(const jts_rs_writer_t *w, jts_rs_writer_counters_t *out);
void jts_rs_writer_close(jts_rs_writer_t *w);

int jts_rs_reader_open(const char *path, const jts_rs_geometry_t *g, jts_rs_reader_t **out);
// 1 filled, 0 empty (out zeroed), -EINVAL when len is not one slot.
int jts_rs_reader_consume(jts_rs_reader_t *r, void *out, size_t len);
int jts_rs_reader_resync_if_overrun(jts_rs_reader_t *r);
uint64_t jts_rs_reader_occupancy_slots(const jts_rs_reader_t *r);
int jts_rs_reader_writer_is_live(jts_rs_reader_t *r);
void jts_rs_reader_counters(const jts_rs_reader_t *r, jts_rs_reader_counters_t *out);
void jts_rs_reader_close(jts_rs_reader_t *r);

#endif
