#!/usr/bin/env bash

# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

# Every heavy installer build goes through run_contained_build: a build that runs
# out of memory must die itself, and never a live daemon. See ADR-0163.

# A C -O2 autotools compile (shairport-sync, nqptp) peaks at a few hundred MB.
BUILD_SANDBOX_KB_PER_JOB_C=400000
# Below this MemTotal a host builds with extra swap and the light Cargo profile,
# and with its daemons parked.
LOW_MEMORY_HOST_KB=1200000
BUILD_SWAP_SIZE_MB=2048
BUILD_SWAP_CREATED=0
BUILD_SWAP_PATH_ACTIVE=""

# MemTotal in kB; 0 when it cannot be read.
host_memtotal_kb() {
    local kb
    kb="$(awk '/^MemTotal:/ { print $2 + 0; exit }' \
        "${JASPER_MEMINFO_FILE:-/proc/meminfo}" 2>/dev/null || true)"
    printf '%s\n' "${kb:-0}"
}

low_memory_host() {
    local kb
    kb="$(host_memtotal_kb)"
    (( kb > 0 && kb < LOW_MEMORY_HOST_KB ))
}

# The `-j` for a C build here: MemTotal / budget, from 1 to the CPU count.
build_sandbox_jobs() {
    local jobs cpus
    jobs=$(( $(host_memtotal_kb) / BUILD_SANDBOX_KB_PER_JOB_C ))
    cpus="${JASPER_BUILD_NPROC:-$(nproc 2>/dev/null || echo 1)}"
    (( jobs <= cpus )) || jobs="${cpus}"
    (( jobs >= 1 )) || jobs=1
    printf '%s\n' "${jobs}"
}

# `<artifact>.jts-key` names the inputs of an installed or cached artifact, and its
# bytes: an installer that knows no stamps can replace the artifact alone.
_artifact_stamp() {
    printf '%s %s\n' "$2" "$(sha256sum <"$1" | cut -d' ' -f1)"
}

artifact_is_current() {
    [[ -e "$1" && "$(cat "$1.jts-key" 2>/dev/null)" == "$(_artifact_stamp "$@")" ]]
}

stamp_artifact() {
    _artifact_stamp "$@" >"$1.jts-key"
}

# The key of a source build: each file under `$1`, and the other arguments (the
# compiler and its settings).
source_build_key() {
    local dir="$1"
    shift
    {
        printf '%s\n' "$@"
        cd "${dir}" && find . -name target -prune -o -type f -print0 \
            | LC_ALL=C sort -z | xargs -0 sha256sum
    } | sha256sum | cut -d' ' -f1
}

_build_swap_cmd() {
    local name="$1"
    if command -v "${name}" >/dev/null 2>&1; then
        command -v "${name}"
    elif [[ -x "/sbin/${name}" ]]; then
        printf '/sbin/%s\n' "${name}"
    elif [[ -x "/usr/sbin/${name}" ]]; then
        printf '/usr/sbin/%s\n' "${name}"
    else
        return 1
    fi
}

setup_build_swap_if_needed() {
    low_memory_host || return 0

    local path="${JASPER_BUILD_SWAP_PATH:-/var/tmp/jasper-build.swap}"

    if grep -qsE "^${path//\//\\/}[[:space:]]" /proc/swaps 2>/dev/null; then
        _build_sandbox_log "swap_present" "path=${path} already active"
        return 0
    fi

    local swapon_cmd swapoff_cmd mkswap_cmd
    swapon_cmd="$(_build_swap_cmd swapon)" || {
        echo "  ERROR: swapon not found; cannot create low-memory build swap" >&2
        return 1
    }
    swapoff_cmd="$(_build_swap_cmd swapoff)" || {
        echo "  ERROR: swapoff not found; cannot safely clean build swap" >&2
        return 1
    }
    mkswap_cmd="$(_build_swap_cmd mkswap)" || {
        echo "  ERROR: mkswap not found; cannot create low-memory build swap" >&2
        return 1
    }

    install -d -m 0755 "$(dirname "${path}")"
    rm -f "${path}"
    if command -v fallocate >/dev/null 2>&1; then
        fallocate -l "${BUILD_SWAP_SIZE_MB}M" "${path}" 2>/dev/null \
            || dd if=/dev/zero of="${path}" bs=1M count="${BUILD_SWAP_SIZE_MB}" status=none
    else
        dd if=/dev/zero of="${path}" bs=1M count="${BUILD_SWAP_SIZE_MB}" status=none
    fi
    chmod 0600 "${path}"
    "${mkswap_cmd}" "${path}" >/dev/null
    # Ahead of the zram swap.
    "${swapon_cmd}" -p 200 "${path}"
    BUILD_SWAP_CREATED=1
    BUILD_SWAP_PATH_ACTIVE="${path}"
    _build_sandbox_log "swap_enabled" \
        "path=${path} size_mb=${BUILD_SWAP_SIZE_MB} mem_kb=$(host_memtotal_kb)"
}

