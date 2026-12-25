# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0
#
# Targets:
#   make test    — build + run the host core unit test (NO ALSA; any host).
#   make plugin  — build the ALSA ioplug .so (Pi/Linux ONLY; needs alsa-lib).
#                  deploy/lib/install/ring-platform.sh runs it on the Pi.
#   make clean

CC ?= cc
# _GNU_SOURCE: under bare -std=c11 the Pi's glibc hides clock_gettime,
# nanosleep, ftruncate, O_CLOEXEC and PATH_MAX, and alsa-lib's global.h
# redefines `struct timespec`. macOS exposes them all, so only `make plugin`
# shows the failure.
CFLAGS ?= -std=c11 -D_GNU_SOURCE -O2 -Wall -Wextra -Werror -fPIC
LDFLAGS ?=
# The test-only build reads its owned root from JTS_RING_TEST_OWNED_DIR, since a
# host may have no /dev/shm; the plugin build compiles that override out.
TEST_CPPFLAGS ?= -DJTS_RING_TESTING

PLUGIN_SO := libasound_module_pcm_jts_ring.so

CORE := jts_ring_shm.c

.PHONY: all test plugin clean

# Default: the host-safe target only.
all: test

# --- Host-safe (no ALSA) ---

test_ring_core: test_ring_core.c $(CORE) jts_ring_shm.h
	$(CC) $(CFLAGS) $(TEST_CPPFLAGS) -o $@ test_ring_core.c $(CORE)

test: test_ring_core
	./test_ring_core

# --- Pi-only (needs alsa-lib) ---

# -DPIC is not redundant with -fPIC: alsa/global.h keys SND_PCM_PLUGIN_SYMBOL on
# the PIC *preprocessor* macro, which -fPIC does not define. Without -DPIC the
# .so fails at dlopen with "undefined symbol: snd_dlsym_start".
plugin: pcm_jts_ring.c $(CORE) jts_ring_shm.h
	$(CC) $(CFLAGS) -DPIC -shared -o $(PLUGIN_SO) pcm_jts_ring.c $(CORE) -lasound $(LDFLAGS)

clean:
	rm -f test_ring_core $(PLUGIN_SO)
