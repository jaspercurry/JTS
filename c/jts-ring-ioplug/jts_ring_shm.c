// SPDX-FileCopyrightText: 2026 Jasper Curry
//
// SPDX-License-Identifier: Apache-2.0
//
// Create/attach, writer, reader and capture parts of the JTS SHM ring (pure, no
// ALSA, so test_ring_core.c runs on any host). See jts_ring_shm.h for the contract.

#include "jts_ring_shm.h"

#include <errno.h>
#include <fcntl.h>
#include <limits.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/file.h>
#include <sys/mman.h>
#include <sys/stat.h>
#include <time.h>
#include <unistd.h>

// Only a magic-invalid file directly under here may be unlinked and recreated.
#define JTS_RING_OWNED_DIR "/dev/shm/jts-ring"

static const char *owned_ring_dir(void) {
#ifdef JTS_RING_TESTING
    const char *test_dir = getenv("JTS_RING_TEST_OWNED_DIR");
    if (test_dir != NULL && test_dir[0] != '\0') return test_dir;
#endif
    return JTS_RING_OWNED_DIR;
}

static int unlink_owned_ring(const char *path) {
#ifdef JTS_RING_TESTING
    const char *forced_errno = getenv("JTS_RING_TEST_UNLINK_ERRNO");
    if (forced_errno != NULL && forced_errno[0] != '\0') {
        int injected_errno = (int)strtol(forced_errno, NULL, 10);
        if (injected_errno == ENOENT) {
            // Model a concurrent reclaimer: the pathname is gone, then our
            // syscall reports ENOENT. One-shot so the retry can create
            // normally.
            unsetenv("JTS_RING_TEST_UNLINK_ERRNO");
            (void)unlink(path);
        }
        errno = injected_errno;
        return -1;
    }
#endif
    return unlink(path);
}

#ifdef JTS_RING_TESTING
typedef struct {
    uint64_t dev;
    uint64_t ino;
    int64_t size;
} test_inode_observation_t;

static int test_fd_from_env(const char *name) {
    const char *value = getenv(name);
    if (value == NULL || value[0] == '\0') return -1;
    char *end = NULL;
    long fd = strtol(value, &end, 10);
    if (end == value || *end != '\0' || fd < 0 || fd > INT_MAX) return -1;
    return (int)fd;
}

static void test_write_all(int fd, const void *data, size_t len) {
    const uint8_t *cursor = (const uint8_t *)data;
    while (len > 0) {
        ssize_t n = write(fd, cursor, len);
        if (n > 0) {
            cursor += (size_t)n;
            len -= (size_t)n;
        } else if (n < 0 && errno == EINTR) {
            continue;
        } else {
            return;
        }
    }
}

static void test_report_inode(int report_fd, int ring_fd,
                              const struct stat *known_stat) {
    if (report_fd < 0) return;
    struct stat st;
    if (known_stat != NULL) {
        st = *known_stat;
    } else if (fstat(ring_fd, &st) < 0) {
        return;
    }
    test_inode_observation_t observation = {
        .dev = (uint64_t)st.st_dev,
        .ino = (uint64_t)st.st_ino,
        .size = (int64_t)st.st_size,
    };
    test_write_all(report_fd, &observation, sizeof(observation));
}

static void test_barrier_after_exclusive_create(int fd) {
    int ready_fd = test_fd_from_env("JTS_RING_TEST_CREATOR_READY_FD");
    int release_fd = test_fd_from_env("JTS_RING_TEST_CREATOR_RELEASE_FD");
    if (ready_fd < 0 || release_fd < 0) return;
    test_report_inode(ready_fd, fd, NULL);
    char release = '\0';
    while (read(release_fd, &release, 1) < 0 && errno == EINTR) {
    }
}

static void test_report_size_wait(int fd, const struct stat *st) {
    test_report_inode(test_fd_from_env("JTS_RING_TEST_SIZE_WAIT_FD"), fd, st);
}

static void test_report_lock_wait(void) {
    int fd = test_fd_from_env("JTS_RING_TEST_LOCK_WAIT_FD");
    if (fd >= 0) test_write_all(fd, "w", 1);
}

static void test_barrier_after_init(int fd) {
    int ready_fd = test_fd_from_env("JTS_RING_TEST_POST_INIT_READY_FD");
    int release_fd = test_fd_from_env("JTS_RING_TEST_POST_INIT_RELEASE_FD");
    if (ready_fd < 0 || release_fd < 0) return;
    test_report_inode(ready_fd, fd, NULL);
    char release = '\0';
    while (read(release_fd, &release, 1) < 0 && errno == EINTR) {
    }
}

static void test_barrier_before_reclaim(void) {
    int ready_fd = test_fd_from_env("JTS_RING_TEST_RECLAIM_READY_FD");
    int release_fd = test_fd_from_env("JTS_RING_TEST_RECLAIM_RELEASE_FD");
    if (ready_fd < 0 || release_fd < 0) return;
    test_write_all(ready_fd, "r", 1);
    char release = '\0';
    while (read(release_fd, &release, 1) < 0 && errno == EINTR) {
    }
}
#endif

// Full-ring wait ticks before a live-reader publish gives up and drops: a
// reader that stamps a heartbeat but never advances read_seq must not stall the
// writer. ~21 ms at the 128-frame slot, ~64 ms at the 2 ms tick cap.
#define JTS_RING_MAX_FULL_WAIT_TICKS 32

uint64_t jts_ring_monotonic_ns(void) {
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC, &ts);
    return (uint64_t)ts.tv_sec * 1000000000ull + (uint64_t)ts.tv_nsec;
}

uint64_t jts_ring_monotonic_raw_ns(void) {
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC_RAW, &ts);
    return (uint64_t)ts.tv_sec * 1000000000ull + (uint64_t)ts.tv_nsec;
}

size_t jts_ring_samples_per_slot(const jts_ring_geometry_t *g) {
    return (size_t)g->period_frames * (size_t)g->channels;
}

size_t jts_ring_bytes_per_sample(uint32_t sample_format) {
    switch (sample_format) {
        case JTS_RING_SAMPLE_FORMAT_S16LE:
            return 2;
        case JTS_RING_SAMPLE_FORMAT_S32LE:
            return 4;
        default:
            return 2;
    }
}

size_t jts_ring_slot_bytes(const jts_ring_geometry_t *g) {
    return jts_ring_samples_per_slot(g) * jts_ring_bytes_per_sample(g->sample_format);
}