cleanup_build_swap() {
    [[ "${BUILD_SWAP_CREATED:-0}" == "1" ]] || return 0
    local path="${BUILD_SWAP_PATH_ACTIVE:-}"
    [[ -n "${path}" ]] || return 0
    local swapoff_cmd
    if swapoff_cmd="$(_build_swap_cmd swapoff)"; then
        "${swapoff_cmd}" "${path}" >/dev/null 2>&1 \
            || _build_sandbox_log "swapoff_failed" "path=${path}"
    fi
    rm -f "${path}"
    BUILD_SWAP_CREATED=0
    BUILD_SWAP_PATH_ACTIVE=""
    _build_sandbox_log "swap_removed" "path=${path}"
}

# Call `$1` when it is defined, and never fail: a trap function under `set -e`
# stops at its first unguarded failing command (bash 5.2), and the unpark would
# then not run.
_call_if_defined() {
    declare -F "$1" >/dev/null 2>&1 || return 0
    "$@" || true
}

install_exit_cleanup() {
    # The installer's one EXIT trap. Record the outcome first, then restore the
    # source tree; swapoff before the unpark (it pulls pages back in), the
    # coupling fence only over a restored graph (#5470), and the accessory gate
    # last, when the graph is up again.
    local rc=$?
    _call_if_defined record_install_outcome "${rc}"
    _call_if_defined remove_staged_install_tree
    cleanup_build_swap || true
    _call_if_defined unpark_recorded_units
    _call_if_defined release_fanin_coupling_fence
    _call_if_defined clear_install_in_progress
    return "${rc}"
}

# The systemd-run properties of a contained build, one per line. `$1` = label.
build_sandbox_props() {
    local label="${1:-build}" kb
    kb="$(host_memtotal_kb)"
    # No OOMScoreAdjust: a --scope unit refuses it and the build fails (#922);
    # build_sandbox_oom_prefix sets it. No MemorySwapMax: a build may swap.
    printf '%s\n' \
        "--property=Description=JTS contained build: ${label}" \
        "--property=MemoryAccounting=yes" \
        "--property=CPUWeight=20" \
        "--property=IOWeight=20"
    # A soft limit. The rest is for PID 1, sshd and the running daemons.
    (( kb == 0 )) || printf '%s\n' "--property=MemoryHigh=$(( kb * 85 / 100 ))K"
    # Hard limits kill a slow or large compile that would finish: opt-in only.
    [[ -n "${JASPER_BUILD_SANDBOX_MEMORY_MAX:-}" ]] \
        && printf '%s\n' "--property=MemoryMax=${JASPER_BUILD_SANDBOX_MEMORY_MAX}"
    [[ -n "${JASPER_BUILD_SANDBOX_RUNTIME_MAX:-}" ]] \
        && printf '%s\n' "--property=RuntimeMaxSec=${JASPER_BUILD_SANDBOX_RUNTIME_MAX}"
    return 0
}

# The argv prefix that makes the build, and its children, the first OOM victim.
# Without choom the build runs with no bias.
build_sandbox_oom_prefix() {
    command -v choom >/dev/null 2>&1 || return 0
    printf '%s\n' choom -n 900 --
}

# One event line to stdout and to the journal, which survives a watchdog reboot.
_build_sandbox_log() {
    local event="$1" detail="$2"
    echo "  build-sandbox: ${detail}"
    logger -t jasper-install -- "event=build_sandbox.${event} ${detail}" 2>/dev/null || true
}

# Containment needs root and a running systemd. JASPER_BUILD_SANDBOX is the test
# seam: 1 forces it on, 0 off.
_build_sandbox_active() {
    case "${JASPER_BUILD_SANDBOX:-auto}" in
        0) return 1 ;;
        1) command -v systemd-run >/dev/null 2>&1 ;;
        *)
            [[ "${EUID:-$(id -u)}" -eq 0 ]] \
                && command -v systemd-run >/dev/null 2>&1 \
                && [[ -d /run/systemd/system ]]
            ;;
    esac
}

# run_contained_build <label> -- <cmd> [args...]
# The exit status is the command's own. A failed build is never run again.
run_contained_build() {
    local label="${1:-build}"
    shift || true
    [[ "${1:-}" == "--" ]] && shift

    if [[ $# -eq 0 ]]; then
        echo "  build-sandbox: run_contained_build '${label}' called with no command" >&2
        return 2
    fi

    if ! _build_sandbox_active; then
        _build_sandbox_log "uncontained" \
            "label=${label} reason=systemd-unavailable-or-disabled"
        "$@"
        return $?
    fi

    local -a props=()
    local prop
    while IFS= read -r prop; do
        props+=("${prop}")
    done < <(build_sandbox_props "${label}")
    local sanitized unit
    sanitized="$(printf '%s' "${label}" | tr -c 'a-zA-Z0-9_-' '_')"
    unit="jts-build-${sanitized}-$$.scope"
    _build_sandbox_log "contained" "label=${label} unit=${unit}"
    local -a run=(
        systemd-run --scope --quiet --collect
        "--unit=${unit}" ${props[@]+"${props[@]}"} --
    )
    local -a oom_prefix=()
    local oom_arg
    while IFS= read -r oom_arg; do
        oom_prefix+=("${oom_arg}")
    done < <(build_sandbox_oom_prefix)
    [[ ${#oom_prefix[@]} -gt 0 ]] && run+=("${oom_prefix[@]}")
    run+=("$@")
    "${run[@]}"
}
