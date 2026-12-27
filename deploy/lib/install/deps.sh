#!/usr/bin/env bash

# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

# Package and pinned source-archive dependencies for deploy/install.sh.

# fetch_verified_file <url> <sha256> <destination>
fetch_verified_file() {
    echo "    fetching $1"
    curl -fsSL --retry 3 --retry-connrefused --max-time 300 -o "$3" "$1"
    echo "$2  $3" | sha256sum -c -
}

# fetch_verified_source_archive <url> <sha256> <destination directory>
fetch_verified_source_archive() {
    # Replace ${dest_dir} only after a good download, hash and extract.
    local dest_dir="$3" tmpdir archive staging

    tmpdir="$(mktemp -d)"
    archive="${tmpdir}/source.tar.gz"
    staging="${tmpdir}/extracted"

    fetch_verified_file "$1" "$2" "${archive}"
    mkdir -p "${staging}"
    tar -xzf "${archive}" -C "${staging}" --strip-components=1
    rm -rf "${dest_dir}"
    mkdir -p "$(dirname "${dest_dir}")"
    mv "${staging}" "${dest_dir}"
    rm -rf "${tmpdir}"
}

# Is binary `$1` the one from the pinned archive with sha256 `$2`? A binary with
# no stamp is adopted when it reports version `$3` to the flag `$4`.
pinned_binary_current() {
    [[ -x "$1" ]] || return 1
    if [[ ! -e "$1.jts-key" ]]; then
        [[ "$("$1" "$4" 2>&1 || true)" == *"$3"* ]] || return 1
        stamp_artifact "$1" "$2"
    fi
    artifact_is_current "$1" "$2"
}

# build_pinned_source <directory> <name> <url> <sha256> <configure argument>...
build_pinned_source() {
    local dir="$1" name="$2" url="$3" sha="$4"
    shift 4
    echo "Building ${name} from source..."
    fetch_verified_source_archive "${url}" "${sha}" "${dir}"
    park_units_before_build
    (
        cd "${dir}" || exit 1
        autoreconf -fi
        ./configure "$@"
        run_contained_build "${name}" -- make -j"$(build_sandbox_jobs)"
    )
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
    # Every board gets the updates of these packages only here, at a deploy:
    # mask_distro_background_units masks the apt timers on all of them.
    #
    # A full speaker gets Snapcast on its first grouping opt-in
    # (jasper.multiroom.provision).
    local -a profile_packages=(dfu-util)
    [[ "$1" == full ]] || profile_packages=(snapclient snapserver)
    apt-get update
    # A cut dpkg run makes apt refuse each install. The second command finishes a
    # cut unpack, whose dependencies are not there yet.
    dpkg --configure -a --force-confold || apt-get install -y --fix-broken
    apt-get install -y --no-install-recommends \
        python3 python3-venv python3-dev \
        build-essential libasound2-dev libasound2 portaudio19-dev \
        libasound2-plugins \
        libsndfile1 curl ca-certificates rsync \
        nginx-light \
        dnsmasq-base \
        rustc cargo \
        "${profile_packages[@]}"
    # dnsmasq-base and not dnsmasq, which would enable a global dnsmasq.service.
    # Without libasound2-plugins the rate_converter line of
    # deploy/alsa/asoundrc.jasper silently falls back to a linear resampler:
    # 12 dB less at 4-8 kHz, which hurts the AEC.

    _install_renderer_native_deps
    # apt-get never deletes a downloaded package itself.
    apt-get clean
}