size_t jts_ring_file_size(const jts_ring_geometry_t *g) {
    return (size_t)JTS_RING_HEADER_BYTES + (size_t)g->n_slots * jts_ring_slot_bytes(g);
}

int jts_ring_geometry_validate(const jts_ring_geometry_t *g, const char **reason) {
    if (g->sample_format != JTS_RING_SAMPLE_FORMAT_S16LE &&
        g->sample_format != JTS_RING_SAMPLE_FORMAT_S32LE) {
        if (reason) *reason = "sample_format unsupported (only S16LE/S32LE)";
        return 1;
    }
    if (g->channels < JTS_RING_MIN_CHANNELS || g->channels > JTS_RING_MAX_CHANNELS) {
        if (reason) *reason = "channels out of range 2..=8";
        return 1;
    }
    if (g->rate != JTS_RING_RATE_HZ) {
        if (reason) *reason = "rate unsupported (only 48000)";
        return 1;
    }
    if (g->period_frames == 0) {
        if (reason) *reason = "period_frames must be > 0";
        return 1;
    }
    if (g->n_slots < JTS_RING_MIN_SLOTS || g->n_slots > JTS_RING_MAX_SLOTS) {
        if (reason) *reason = "n_slots out of range 2..=16";
        return 1;
    }
    // Checked LAST because it is derived from the fields above. See
    // JTS_RING_MAX_SLOT_BYTES.
    if (jts_ring_slot_bytes(g) > (size_t)JTS_RING_MAX_SLOT_BYTES) {
        if (reason) *reason = "slot_bytes exceeds the 65536-byte ceiling";
        return 1;
    }
    if (reason) *reason = NULL;
    return 0;
}

static jts_ring_header_t *hdr(const jts_ring_writer_t *w) {
    return (jts_ring_header_t *)w->base;
}

// The magic (offset 0, low half) + version (offset 4, high half) share one
// 8-byte-aligned qword. The Rust reader loads it as a single AtomicU64
// (Acquire), so the C side MUST publish and read it as the same atomic qword; a
// plain store would be a data race.
static _Atomic uint64_t *magic_qword_ptr(void *base) {
    return (_Atomic uint64_t *)base;
}

static void *slot_ptr(const jts_ring_writer_t *w, uint32_t slot_index) {
    uint8_t *base = (uint8_t *)w->base;
    return base + JTS_RING_HEADER_BYTES + (size_t)slot_index * w->slot_bytes;
}

static void clamped_nanosleep(uint32_t period_frames) {
    // 1/4 period, clamped to <= 2 ms.
    uint64_t period_ns =
        (uint64_t)period_frames * 1000000000ull / (uint64_t)JTS_RING_RATE_HZ;
    uint64_t nap_ns = period_ns / 4;
    if (nap_ns > 2000000ull) nap_ns = 2000000ull;
    if (nap_ns == 0) nap_ns = 1000ull;            // never spin hot
    struct timespec ts = {.tv_sec = 0, .tv_nsec = (long)nap_ns};
    nanosleep(&ts, NULL);
}

static int owned_ring_path(const char *path) {
    const char *owned_dir = owned_ring_dir();
    const size_t dlen = strlen(owned_dir);
    if (strncmp(path, owned_dir, dlen) != 0) return 0;
    if (path[dlen] != '/') return 0;
    const char *rest = path + dlen + 1;
    if (rest[0] == '\0') return 0;          // the dir itself
    if (strchr(rest, '/') != NULL) return 0; // nested
    return 1;
}

// mkdir -p of dirname(path): the tmpfs directory is empty after a boot, and
// CamillaDSP can open the ring before the daemons. Returns 0 on success,
// negative errno on failure.
static int ensure_parent_dir(const char *path) {
    const char *slash = strrchr(path, '/');
    if (!slash || slash == path) return 0; // no parent, or parent is "/"
    size_t plen = (size_t)(slash - path);
    char buf[PATH_MAX];
    if (plen >= sizeof(buf)) return -ENAMETOOLONG;
    memcpy(buf, path, plen);
    buf[plen] = '\0';
    for (char *p = buf + 1; *p; p++) {
        if (*p == '/') {
            *p = '\0';
            if (mkdir(buf, 0770) < 0 && errno != EEXIST) return -errno;
            *p = '/';
        }
    }
    if (mkdir(buf, 0770) < 0 && errno != EEXIST) return -errno;
    return 0;
}

static void *map_fd(int fd, size_t len) {
    void *base = mmap(NULL, len, PROT_READ | PROT_WRITE, MAP_SHARED, fd, 0);
    if (base == MAP_FAILED) return NULL;
    return base;
}

// The create/attach transport that both roles share. Each role applies its own
// SPSC guard and attach stamps after taking the mapping.
typedef struct {
    void *base;
    size_t map_len;
    int fd;
    jts_ring_geometry_t geometry;
} ring_mapping_t;

typedef enum {
    RING_ATTACH_FATAL = -1,
    RING_ATTACH_VALID = 0,
    RING_ATTACH_TORN = 1,
} ring_attach_result_t;

typedef enum {
    RING_ROLE_WRITER,
    RING_ROLE_READER,
} ring_role_t;

static const char *ring_role_name(ring_role_t role) {
    return role == RING_ROLE_WRITER ? "writer" : "reader";
}

static void ring_mapping_reset(ring_mapping_t *mapping) {
    memset(mapping, 0, sizeof(*mapping));
    mapping->fd = -1;
}

static void ring_mapping_close(ring_mapping_t *mapping) {
    if (mapping->base != NULL) munmap(mapping->base, mapping->map_len);
    if (mapping->fd >= 0) close(mapping->fd);
    ring_mapping_reset(mapping);
}

static int path_matches_fd(const char *path, int fd) {
    struct stat fd_st;
    struct stat path_st;
    if (fstat(fd, &fd_st) < 0) return -errno;
    if (stat(path, &path_st) < 0) return -errno;
    return fd_st.st_dev == path_st.st_dev && fd_st.st_ino == path_st.st_ino ? 1 : 0;
}

static void open_lock_sleep(void) {
    struct timespec ts = {
        .tv_sec = 0,
        .tv_nsec = (long)(JTS_RING_OPEN_LOCK_WAIT_STEP_US * 1000ull),
    };
    nanosleep(&ts, NULL);
}

