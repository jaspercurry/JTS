#!/usr/bin/env bash

# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

# Build and install of the Rust daemons, for deploy/install.sh.

FANIN_BIN="/opt/jasper/bin/jasper-fanin"
OUTPUTD_BIN="/opt/jasper/bin/jasper-outputd"

# Fat LTO does not fit in 1 GB. opt-level stays at 2 or more: unoptimised,
# jasper-fanin takes 24% of a Zero 2 W core for five idle lanes.
rust_cargo_build_env() {
    low_memory_host || return 0
    printf '%s\n' \
        "CARGO_BUILD_JOBS=1" \
        "CARGO_PROFILE_RELEASE_LTO=false" \
        "CARGO_PROFILE_RELEASE_CODEGEN_UNITS=16" \
        "CARGO_PROFILE_RELEASE_OPT_LEVEL=2"
}

# Bump it when a staging change must throw Cargo's fingerprints away.
RUST_BUILD_CACHE_FORMAT=2

# Cargo compares mtimes: changed content gets a new one (no rsync -t), and
# unchanged content keeps its own.
stage_rust_crate() {
    local from="$1"
    local to="$2"
    rsync -rlpgoD --checksum --delete \
        --exclude='target/' \
        --exclude='/.jts-build-cache-format' \
        "${from}/" "${to}/"
}

rust_build_cache_reset_if_stale_format() {
    local cache_dir="$1"
    local name="$2"
    local marker="${cache_dir}/.jts-build-cache-format"
    local have=""
    if [[ -f "${marker}" ]]; then
        have="$(<"${marker}")"
    fi
    if [[ "${have}" != "${RUST_BUILD_CACHE_FORMAT}" ]]; then
        echo "  ${name}: build-cache format '${have:-none}' != '${RUST_BUILD_CACHE_FORMAT}'; clearing workspace target (one-time full rebuild)"
        rm -rf "${cache_dir}/target"
        printf '%s\n' "${RUST_BUILD_CACHE_FORMAT}" >"${marker}"
    fi
}

# build_install_rust_daemon <package> [cache dir]
build_install_rust_daemon() {
    local name="$1"
    local cache_dir="${2:-/var/cache/jasper-rust-build}"
    local bin_dest="/opt/jasper/bin/${name}"
    local built_bin="${cache_dir}/target/release/${name}"

    if [[ "${name}" == "jasper-fanin" ]]; then
        bin_dest="${FANIN_BIN}"
    elif [[ "${name}" == "jasper-outputd" ]]; then
        bin_dest="${OUTPUTD_BIN}"
    fi

    local -a cargo_env=()
    local cargo_arg key
    while IFS= read -r cargo_arg; do
        cargo_env+=("${cargo_arg}")
    done < <(rust_cargo_build_env)
    key="$(source_build_key "${REPO_DIR}/rust" "${RUST_BUILD_CACHE_FORMAT}" \
        "$(rustc -vV 2>/dev/null || true)" ${cargo_env[@]+"${cargo_env[@]}"})"
    if artifact_is_current "${built_bin}" "${key}"; then
        echo "  ${name}: sources and compiler are unchanged; no build"
    else
        park_units_before_build
        echo "  building ${name} (Rust daemon)..."
        mkdir -p "${cache_dir}"
        chown "${BUILD_USER}:${BUILD_USER}" "${cache_dir}"
        rust_build_cache_reset_if_stale_format "${cache_dir}" "${name}"
        rm -f "${built_bin}.jts-key"
        stage_rust_crate "${REPO_DIR}/rust" "${cache_dir}"
        chown -R "${BUILD_USER}:${BUILD_USER}" "${cache_dir}"
        if [[ "${#cargo_env[@]}" -gt 0 ]]; then
            echo "  ${name}: low-memory Rust build profile active ($(host_memtotal_kb) kB RAM; ${cargo_env[*]})"
        fi
        run_contained_build "${name}" -- \
            sudo -u "${BUILD_USER}" -H env ${cargo_env[@]+"${cargo_env[@]}"} bash -c "cd '${cache_dir}' && cargo build --package '${name}' --release --locked --quiet" \
            || { echo "  ${name} build failed; see cargo output above"; return 1; }
        if [[ ! -x "${built_bin}" ]]; then
            echo "  ERROR: cargo build finished but ${built_bin} is missing" >&2
            return 1
        fi
        stamp_artifact "${built_bin}" "${key}"
    fi

    mkdir -p "$(dirname "${bin_dest}")"
    install_file_atomic -m 0755 -o root -g root "${built_bin}" "${bin_dest}"
    echo "  -> installed ${bin_dest} ($(du -h "${bin_dest}" | cut -f1))"
}

build_install_jasper_fanin() {
    build_install_rust_daemon "jasper-fanin"
}

build_install_jasper_outputd() {
    build_install_rust_daemon "jasper-outputd"
}
