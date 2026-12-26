#!/usr/bin/env bash

# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

# The jts_ring transport (ADR-0100, docs/audio-paths.md): the ALSA ioplug, its
# conf.d PCMs and the /dev/shm directories. For deploy/install.sh.

JTS_RING_IOPLUG_SO="libasound_module_pcm_jts_ring.so"
# The Debian arm64 directory that alsa-lib dlopen()s plugins from.
JTS_RING_ALSA_PLUGIN_DIR="${JTS_RING_ALSA_PLUGIN_DIR:-/usr/lib/aarch64-linux-gnu/alsa-lib}"
# Read by jasper.route.ring_assets.
JTS_RING_IOPLUG_PROVENANCE="${JTS_RING_IOPLUG_PROVENANCE:-/var/lib/jasper/ring-ioplug.provenance}"

# A failed build warns and does not fail the install: it is often one short of
# memory, and an aborted install cannot deliver its own fix. The old plugin
# stays, because no plugin is no sound. The revoked record makes the failure
# visible in the doctor.
build_install_jts_ring_ioplug() {
    local cache_dir="${1:-/var/cache/jts-ring-ioplug-build}"
    local so_dest="${JTS_RING_ALSA_PLUGIN_DIR}/${JTS_RING_IOPLUG_SO}"
    local built_so="${cache_dir}/${JTS_RING_IOPLUG_SO}"

    local key
    key="$(source_build_key "${REPO_DIR}/c/jts-ring-ioplug" "$(cc --version 2>/dev/null || true)")"
    if artifact_is_current "${built_so}" "${key}"; then
        echo "  jts_ring ioplug: sources and compiler are unchanged; no build"
    else
        park_units_before_build
        echo "  building jts_ring ALSA ioplug (C)..."
        mkdir -p "${cache_dir}"
        rsync -a --delete "${REPO_DIR}/c/jts-ring-ioplug/" "${cache_dir}/"
        chown -R "${BUILD_USER}:${BUILD_USER}" "${cache_dir}"
        rm -f "${built_so}"
        if ! run_contained_build "jts-ring-ioplug" -- \
                sudo -u "${BUILD_USER}" -H bash -c "cd '${cache_dir}' && make plugin" \
                || [[ ! -f "${built_so}" ]]; then
            revoke_ring_ioplug_provenance
            echo "  WARN: jts_ring ioplug build failed; the installed plugin, if any, stays. See 'ring ioplug provenance' in jasper-doctor" >&2
            return 0
        fi
        stamp_artifact "${built_so}" "${key}"
    fi

    [[ -d "${JTS_RING_ALSA_PLUGIN_DIR}" ]] || install -d -m 0755 "${JTS_RING_ALSA_PLUGIN_DIR}"
    install_file_atomic -m 0644 -o root -g root "${built_so}" "${so_dest}"
    echo "  -> installed ${so_dest}"
    record_ring_ioplug_provenance "$(sha256sum "${so_dest}" | awk '{print $1}')"
}

# A record and not a probe: on a playing box the plugin's single-reader guard
# answers a probe with EBUSY. The sha ties the claim to one binary.
record_ring_ioplug_provenance() {
    local sha="$1"
    # `install -d -m` changes the mode of an existing directory, here STATE_DIR.
    [[ -d "${JTS_RING_IOPLUG_PROVENANCE%/*}" ]] || install -d -m 0755 "${JTS_RING_IOPLUG_PROVENANCE%/*}"
    local tmp="${JTS_RING_IOPLUG_PROVENANCE}.tmp.$$"
    {
        echo "# Written by deploy/lib/install/ring-platform.sh. Do not edit: redeploy."
        echo "JTS_RING_IOPLUG_SHA256=${sha}"
    } >"${tmp}"
    chmod 0644 "${tmp}"
    mv -f "${tmp}" "${JTS_RING_IOPLUG_PROVENANCE}"
    echo "  -> recorded ioplug provenance at ${JTS_RING_IOPLUG_PROVENANCE}"
}

revoke_ring_ioplug_provenance() {
    rm -f "${JTS_RING_IOPLUG_PROVENANCE}"
}

install_jts_ring_conf_assets() {
    _install_file_rows \
        "0644 deploy/alsa/conf.d/60-jts-ring.conf /etc/alsa/conf.d/60-jts-ring.conf" \
        "0644 deploy/alsa/conf.d/62-jts-ring-grouping.conf /etc/alsa/conf.d/62-jts-ring-grouping.conf" \
        "0644 deploy/alsa/conf.d/63-jts-ring-dac-content.conf /etc/alsa/conf.d/63-jts-ring-dac-content.conf" \
        "0644 deploy/tmpfiles/jts-ring.conf /etc/tmpfiles.d/jts-ring.conf" \
        "0644 deploy/tmpfiles/jts-volume.conf /etc/tmpfiles.d/jts-volume.conf"
    # A failure here heals at the next boot.
    local reason
    if ! reason="$(systemd-tmpfiles --create --prefix=/dev/shm/jts-ring --prefix=/dev/shm/jts-volume 2>&1)"; then
        echo "  WARN: a /dev/shm directory waits for the next boot: ${reason//$'\n'/ }" >&2
    fi
    echo "  Installed the jts_ring PCM definitions, /dev/shm/jts-ring and /dev/shm/jts-volume"
}

install_jts_ring_platform() {
    build_install_jts_ring_ioplug
    install_jts_ring_conf_assets
}

# Only after every core-graph unit stopped. The lock files stay: every opener
# serializes on the same inode.
remove_stale_jts_ring_data_files() {
    rm -f \
        /dev/shm/jts-ring/program.ring \
        /dev/shm/jts-ring/content.ring \
        /dev/shm/jts-ring/active-content.ring \
        /dev/shm/jts-ring/dac-content.ring
}