static int acquire_open_lock(const char *path, ring_role_t role, int *lock_fd) {
    char lock_path[PATH_MAX];
    int n = snprintf(lock_path, sizeof(lock_path), "%s%s", path,
                     JTS_RING_OPEN_LOCK_SUFFIX);
    if (n < 0 || (size_t)n >= sizeof(lock_path)) return -ENAMETOOLONG;
    int fd = open(lock_path, O_RDWR | O_CREAT | O_CLOEXEC,
                  JTS_RING_OPEN_LOCK_MODE);
    if (fd < 0) return -errno;
    // Heal a creator's restrictive umask so group-jasper peers can participate.
    // A non-owner may get EPERM on an already-correct lock; it can still lock
    // the opened fd.
    if (fchmod(fd, JTS_RING_OPEN_LOCK_MODE) < 0 && errno != EPERM) {
        int chmod_errno = errno;
        close(fd);
        return -chmod_errno;
    }
    uint64_t deadline = jts_ring_monotonic_ns() +
                        JTS_RING_OPEN_LOCK_WAIT_TIMEOUT_MS * 1000000ull;
#ifdef JTS_RING_TESTING
    int wait_reported = 0;
#endif
    for (;;) {
        if (flock(fd, LOCK_EX | LOCK_NB) == 0) {
            *lock_fd = fd;
            return 0;
        }
        int lock_errno = errno;
        if (lock_errno != EWOULDBLOCK && lock_errno != EAGAIN &&
            lock_errno != EINTR) {
            close(fd);
            return -lock_errno;
        }
#ifdef JTS_RING_TESTING
        if (!wait_reported) {
            test_report_lock_wait();
            wait_reported = 1;
        }
#endif
        if (jts_ring_monotonic_ns() >= deadline) {
            fprintf(stderr, "event=jts_ring.%s.open_lock_exhausted path=%s\n",
                    ring_role_name(role), path);
            close(fd);
            return -EAGAIN;
        }
        open_lock_sleep();
    }
}

static void release_open_lock(int lock_fd) {
    if (lock_fd < 0) return;
    (void)flock(lock_fd, LOCK_UN);
    close(lock_fd);
}

static int init_created_mapping(int fd, const jts_ring_geometry_t *g,
                                ring_mapping_t *out) {
    size_t file_size = jts_ring_file_size(g);
    if (ftruncate(fd, (off_t)file_size) < 0) return -errno;
    void *base = map_fd(fd, file_size);
    if (!base) return -errno;
    jts_ring_header_t *h = (jts_ring_header_t *)base;

    // ftruncate zeroed everything, so the atomics start at 0.
    h->version = JTS_RING_VERSION;
    h->rate = g->rate;
    h->channels = g->channels;
    h->sample_format = g->sample_format;
    h->period_frames = g->period_frames;
    h->n_slots = g->n_slots;
    h->_pad = 0;
    h->futex_word = 0;
    // Publish magic LAST, as one Release store of the qword (magic_qword_ptr):
    // an attacher that sees the magic sees the whole initialized header.
    uint64_t magic_qword = (uint64_t)JTS_RING_MAGIC | ((uint64_t)JTS_RING_VERSION << 32);
    atomic_store_explicit(magic_qword_ptr(base), magic_qword, memory_order_release);

    out->base = base;
    out->map_len = file_size;
    out->fd = fd;
    out->geometry = *g;
    return 0;
}

static void magic_wait_sleep(void) {
    struct timespec ts = {.tv_sec = 0,
                          .tv_nsec = (long)(JTS_RING_MAGIC_WAIT_STEP_US * 1000ull)};
    nanosleep(&ts, NULL);
}

// A zero/small file is not immediately torn: the creator may be between
// open(O_EXCL) and ftruncate. VALID once at least the header is present, TORN
// on timeout, FATAL on fstat failure.
static ring_attach_result_t wait_for_mappable_size(int fd, uint64_t deadline,
                                                   size_t *actual,
                                                   const char **reason) {
#ifdef JTS_RING_TESTING
    int size_wait_reported = 0;
#endif
    for (;;) {
        struct stat st;
        if (fstat(fd, &st) < 0) {
            if (reason) *reason = "fstat failed";
            return RING_ATTACH_FATAL;
        }
        if ((uint64_t)st.st_size >= (uint64_t)JTS_RING_HEADER_BYTES) {
            *actual = (size_t)st.st_size;
            return RING_ATTACH_VALID;
        }
#ifdef JTS_RING_TESTING
        if (!size_wait_reported) {
            test_report_size_wait(fd, &st);
            size_wait_reported = 1;
        }
#endif
        if (jts_ring_monotonic_ns() >= deadline) return RING_ATTACH_TORN;
        magic_wait_sleep();
    }
}

// Returns 1 if the magic was seen, 0 on timeout. The deadline is shared with
// the size wait so attach has one 100 ms budget, not two.
static int wait_for_magic(void *base, uint64_t deadline) {
    for (;;) {
        // Acquire pairs with the creator's Release store in
        // init_created_mapping.
        uint64_t qword = atomic_load_explicit(magic_qword_ptr(base), memory_order_acquire);
        uint32_t magic = (uint32_t)qword;
        if (magic == JTS_RING_MAGIC) return 1;
        if (jts_ring_monotonic_ns() >= deadline) return 0;
        magic_wait_sleep();
    }
}

// A creator-crashed-mid-init file (no magic / too small) is TORN, so the caller
// may reclaim it if owned. A valid-magic geometry/size mismatch is FATAL and is
// never reclaimed.
static ring_attach_result_t attach_existing_mapping(
    int fd, const jts_ring_geometry_t *expected, ring_mapping_t *out,
    const char **reason) {
    uint64_t deadline =
        jts_ring_monotonic_ns() + JTS_RING_MAGIC_WAIT_TIMEOUT_MS * 1000000ull;
    size_t actual = 0;
    ring_attach_result_t size_result =
        wait_for_mappable_size(fd, deadline, &actual, reason);
    if (size_result != RING_ATTACH_VALID) return size_result;
    void *base = map_fd(fd, actual);
    if (!base) {
        if (reason) *reason = "mmap failed";
        return RING_ATTACH_FATAL;
    }
    jts_ring_header_t *h = (jts_ring_header_t *)base;
    if (!wait_for_magic(base, deadline)) {
        munmap(base, actual);
        return RING_ATTACH_TORN;
    }
    // Magic present -> header fully written, so check the size that the
    // header's own geometry implies.
    jts_ring_geometry_t header_g = {.rate = h->rate,
                                    .channels = h->channels,
                                    .sample_format = h->sample_format,
                                    .period_frames = h->period_frames,
                                    .n_slots = h->n_slots};
    if (jts_ring_file_size(&header_g) != actual) {
        munmap(base, actual);
        if (reason) *reason = "file size inconsistent with header geometry";
        return RING_ATTACH_FATAL;
    }
    if (h->version != JTS_RING_VERSION || header_g.rate != expected->rate ||
        header_g.channels != expected->channels ||
        header_g.sample_format != expected->sample_format ||
        header_g.period_frames != expected->period_frames ||
        header_g.n_slots != expected->n_slots) {
        munmap(base, actual);
        if (reason) *reason = "ring header does not match expected geometry";
        return RING_ATTACH_FATAL;
    }
    out->base = base;
    out->map_len = actual;
    out->fd = fd;
    out->geometry = *expected;
    return RING_ATTACH_VALID;
}

