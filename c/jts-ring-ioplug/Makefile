# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0
#
# JTS Ring B — ALSA ioplug + writer core Makefile.
#
# Targets:
#   make test    — build + run the host core unit test (NO ALSA; any host).
#   make plugin  — build the ALSA ioplug .so (Pi/Linux ONLY; needs alsa-lib).
#   make clean
#
# The host-safe target (test) never links libasound, so it builds on
# macOS + Linux. `plugin` needs alsa-lib; deploy/lib/install/ring-platform.sh
# runs `make plugin` on the Pi and installs the .so itself.

CC ?= cc
# -std=c11 keeps the language strict (no silent GNU language extensions), but
# _GNU_SOURCE is required for the POSIX/GNU LIBRARY symbols the core uses under
# glibc's strict-c11 feature-macro gating: clock_gettime/CLOCK_MONOTONIC,
# nanosleep, ftruncate, O_CLOEXEC, PATH_MAX. It also resolves alsa-lib's
# global.h `struct timespec` fallback redefinition (glibc's is hidden without
# it under bare -std=c11). macOS exposes these by default, so the host targets
# built even without it; the Pi's glibc does not — `make plugin` failed with
# "implicit declaration of ftruncate" / "O_CLOEXEC undeclared" before this.
CFLAGS ?= -std=c11 -D_GNU_SOURCE -O2 -Wall -Wextra -Werror -fPIC
LDFLAGS ?=
# Host tests need a writable, portable owned root to exercise successful and
# failed torn-file reclamation without assuming Linux /dev/shm exists. The
# test-only build reads its per-process root from JTS_RING_TEST_OWNED_DIR;
# the plugin build compiles out that override entirely.
TEST_CPPFLAGS ?= -DJTS_RING_TESTING

PLUGIN_SO := libasound_module_pcm_jts_ring.so

CORE := jts_ring_shm.c

.PHONY: all test plugin clean

# Default: the host-safe target only (so `make` on a dev laptop just works).
all: test

# --- Host-safe (no ALSA) ---

test_ring_core: test_ring_core.c $(CORE) jts_ring_shm.h
	$(CC) $(CFLAGS) $(TEST_CPPFLAGS) -o $@ test_ring_core.c $(CORE)

test: test_ring_core
	./test_ring_core

# --- Pi-only (needs alsa-lib) ---

# -DPIC is load-bearing, not redundant with -fPIC: alsa/global.h keys
# SND_PCM_PLUGIN_SYMBOL on the PIC *preprocessor* macro (#ifdef PIC).
# -fPIC alone does not define it, so without -DPIC the macro expands to
# the static-build snd_dlsym_start registration path and the .so fails
# at dlopen with "undefined symbol: snd_dlsym_start". libtool passes
# -DPIC implicitly; hand-rolled Makefiles must do it themselves.
plugin: pcm_jts_ring.c $(CORE) jts_ring_shm.h
	$(CC) $(CFLAGS) -DPIC -shared -o $(PLUGIN_SO) pcm_jts_ring.c $(CORE) -lasound $(LDFLAGS)

# --- SPIKE: the Rust protocol behind a C ABI (host-safe) ---

RS_LIB := ../../rust/target/release/libjasper_ring_ffi.a
RS_LIBS := -lpthread -ldl -lm

$(RS_LIB): FORCE
	cd ../../rust && cargo build -p jasper-ring-ffi --release --locked --quiet

test_ring_ffi: test_ring_ffi.c $(CORE) jts_ring_shm.h jts_ring_rs.h $(RS_LIB)
	$(CC) $(CFLAGS) -o $@ test_ring_ffi.c $(CORE) $(RS_LIB) $(RS_LIBS)

test-ffi: test_ring_ffi
	./test_ring_ffi

# Linux only: how big a .so the Rust core makes, and what it exports.
RS_SYMS := writer_open writer_publish writer_occupancy_slots writer_reader_is_live \
	writer_can_accept writer_counters writer_close reader_open reader_consume \
	reader_resync_if_overrun reader_occupancy_slots reader_writer_is_live \
	reader_counters reader_close
ffi-probe: $(RS_LIB) plugin
	printf '{ global: jts_rs_*; local: *; };\n' > ffi_probe.map
	$(CC) -shared -o ffi_probe_open.so -Wl,--gc-sections $(foreach s,$(RS_SYMS),-Wl,-u,jts_rs_$(s)) $(RS_LIB) $(RS_LIBS)
	$(CC) -shared -o ffi_probe.so -Wl,--gc-sections -Wl,--version-script=ffi_probe.map $(foreach s,$(RS_SYMS),-Wl,-u,jts_rs_$(s)) $(RS_LIB) $(RS_LIBS)
	$(CC) $(CFLAGS) -shared -o c_core.so $(CORE)
	strip -o ffi_probe.stripped.so ffi_probe.so
	strip -o c_core.stripped.so c_core.so
	strip -o plugin.stripped.so $(PLUGIN_SO)
	ls -l $(PLUGIN_SO) plugin.stripped.so c_core.so c_core.stripped.so ffi_probe_open.so ffi_probe.so ffi_probe.stripped.so $(RS_LIB)
	echo "exported (no version script): $$(nm -D --defined-only ffi_probe_open.so | wc -l)"
	echo "exported (version script): $$(nm -D --defined-only ffi_probe.so | wc -l)"
	echo "glibc versions needed:"; objdump -T ffi_probe.so | grep -o 'GLIBC_[0-9.]*' | sort -uV | tail -3
	echo "plugin glibc versions:"; objdump -T $(PLUGIN_SO) | grep -o 'GLIBC_[0-9.]*' | sort -uV | tail -3
	echo "TLS / init in the Rust .so:"; readelf -S ffi_probe.so | grep -E 'tbss|tdata|init_array|fini_array' || true

FORCE:

clean:
	rm -f test_ring_core test_ring_ffi $(PLUGIN_SO)
