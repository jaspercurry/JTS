#!/usr/bin/env bash

# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

# Package and pinned source-archive dependencies for deploy/install.sh.

fetch_verified_source_archive() {
    # Replace ${dest_dir} only after a good download, hash and extract.
    local url="$1"
    local expected_sha="$2"
    local dest_dir="$3"
    local label="$4"
    local tmpdir archive staging

    tmpdir="$(mktemp -d)"
    archive="${tmpdir}/source.tar.gz"
    staging="${tmpdir}/extracted"

    echo "    fetching ${label} source archive"
    echo "    from: ${url}"
    curl -fsSL --retry 3 --retry-connrefused --max-time 300 \
        -o "${archive}" "${url}"
    echo "${expected_sha}  ${archive}" | sha256sum -c -
    mkdir -p "${staging}"
    tar -xzf "${archive}" -C "${staging}" --strip-components=1
    rm -rf "${dest_dir}"
    mkdir -p "$(dirname "${dest_dir}")"
    mv "${staging}" "${dest_dir}"
    rm -rf "${tmpdir}"
}

# Is binary `$1` the one from the pinned archive with sha256 `$2`? The stamp
# beside it says so. A binary with no stamp is adopted when it reports version
# `$3` to the flag `$4`.
pinned_binary_current() {
    [[ -x "$1" ]] || return 1
    if [[ ! -e "$1.jts-pin" ]]; then
        [[ "$("$1" "$4" 2>&1 || true)" == *"$3"* ]] || return 1
        stamp_pinned_binary "$1" "$2"
    fi
    [[ "$(<"$1.jts-pin")" == "$2" ]]
}

stamp_pinned_binary() {
    printf '%s\n' "$2" >"$1.jts-pin"
}

_install_renderer_native_deps() {
    # Raspberry Pi OS Lite has mDNS resolution only: avahi-daemon publishes
    # <hostname>.local and the _jasper-control._tcp service.
    apt-get install -y --no-install-recommends \
        autoconf automake libtool pkg-config \
        libpopt-dev libconfig-dev libavahi-client-dev \
        libssl-dev libsoxr-dev libplist-dev libsodium-dev \
        libgcrypt20-dev uuid-dev libmbedtls-dev libglib2.0-dev \
        libavutil-dev libavcodec-dev libavformat-dev libswresample-dev \
        xxd libplist-utils \
        bluez-alsa-utils rfkill avahi-daemon avahi-utils
}

install_deps() {
    apt-get update
    apt-get install -y --no-install-recommends \
        python3 python3-venv python3-dev \
        build-essential libasound2-dev libasound2 portaudio19-dev \
        libasound2-plugins \
        libsndfile1 curl ca-certificates rsync \
        dfu-util \
        nginx-light \
        dnsmasq-base \
        rustc cargo
    # dnsmasq-base and not dnsmasq, which would enable a global dnsmasq.service.
    # Without libasound2-plugins the rate_converter line of
    # deploy/alsa/asoundrc.jasper silently falls back to a linear resampler:
    # 12 dB less at 4-8 kHz, which hurts the AEC.

    _install_renderer_native_deps
}

install_streambox_deps() {
    apt-get update
    apt-get install -y --no-install-recommends \
        python3 python3-venv python3-dev \
        build-essential rustc cargo \
        libasound2-dev libasound2 portaudio19-dev \
        libasound2-plugins libsndfile1 \
        curl ca-certificates rsync \
        nginx-light \
        dnsmasq-base \
        snapclient snapserver

    _install_renderer_native_deps
}