// The create/attach/torn-reclaim state machine for both roles. On success, *out
// owns the mmap and fd; on every failure it stays detached. `role` selects only
// the event namespace.
static int ring_mapping_open(const char *path, const jts_ring_geometry_t *expected,
                             ring_role_t role, ring_mapping_t *out) {
    ring_mapping_reset(out);
    const char *role_name = ring_role_name(role);
    const char *reason = NULL;
    if (jts_ring_geometry_validate(expected, &reason) != 0) {
        fprintf(stderr, "event=jts_ring.%s.bad_geometry reason=%s\n", role_name,
                reason ? reason : "(unknown)");
        return -EINVAL;
    }

    int mkrc = ensure_parent_dir(path);
    if (mkrc != 0) {
        fprintf(stderr, "event=jts_ring.%s.mkdir_failed rc=%d path=%s\n", role_name,
                mkrc, path);
        return mkrc;
    }

    int lock_fd = -1;
    int lock_rc = acquire_open_lock(path, role, &lock_fd);
    if (lock_rc != 0) return lock_rc;

    int result = -EAGAIN;

    for (unsigned attempt = 0; attempt < JTS_RING_OPEN_MAX_ATTEMPTS; attempt++) {
#ifdef JTS_RING_TESTING
        const char *force_retry = getenv("JTS_RING_TEST_FORCE_RETRY");
        if (force_retry != NULL && force_retry[0] == '1') continue;
#endif
        int create_fd = open(path, O_RDWR | O_CREAT | O_EXCL | O_CLOEXEC, 0660);
        if (create_fd >= 0) {
#ifdef JTS_RING_TESTING
            test_barrier_after_exclusive_create(create_fd);
#endif
            int rc = init_created_mapping(create_fd, expected, out);
            if (rc != 0) {
                int still_linked = path_matches_fd(path, create_fd);
                close(create_fd);
                if (still_linked == 1) (void)unlink(path);
                fprintf(stderr, "event=jts_ring.%s.create_failed rc=%d\n", role_name,
                        rc);
                result = rc;
                break;
            }
#ifdef JTS_RING_TESTING
            test_barrier_after_init(out->fd);
#endif
            int owns_path = path_matches_fd(path, out->fd);
            if (owns_path != 1) {
                fprintf(stderr,
                        "event=jts_ring.%s.creator_path_lost path=%s rc=%d\n",
                        role_name, path, owns_path);
                ring_mapping_close(out);
                if (owns_path == 0 || owns_path == -ENOENT) continue;
                result = owns_path;
                break;
            }
            result = 0;
            break;
        }
        int create_errno = errno;
        if (create_errno != EEXIST) {
            fprintf(stderr, "event=jts_ring.%s.create_open_failed errno=%d\n",
                    role_name, create_errno);
            result = -create_errno;
            break;
        }

        int fd = open(path, O_RDWR | O_CLOEXEC);
        if (fd < 0) {
            int attach_errno = errno;
            if (attach_errno == ENOENT) continue; // raced an unlink; retry create
            result = -attach_errno;
            break;
        }
        struct stat opened_st;
        int opened_stat_rc = fstat(fd, &opened_st);
        if (opened_stat_rc < 0) {
            result = -errno;
            close(fd);
            break;
        }
        ring_attach_result_t rc =
            attach_existing_mapping(fd, expected, out, &reason);
        if (rc == RING_ATTACH_VALID) {
            int owns_path = path_matches_fd(path, out->fd);
            if (owns_path == 1) {
                result = 0;
                break;
            }
            ring_mapping_close(out);
            if (owns_path == 0 || owns_path == -ENOENT) continue;
            result = owns_path;
            break;
        }
        close(fd);
        if (rc == RING_ATTACH_FATAL) {
            fprintf(stderr, "event=jts_ring.%s.attach_fatal reason=%s\n", role_name,
                    reason ? reason : "(unknown)");
            result = -EINVAL;
            break;
        }
        // Torn init. Do not clobber a file outside the owned path.
        if (!owned_ring_path(path)) {
            fprintf(stderr, "event=jts_ring.%s.torn_not_reclaimable path=%s\n",
                    role_name, path);
            result = -EINVAL;
            break;
        }
        struct stat linked_st;
        if (stat(path, &linked_st) < 0) {
            if (errno == ENOENT) continue;
            result = -errno;
            break;
        }
        if (linked_st.st_dev != opened_st.st_dev ||
            linked_st.st_ino != opened_st.st_ino) {
            continue; // pathname changed while this inode was classified
        }
#ifdef JTS_RING_TESTING
        test_barrier_before_reclaim();
#endif
        if (unlink_owned_ring(path) < 0) {
            int unlink_errno = errno;
            if (unlink_errno == ENOENT) continue; // another reclaimer won; retry
            fprintf(stderr,
                    "event=jts_ring.%s.reclaim_failed errno=%d path=%s\n",
                    role_name, unlink_errno, path);
            result = -unlink_errno;
            break;
        }
        fprintf(stderr, "event=jts_ring.%s.reclaimed_magic_invalid path=%s\n",
                role_name, path);
    }

    if (result == -EAGAIN) {
        fprintf(stderr, "event=jts_ring.%s.attach_exhausted path=%s\n", role_name,
                path);
    }
    release_open_lock(lock_fd);
    return result;
}

static void writer_take_mapping(jts_ring_writer_t *out, ring_mapping_t *mapping) {
    out->base = mapping->base;
    out->map_len = mapping->map_len;
    out->fd = mapping->fd;
    out->geometry = mapping->geometry;
    out->slot_bytes = jts_ring_slot_bytes(&out->geometry);
    ring_mapping_reset(mapping);
}

static void reader_take_mapping(jts_ring_reader_t *out, ring_mapping_t *mapping) {
    out->base = mapping->base;
    out->map_len = mapping->map_len;
    out->fd = mapping->fd;
    out->geometry = mapping->geometry;
    out->slot_bytes = jts_ring_slot_bytes(&out->geometry);
    ring_mapping_reset(mapping);
}

// Take the EXCLUSIVE writer lock for the life of a mapping.
//
// WHY A LOCK AND NOT JUST THE HEARTBEAT. `writer_heartbeat_ns` is stamped on
// publish only, so a PAUSED writer (PCM open, not writing) goes stale after
// JTS_RING_WRITER_LIVENESS_TIMEOUT_NS and its ring becomes takeable while it
// still owns the device. A second writer would then attach, bump the epoch, and
// interleave slots into the stream the paused writer resumes. A heartbeat from
// the ALSA callbacks does not help: ALSA stops calling `pointer` on a stream
// nobody is writing. An flock lasts from open to close, the kernel releases it
// on crash or SIGKILL, and it cannot misfire on pid reuse.
//
// RETURN VALUES ARE SENTINELS, NOT -errno. An fd >= 0 on success; -1 = a live
// holder refused us (the caller maps it to -EBUSY); -2 = the lock file itself
// was unusable (the caller fails open and logs). A -errno here would break the
// caller: EPERM (1) would read as LOCK HELD, and ENOENT (2) as fail-open.
//
// `errno` is set on EVERY -2 return for the caller's log line; close(2)
// clobbers it, so save it first.
static int acquire_writer_lock(const char *path) {
    char lock_path[PATH_MAX];
    int n = snprintf(lock_path, sizeof(lock_path), "%s%s", path,
                     JTS_RING_WRITER_LOCK_SUFFIX);
    if (n < 0 || (size_t)n >= sizeof(lock_path)) {
        // snprintf sets no errno for truncation.
        errno = ENAMETOOLONG;
        return -2;
    }
    int fd = open(lock_path, O_RDWR | O_CREAT | O_CLOEXEC,
                  JTS_RING_OPEN_LOCK_MODE);
    if (fd < 0) return -2;
    // Heal a creator's restrictive umask, as acquire_open_lock does. It matters
    // more here: an out-of-unit first creator (a sudo aplay probe, an operator
    // shell) carries no UMask=0007, so the file lands 0640 under a different
    // uid, the writer gets EACCES forever after, and the -2 fail-open becomes
    // PERMANENT — the sticky bit stops it deleting the file, so only a reboot
    // clears it. A non-owner may get EPERM on an already-correct file.
    if (fchmod(fd, JTS_RING_OPEN_LOCK_MODE) < 0 && errno != EPERM) {
        int chmod_errno = errno;
        close(fd);
        errno = chmod_errno;
        return -2;
    }
    // BOUNDED WAIT, not fail-fast: a LIVE incumbent must refuse a competing
    // opener, but two processes racing through create-or-attach must serialize
    // and both succeed. The race holds the lock for a few syscalls; a playing
    // writer holds it for the life of the stream, and nothing in between
    // exists.
    //
    // The timeout is a latency parameter, not a safety one. A live incumbent
    // never releases the flock, so ANY finite deadline ends in a refusal.
    //
    // This lock is taken AFTER ring_mapping_open has spent its own wait, so a
    // fully contended open can spend ~1 s inside snd_pcm_prepare. A caller with
    // its own deadline must outlast the sum.
    //
    // RESIDUAL: the flock is found by PATHNAME. UNLINKING <ring>.writer.lock
    // while a writer holds it voids exclusivity SILENTLY: the incumbent keeps a
    // lock on an inode nothing can name, the next opener locks a fresh file,
    // and two live writers proceed with no log line. An `rm -rf` over the ring
    // directory does that, and it is why jasper/route/coupling.py unlinks a
    // stale ring file ALONE. NOTHING reports the state: writer_pid cannot show
    // it, because a second attach overwrites it. Find it by hand with
    // `ls -l /proc/*/fd`: two live pids whose fd names one <ring>.writer.lock,
    // one of them "(deleted)".
    //
    // The grouping reconciler's release barrier (jasper/multiroom/reconcile.py)
    // reads this lock from Python: it takes LOCK_EX|LOCK_NB and treats success
    // as "the old writer has released the ACTIVE ring". Keep the lock held for
    // the life of the mapping, or change the barrier in the same commit. It
    // never passes O_CREAT: see the fchmod heal above.
    uint64_t deadline = jts_ring_monotonic_ns() +
                        JTS_RING_OPEN_LOCK_WAIT_TIMEOUT_MS * 1000000ull;
    for (;;) {
        if (flock(fd, LOCK_EX | LOCK_NB) == 0) return fd;
        int lock_errno = errno;
        if (lock_errno != EWOULDBLOCK && lock_errno != EAGAIN &&
            lock_errno != EINTR) {
            close(fd);
            errno = lock_errno;
            return -2;
        }
        if (jts_ring_monotonic_ns() >= deadline) {
            close(fd);
            return -1;
        }
        open_lock_sleep();
    }
}

static void release_writer_lock(int *lock_fd) {
    if (!lock_fd || *lock_fd < 0) return;
    (void)flock(*lock_fd, LOCK_UN);
    close(*lock_fd);
    *lock_fd = -1;
}

// A pid with no heartbeat is dead: its owner stopped between the two stamps.
static int peer_is_live(uint64_t pid, uint64_t hb, uint64_t now_ns) {
    if (pid == 0 || hb == 0) return 0;
    // Saturating: a heartbeat stamped AFTER the caller sampled now_ns means age
    // 0, not an unsigned underflow that would make a live peer look dead.
    uint64_t age = (now_ns > hb) ? (now_ns - hb) : 0;
    return age < JTS_RING_WRITER_LIVENESS_TIMEOUT_NS;
}

// True iff a live FOREIGN writer already owns the ring. A stale one (a crashed
// writer, or a ring left by a previous boot) does NOT block us.
//
// SECONDARY to acquire_writer_lock, which also holds through a pause. It
// catches the case the lock cannot: a Rust `RingWriter` does not take the lock,
// so there the heartbeat is the only signal. The own-pid exemption covers a
// process whose pid is in a header it holds no C lock for.
static int foreign_writer_is_live(const jts_ring_header_t *h, uint64_t now_ns) {
    uint64_t pid = atomic_load_explicit(&h->writer_pid, memory_order_relaxed);
    uint64_t hb = atomic_load_explicit(&h->writer_heartbeat_ns, memory_order_relaxed);
    return pid != (uint64_t)getpid() && peer_is_live(pid, hb, now_ns);
}

int jts_ring_writer_open(const char *path, const jts_ring_geometry_t *expected,
                         jts_ring_writer_t *out) {
    memset(out, 0, sizeof(*out));
    out->fd = -1;
    // memset leaves this 0, which is a VALID fd (stdin): close() would take
    // stdin down on the first teardown.
    out->writer_lock_fd = -1;

    ring_mapping_t mapping;
    int rc = ring_mapping_open(path, expected, RING_ROLE_WRITER, &mapping);
    if (rc != 0) return rc;

    jts_ring_header_t *h0 = (jts_ring_header_t *)mapping.base;

    // SPSC GUARD, WRITER HALF. It runs AFTER the mmap but BEFORE any stamp, so
    // a refused open leaves the incumbent's writer_epoch / writer_pid /
    // write_seq alone. The device names are public: any user's `aplay -D` can
    // open one, and without this guard its silence would interleave into live
    // music. The heartbeat half has the best-effort limits in
    // foreign_reader_is_live.
    //
    // The lock is taken OUTSIDE the open transaction: ring_mapping_open
    // releases `<path>.open.lock` before it returns. Nesting the two would
    // close that window but take two locks in an order the reader path does not
    // take, which can deadlock. An opener inside the window is itself in the
    // open transaction, so it cannot tear the file.
    int writer_lock_fd = acquire_writer_lock(path);
    if (writer_lock_fd == -1) {
        fprintf(stderr,
                "event=jts_ring.writer.busy path=%s reason=writer_lock_held\n",
                path);
        ring_mapping_close(&mapping);
        return -EBUSY;
    }
    if (writer_lock_fd == -2) {
        // FAIL-OPEN, and therefore LOUD: this ring keeps only the heartbeat
        // guard, so a second writer can attach beside a PAUSED incumbent.
        // Refusing would take a writer down over a lock file.
        fprintf(stderr,
                "event=jts_ring.writer.lock_unavailable path=%s errno=%d "
                "(proceeding WITHOUT fd-scoped exclusivity; a paused incumbent "
                "is no longer protected — check %s%s ownership/mode)\n",
                path, errno, path, JTS_RING_WRITER_LOCK_SUFFIX);
    }
    // The heartbeat test catches a Rust writer, which holds no lock.
    if (foreign_writer_is_live(h0, jts_ring_monotonic_ns())) {
        uint64_t other = atomic_load_explicit(&h0->writer_pid, memory_order_relaxed);
        fprintf(stderr,
                "event=jts_ring.writer.busy path=%s existing_writer_pid=%llu "
                "reason=heartbeat_live\n",
                path, (unsigned long long)other);
        release_writer_lock(&writer_lock_fd);
        ring_mapping_close(&mapping);
        return -EBUSY;
    }

    writer_take_mapping(out, &mapping);
    out->writer_lock_fd = writer_lock_fd >= 0 ? writer_lock_fd : -1;

    jts_ring_header_t *h = hdr(out);
    out->write_seq = atomic_load_explicit(&h->write_seq, memory_order_acquire);
    uint64_t epoch = atomic_load_explicit(&h->writer_epoch, memory_order_acquire);
    atomic_store_explicit(&h->writer_epoch, epoch + 1, memory_order_release);
    atomic_store_explicit(&h->writer_pid, (uint64_t)getpid(), memory_order_relaxed);
    atomic_store_explicit(&h->writer_heartbeat_ns, jts_ring_monotonic_ns(),
                          memory_order_relaxed);
    return 0;
}

static int reader_is_live(const jts_ring_header_t *h, uint64_t now_ns) {
    uint64_t pid = atomic_load_explicit(&h->reader_pid, memory_order_relaxed);
    uint64_t hb = atomic_load_explicit(&h->reader_heartbeat_ns, memory_order_relaxed);
    return peer_is_live(pid, hb, now_ns);
}

jts_ring_publish_result_t jts_ring_writer_publish(jts_ring_writer_t *w,
                                                  const void *slot) {
    jts_ring_header_t *h = hdr(w);
    uint64_t now = jts_ring_monotonic_ns();
    atomic_store_explicit(&h->writer_heartbeat_ns, now, memory_order_relaxed);

    uint64_t wseq = w->write_seq;
    int waited = 0;
    int dropped_oldest = 0;
    for (;;) {
        uint64_t rseq = atomic_load_explicit(&h->read_seq, memory_order_acquire);
        if (wseq - rseq < (uint64_t)w->geometry.n_slots) {
            break;
        }
        // Full. If no live reader, FREE-RUN: advance read_seq on the absent
        // reader's behalf and publish over the OLDEST slot. This keeps
        // occupancy bounded at n_slots, so hw_ptr advances with appl_frames and
        // ALSA's `avail` never sticks at 0; otherwise the writer blocks forever
        // on a pointer that cannot move. A reader that reattaches discards this
        // advance: attach resyncs read_seq = write_seq. A reader that wedged
        // past the liveness window and then resumes can store read_seq from its
        // stale mirror at the same time as this store. That costs at most one
        // torn slot and heals on its next read; see "Torn-write safety" in
        // rust/jasper-ring/src/lib.rs.
        if (!reader_is_live(h, jts_ring_monotonic_ns())) {
            atomic_store_explicit(&h->read_seq, rseq + 1, memory_order_release);
            w->drop_no_reader++;
            dropped_oldest = 1;
            break;
        }
        if (waited == 0) w->full_waits++;
        if (++waited > JTS_RING_MAX_FULL_WAIT_TICKS) {
            // The reader heartbeats but never advances: drop rather than stall
            // Camilla without bound.
            w->drop_no_reader++;
            return JTS_RING_PUBLISH_DROPPED;
        }
        clamped_nanosleep(w->geometry.period_frames);
        // Keep the heartbeat fresh while we wait so the reader sees us alive.
        atomic_store_explicit(&h->writer_heartbeat_ns, jts_ring_monotonic_ns(),
                              memory_order_relaxed);
    }

    // Release on write_seq orders the payload stores before it.
    uint32_t slot_index = (uint32_t)(wseq % (uint64_t)w->geometry.n_slots);
    memcpy(slot_ptr(w, slot_index), slot, w->slot_bytes);
    uint64_t next = wseq + 1;
    atomic_store_explicit(&h->write_seq, next, memory_order_release);
    w->write_seq = next;
    // The payload is in the ring, but no live reader takes this lap, so it is
    // not a published slot.
    if (dropped_oldest) {
        return JTS_RING_PUBLISH_DROPPED;
    }
    w->published_slots++;
    return JTS_RING_PUBLISH_OK;
}

uint64_t jts_ring_writer_occupancy_slots(const jts_ring_writer_t *w) {
    const jts_ring_header_t *h = (const jts_ring_header_t *)w->base;
    uint64_t rseq = atomic_load_explicit(&h->read_seq, memory_order_acquire);
    return w->write_seq - rseq;
}

int jts_ring_writer_reader_is_live(const jts_ring_writer_t *w) {
    const jts_ring_header_t *h = (const jts_ring_header_t *)w->base;
    return reader_is_live(h, jts_ring_monotonic_ns());
}

int jts_ring_writer_can_accept(const jts_ring_writer_t *w) {
    const jts_ring_header_t *h = (const jts_ring_header_t *)w->base;
    uint64_t rseq = atomic_load_explicit(&h->read_seq, memory_order_acquire);
    uint64_t occ = w->write_seq - rseq;
    if (occ < (uint64_t)w->geometry.n_slots) return 1;
    // Full: with no live reader, publish free-run-drops at once, so still
    // accept.
    return reader_is_live(h, jts_ring_monotonic_ns()) ? 0 : 1;
}

void jts_ring_writer_close(jts_ring_writer_t *w) {
    if (!w || !w->base) return;
    jts_ring_header_t *h = hdr(w);
    // Not ours after another writer attached.
    uint64_t mine = (uint64_t)getpid();
    uint64_t cur = atomic_load_explicit(&h->writer_pid, memory_order_relaxed);
    if (cur == mine) {
        atomic_store_explicit(&h->writer_pid, 0, memory_order_relaxed);
    }
    munmap(w->base, w->map_len);
    if (w->fd >= 0) close(w->fd);
    w->base = NULL;
    w->fd = -1;
    // Release LAST: a waiting writer must not attach to a header this one is
    // still tearing down.
    release_writer_lock(&w->writer_lock_fd);
}

// Reader core (Ring A capture).

static jts_ring_header_t *rdr_hdr(const jts_ring_reader_t *r) {
    return (jts_ring_header_t *)r->base;
}

// True iff a live FOREIGN reader already owns the ring. A stale one (a crashed
// arecord) does NOT block us, and neither does our own pid (re-prepare of the
// same process).
//
// BEST-EFFORT, NOT A HARD MUTEX: two readers that both pass this check before
// either stamps its pid would both proceed (there is no compare-and-swap on
// reader_pid), and pid reuse could fool the close guard's `cur == mine` test.
// CamillaDSP is the only controlled capture opener.
static int foreign_reader_is_live(const jts_ring_header_t *h, uint64_t now_ns) {
    uint64_t pid = atomic_load_explicit(&h->reader_pid, memory_order_relaxed);
    uint64_t hb = atomic_load_explicit(&h->reader_heartbeat_ns, memory_order_relaxed);
    return pid != (uint64_t)getpid() && peer_is_live(pid, hb, now_ns);
}

int jts_ring_reader_open(const char *path, const jts_ring_geometry_t *expected,
                         jts_ring_reader_t *out) {
    memset(out, 0, sizeof(*out));
    out->fd = -1;

    ring_mapping_t mapping;
    int rc = ring_mapping_open(path, expected, RING_ROLE_READER, &mapping);
    if (rc != 0) return rc;

    jts_ring_header_t *h = (jts_ring_header_t *)mapping.base;

    // SPSC GUARD: AFTER the mmap but BEFORE stamping our pid, so a refused open
    // leaves the incumbent's read_seq / reader_pid alone.
    if (foreign_reader_is_live(h, jts_ring_monotonic_ns())) {
        uint64_t other = atomic_load_explicit(&h->reader_pid, memory_order_relaxed);
        fprintf(stderr,
                "event=jts_ring.reader.busy path=%s existing_reader_pid=%llu\n",
                path, (unsigned long long)other);
        ring_mapping_close(&mapping);
        return -EBUSY;
    }

    reader_take_mapping(out, &mapping);
    h = rdr_hdr(out);

    // Drops <= n_slots stale slots; Release so the writer's space check is
    // correct.
    uint64_t wseq = atomic_load_explicit(&h->write_seq, memory_order_acquire);
    out->read_seq = wseq;
    atomic_store_explicit(&h->read_seq, wseq, memory_order_release);
    out->last_epoch = atomic_load_explicit(&h->writer_epoch, memory_order_acquire);
    atomic_store_explicit(&h->reader_pid, (uint64_t)getpid(), memory_order_relaxed);
    atomic_store_explicit(&h->reader_heartbeat_ns, jts_ring_monotonic_ns(),
                          memory_order_relaxed);
    out->saw_filled = 0;
    return 0;
}

// A reader that wedged past the liveness window falls behind while the writer
// free-runs drop-oldest: go to the tip, never read a slot the writer may be
// mid-overwriting. It fires only once the writer has lapped the reader, so it
// never discards readable data.
static void reader_resync_if_overrun(jts_ring_reader_t *r) {
    jts_ring_header_t *h = rdr_hdr(r);
    uint64_t wseq = atomic_load_explicit(&h->write_seq, memory_order_acquire);
    if (wseq - r->read_seq > (uint64_t)r->geometry.n_slots) {
        r->read_seq = wseq;
        atomic_store_explicit(&h->read_seq, wseq, memory_order_release);
        r->reader_resyncs++;
    }
}

jts_ring_slot_read_t jts_ring_reader_consume(jts_ring_reader_t *r, void *out) {
    jts_ring_header_t *h = rdr_hdr(r);
    uint64_t now = jts_ring_monotonic_ns();
    // On empty reads too: a heartbeat only on filled reads would make a
    // legitimately-empty reader look dead, and the writer would free-run-drop.
    atomic_store_explicit(&h->reader_heartbeat_ns, now, memory_order_relaxed);

    uint64_t epoch = atomic_load_explicit(&h->writer_epoch, memory_order_acquire);
    if (epoch != r->last_epoch) {
        r->last_epoch = epoch;
        r->epoch_resets++;
    }

    reader_resync_if_overrun(r);

    uint64_t wseq = atomic_load_explicit(&h->write_seq, memory_order_acquire);
    uint64_t rr = r->read_seq;

    if (wseq == rr) {
        // Split startup priming from steady-state slips.
        memset(out, 0, r->slot_bytes);
        if (r->saw_filled) {
            r->empty_reads++;
        } else {
            r->startup_empty_reads++;
        }
        return JTS_RING_SLOT_EMPTY;
    }

    // The Acquire load of write_seq above ordered the payload stores before
    // this read.
    uint32_t slot_index = (uint32_t)(rr % (uint64_t)r->geometry.n_slots);
    const uint8_t *base = (const uint8_t *)r->base;
    const void *slot = base + JTS_RING_HEADER_BYTES + (size_t)slot_index * r->slot_bytes;
    memcpy(out, slot, r->slot_bytes);

    // Release so the copy-out cannot move after the writer sees the slot as
    // free.
    uint64_t next = rr + 1;
    r->read_seq = next;
    atomic_store_explicit(&h->read_seq, next, memory_order_release);

    r->saw_filled = 1;
    r->frames_read_slots++;
    return JTS_RING_SLOT_FILLED;
}

uint64_t jts_ring_reader_occupancy_slots(const jts_ring_reader_t *r) {
    const jts_ring_header_t *h = (const jts_ring_header_t *)r->base;
    uint64_t wseq = atomic_load_explicit(&h->write_seq, memory_order_acquire);
    return wseq - r->read_seq;
}

static int writer_is_live(const jts_ring_header_t *h, uint64_t now_ns) {
    uint64_t pid = atomic_load_explicit(&h->writer_pid, memory_order_relaxed);
    uint64_t hb = atomic_load_explicit(&h->writer_heartbeat_ns, memory_order_relaxed);
    return peer_is_live(pid, hb, now_ns);
}

void jts_ring_reader_close(jts_ring_reader_t *r) {
    if (!r || !r->base) return;
    jts_ring_header_t *h = rdr_hdr(r);
    // A later reader that stamped its own pid must keep its presence.
    uint64_t mine = (uint64_t)getpid();
    uint64_t cur = atomic_load_explicit(&h->reader_pid, memory_order_relaxed);
    if (cur == mine) {
        atomic_store_explicit(&h->reader_pid, 0, memory_order_relaxed);
    }
    munmap(r->base, r->map_len);
    if (r->fd >= 0) close(r->fd);
    r->base = NULL;
    r->fd = -1;
}

// WALL-CLOCK PACED: one period at most, and only after one period of REAL time
// since the last. Without that pacing an unpaced consumer (arecord re-polls
// immediately) drains fabricated silence at multiples of realtime, so a writer
// that returns mid-capture finds its audio window already consumed as silence
// and no live reader.
//
// THE PACING ERROR IS IN THE SAFE (SLOW) DIRECTION. `now_ns` is sampled only on
// a wake, and last_silence_ns re-anchors to that wake and not to the ideal
// period boundary, so silence runs slightly SLOW of realtime (measured ~14% at
// the period/4 cadence: 4 s of silence ~= 4.66 s wall). Slow silence never
// over-drains. Do NOT advance last_silence_ns past `now_ns` to catch up: the
// fast direction consumes a returning writer's real audio as silence.
void jts_ring_capture_service(jts_ring_capture_t *c, jts_ring_reader_t *r, uint64_t now_ns) {
    const uint32_t period_frames = r->geometry.period_frames;
    // SELF-HEAL an out-of-range occupancy here, not only in consume: at avail 0
    // alsa-lib never calls transfer, so consume's own resync never runs and a
    // reader that stalled past the 2 s liveness window stays silent for good
    // against a LIVE writer.
    reader_resync_if_overrun(r);
    int writer_live = writer_is_live(rdr_hdr(r), now_ns);
    // Bounded in case the resync above raced a further writer advance.
    uint64_t occ = jts_ring_capture_occupancy_bounded(jts_ring_reader_occupancy_slots(r),
                                                      r->geometry.n_slots);
    int real_empty = (occ == 0) && (c->stage_frames == 0);
    if (writer_live || !real_empty || c->pending_silence_frames >= period_frames) return;
    // The first period after real data arms immediately so there is no period of
    // dead air.
    if (c->last_silence_ns == 0 ||
        now_ns - c->last_silence_ns >= jts_ring_period_ns(period_frames, JTS_RING_RATE_HZ)) {
        c->pending_silence_frames = period_frames;
        c->last_silence_ns = now_ns;
    }
}

// Refill the empty stage with one slot. Returns 0 if there is nothing to serve.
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
static int capture_refill(jts_ring_capture_t *c, jts_ring_reader_t *r) {
    const uint32_t period_frames = r->geometry.period_frames;
    if (c->pending_silence_frames >= period_frames) {
        // Nothing else clears the stage, which still holds the previous slot's
        // audio.
        memset(c->stage, 0, r->slot_bytes);
        c->pending_silence_frames -= period_frames;
        c->silence_periods++;
    } else if (jts_ring_reader_consume(r, c->stage) == JTS_RING_SLOT_FILLED) {
        // Real data flowed: let a later writer-death gap arm its FIRST silence
        // period immediately.
        c->last_silence_ns = 0;
    } else {
        return 0;
    }
    c->stage_frames = period_frames;
    return 1;
}

size_t jts_ring_capture_read(jts_ring_capture_t *c, jts_ring_reader_t *r, void *dst,
                             size_t frames) {
    const size_t period_frames = r->geometry.period_frames;
    const size_t frame_bytes = r->slot_bytes / period_frames;
    size_t delivered = 0;
    while (delivered < frames) {
        if (c->stage_frames == 0 && !capture_refill(c, r)) break;
        size_t origin = period_frames - c->stage_frames; // frames already read
        size_t want = frames - delivered;
        size_t take = want < c->stage_frames ? want : c->stage_frames;
        memcpy((uint8_t *)dst + delivered * frame_bytes, c->stage + origin * frame_bytes,
               take * frame_bytes);
        c->stage_frames -= take;
        delivered += take;
    }
    return delivered;
}
