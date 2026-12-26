#!/usr/bin/env bash

# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

# Memory-pressure settings of the speaker and the /run/jasper-install markers, for
# deploy/install.sh.

# One event line to stdout and to the journal.
_mem_log() {
    local event="$1" detail="$2"
    echo "  memory_resilience: ${detail}"
    logger -t jasper-install -- "event=memory_resilience.${event} ${detail}" 2>/dev/null || true
}


# What still waits for a reboot, one key=reason line each, for onboard.sh and
# deploy-to-pi.sh. A reboot clears /run (#2110).
REBOOT_REQUIRED_MARKER="${JTS_REBOOT_REQUIRED_MARKER:-/run/jasper-install/reboot_required}"

# An empty reason removes the key: a writer calls this again when its request is
# no longer true.
_set_reboot_required_reason() {
    local key="$1" reason="$2"
    local dir tmp
    dir="$(dirname "${REBOOT_REQUIRED_MARKER}")"
    install -d -m 0755 "${dir}"
    tmp="${REBOOT_REQUIRED_MARKER}.tmp.$$"
    { [[ -f "${REBOOT_REQUIRED_MARKER}" ]] \
        && grep -v "^${key}=" "${REBOOT_REQUIRED_MARKER}" || true; } > "${tmp}"
    if [[ -n "${reason}" ]]; then
        printf '%s=%s\n' "${key}" "${reason}" >> "${tmp}"
    fi
    if [[ -s "${tmp}" ]]; then
        chmod 0644 "${tmp}"
        mv "${tmp}" "${REBOOT_REQUIRED_MARKER}"
    else
        rm -f "${tmp}" "${REBOOT_REQUIRED_MARKER}"
    fi
}

_print_reboot_required_marker() {
    if [[ -s "${REBOOT_REQUIRED_MARKER}" ]]; then
        echo "  REBOOT REQUIRED (${REBOOT_REQUIRED_MARKER}): $(paste -sd';' "${REBOOT_REQUIRED_MARKER}")"
    fi
}

# The same path is a `ConditionPathExists=!` literal in each gated unit and in
# jasper-wifi-recover (#4123).
INSTALL_IN_PROGRESS_MARKER="${REBOOT_REQUIRED_MARKER%/*}/in_progress"

# The accessory .path is stopped and not gated by a Condition: PathExists= would
# trigger its inactive service until TriggerLimitBurst fails the .path.
mark_install_in_progress() {
    install -d -m 0755 "${INSTALL_IN_PROGRESS_MARKER%/*}"
    printf 'sha=%s\n' "${JASPER_DEPLOY_SHA_FULL:-unknown}" > "${INSTALL_IN_PROGRESS_MARKER}"
    systemctl stop jasper-accessory-reconcile.path 2>/dev/null || true
    _mem_log install_in_progress "state=set marker=${INSTALL_IN_PROGRESS_MARKER}"
}

clear_install_in_progress() {
    rm -f "${INSTALL_IN_PROGRESS_MARKER}"
    systemctl is-enabled --quiet jasper-accessory-reconcile.path 2>/dev/null \
        && systemctl start jasper-accessory-reconcile.path 2>/dev/null || true
    _mem_log install_in_progress "state=cleared marker=${INSTALL_IN_PROGRESS_MARKER}"
}

# 2% of RAM, never below the 16 MB of Raspberry Pi OS and at most 256 MB. See
# deploy/sysctl/99-jts-vm.conf.
_compute_min_free_kbytes() {
    local memtotal_kb="$1"
    awk -v m="${memtotal_kb}" '
        BEGIN {
            v = int(m * 0.02 + 0.5)
            if (v < 16384) v = 16384
            if (v > 262144) v = 262144
            printf "%d\n", v
        }
    '
}

_apply_jts_sysctls() {
    local min_free_kb
    min_free_kb="$(_compute_min_free_kbytes "$(host_memtotal_kb)")"
    if ! sed -e "s/__VM_MIN_FREE_KBYTES__/${min_free_kb}/g" \
            "${REPO_DIR}/deploy/sysctl/99-jts-vm.conf" \
            > /etc/sysctl.d/99-jts-vm.conf; then
        _mem_log "sysctls.render_failed" \
            "WARN — failed to render /etc/sysctl.d/99-jts-vm.conf"
        return 1
    fi
    chmod 0644 /etc/sysctl.d/99-jts-vm.conf
    if ! sysctl --system >/dev/null 2>&1; then
        _mem_log "sysctls.apply_failed" \
            "WARN — sysctl --system failed; tunings live after reboot"
        return 1
    fi
    _mem_log "sysctls.applied" \
        "vm.* sysctls applied (min_free_kbytes=${min_free_kb} kB per RAM)"
    return 0
}

# A kernel before 6.1 has no MGLRU, and the `w-` line skips the missing path.
_apply_jts_mglru() {
    if ! install -m 0644 "${REPO_DIR}/deploy/tmpfiles/jts-mglru.conf" \
            /etc/tmpfiles.d/; then
        _mem_log "mglru.install_failed" \
            "WARN — failed to install MGLRU tmpfiles config"
        return 1
    fi
    if systemd-tmpfiles --create --prefix=/sys/kernel/mm/lru_gen \
            >/dev/null 2>&1; then
        _mem_log "mglru.applied" "MGLRU min_ttl_ms applied"
    else
        _mem_log "mglru.unsupported" \
            "MGLRU tmpfiles installed (no-op on kernels < 6.1)"
    fi
    return 0
}

# Equal to jasper.platform.memory_policy.ZRAM_TARGET_PERCENT and to RamMultiplier
# in deploy/rpi-swap/50-jts.conf. rpi-swap is a generator: a new size needs a
# reboot.
_ZRAM_TARGET_PERCENT=50

_compute_target_zram_bytes() {
    local memtotal_kb="$1"
    if [[ "${memtotal_kb}" =~ ^[0-9]+$ && "${memtotal_kb}" -gt 0 ]]; then
        echo $((memtotal_kb * 1024 * _ZRAM_TARGET_PERCENT / 100))
        return 0
    fi
    # MemTotal unreadable: size for a 1 GB Pi.
    echo $((520 * 1024 * 1024))
}

_apply_jts_zram_dropin() {
    _set_reboot_required_reason zram ""
    if [[ ! -d /etc/rpi ]]; then
        _mem_log "zram.skip" \
            "/etc/rpi not present (rpi-swap not installed) — skipped zram sizing"
        return 0
    fi
    install -d -m 0755 /etc/rpi/swap.conf.d
    if ! install -m 0644 "${REPO_DIR}/deploy/rpi-swap/50-jts.conf" \
            /etc/rpi/swap.conf.d/; then
        _mem_log "zram.install_failed" \
            "WARN — failed to install rpi-swap drop-in"
        return 1
    fi
    local cur_zram_bytes=0
    if [[ -r /sys/block/zram0/disksize ]]; then
        cur_zram_bytes=$(cat /sys/block/zram0/disksize 2>/dev/null || echo 0)
    fi
    local target_zram_bytes target_zram_mb
    target_zram_bytes=$(_compute_target_zram_bytes "$(host_memtotal_kb)")
    target_zram_mb=$((target_zram_bytes / 1024 / 1024))
    local zram_diff=$((cur_zram_bytes - target_zram_bytes))
    if [[ ${zram_diff#-} -lt 62914560 ]]; then
        _mem_log "zram.already_sized" \
            "zram drop-in installed; live size already ~${_ZRAM_TARGET_PERCENT}% RAM"
    else
        local reason="zram drop-in installed; resize pending (current: $((cur_zram_bytes / 1024 / 1024)) MB → target: ~${target_zram_mb} MB)"
        _mem_log "zram.reboot_required" "${reason}"
        _set_reboot_required_reason zram "${reason}"
    fi
    return 0
}

# systemd applies OOMScoreAdjust= only at process start, and a deploy leaves ssh,
# nginx, outputd, camilla and mux running: write the unit's value (ADR-0487) into
# the live process. A reported 0 means that the directive is not set.
_oom_score_adj_write() {  # $1=unit $2=MainPID $3=configured score
    local unit="$1" pid="$2" want="$3"
    [[ "${pid}" =~ ^[1-9][0-9]*$ ]] || return 1
    [[ -z "${want}" || "${want}" == "0" ]] && return 2
    if ! [[ "${want}" =~ ^-?[1-9][0-9]{0,3}$ ]] || (( want < -1000 || want > 1000 )); then
        _mem_log "oom_score_adj.invalid" \
            "WARN — ${unit} OOMScoreAdjust=${want:0:32} is not an integer in -1000..1000; skipped"
        return 3
    fi
    { printf '%s\n' "${want}" > "${JTS_PROC_ROOT:-/proc}/${pid}/oom_score_adj"; } 2>/dev/null \
        || return 4
}

_apply_jts_oom_score_adj_live() {
    local path name last="" units=()
    for path in "${REPO_DIR}"/deploy/systemd/*.service \
            "${REPO_DIR}"/deploy/systemd/*.service.d/*.conf
    do
        name="${path%.conf}"
        [[ "${name}" == "${path}" ]] || name="${path%/*}"
        name="${name##*/}"
        name="${name%.d}"
        if [[ -e "${path}" && "${name}" != *@* && "${name}" != "${last}" ]]; then
            units+=("${name}")
            last="${name}"
        fi
    done
    (( ${#units[@]} )) || return 0
    local show
    if ! show=$(systemctl show -p Id -p MainPID -p OOMScoreAdjust -- "${units[@]}" 2>/dev/null); then
        _mem_log "oom_score_adj.source_unavailable" \
            "WARN — systemctl show failed; live-write skipped"
        return 1
    fi
    local live_writes=0 live_skips=0 write_failures=0
    local key value unit="" pid="" want="" rc
    # One block per unit, blank-line separated; the appended newline ends the last.
    while IFS='=' read -r key value; do
        case "${key}" in
            Id) unit="${value}" ;;
            MainPID) pid="${value}" ;;
            OOMScoreAdjust) want="${value}" ;;
            "")
                [[ -n "${unit}" ]] || continue
                rc=0
                _oom_score_adj_write "${unit}" "${pid}" "${want}" || rc=$?
                case "${rc}" in
                    0) live_writes=$((live_writes+1)) ;;
                    1) live_skips=$((live_skips+1)) ;;
                    4)
                        write_failures=$((write_failures+1))
                        _mem_log "oom_score_adj.write_failed" \
                            "WARN — unit=${unit} pid=${pid} oom_score_adj write failed"
                        ;;
                esac
                unit="" pid="" want=""
                ;;
        esac
    done <<< "${show}"$'\n'
    _mem_log "oom_score_adj.applied" \
        "live-set oom_score_adj on ${live_writes} running unit(s) (${live_skips} not running, ${write_failures} write(s) failed)"
    return 0
}

# Each step is independent and none of them fails the install.
migrate_memory_resilience() {
    local errors=0
    _apply_jts_sysctls           || errors=$((errors+1))
    _apply_jts_mglru             || errors=$((errors+1))
    _apply_jts_zram_dropin       || errors=$((errors+1))
    _apply_jts_oom_score_adj_live || errors=$((errors+1))
    if (( errors > 0 )); then
        _mem_log "summary.degraded" \
            "${errors} step(s) failed; system functional but degraded — see above"
    else
        _mem_log "summary.ok" "all 4 steps succeeded"
    fi
    return 0
}

# jts-audio.slice's MemorySwapMax=0 needs the memory cgroup controller, and
# `cgroup_disable=memory` wins over the enable tokens on a Zero 2 W: remove it.
# psi=1 feeds the memory-pressure tile of /system/. Other tokens stay as they are.
migrate_cgroup_memory_enabled() {
    local cmdline_file="${JTS_BOOT_CMDLINE_FILE:-/boot/firmware/cmdline.txt}"
    _set_reboot_required_reason cgroup_memory ""
    if [[ ! -f "${cmdline_file}" ]]; then
        echo "  cgroup_memory: WARN — ${cmdline_file} missing (not RPi OS?); skipped"
        _print_reboot_required_marker
        return 0
    fi
    local current
    current=$(tr '\n' ' ' < "${cmdline_file}")
    local changed=0
    local removed_disable=0

    local existing_tokens=()
    read -r -a existing_tokens <<< "${current}"
    local filtered_tokens=()
    local token
    for token in "${existing_tokens[@]}"; do
        if [[ "${token}" == "cgroup_disable=memory" ]]; then
            removed_disable=1
            changed=1
            continue
        fi
        filtered_tokens+=("${token}")
    done
    current="${filtered_tokens[*]}"

    local to_add=()
    for token in "cgroup_enable=memory" "cgroup_memory=1" "psi=1"; do
        if [[ " ${current} " != *" ${token} "* ]]; then
            to_add+=("${token}")
            changed=1
        fi
    done
    if (( changed == 0 )); then
        echo "  cgroup_memory: cmdline.txt already configured"
        _print_reboot_required_marker
        return 0
    fi
    # cmdline.txt must stay one line.
    {
        printf '%s' "${current% }"
        for t in "${to_add[@]}"; do
            printf ' %s' "${t}"
        done
        printf '\n'
    } > "${cmdline_file}.tmp"
    chmod 0644 "${cmdline_file}.tmp"
    # The firmware partition is vfat with no journal, and a Pi with an empty
    # cmdline.txt does not boot.
    sync -- "${cmdline_file}.tmp"
    mv "${cmdline_file}.tmp" "${cmdline_file}"
    sync
    local added="${to_add[*]}"
    [[ -n "${added}" ]] || added="none"
    local reason
    if (( removed_disable == 1 )); then
        echo "  cgroup_memory: cmdline.txt updated; removed: cgroup_disable=memory; added: ${added}"
        reason="cmdline.txt updated; removed: cgroup_disable=memory; added: ${added}"
    else
        echo "  cgroup_memory: cmdline.txt updated; added: ${added}"
        reason="cmdline.txt updated; added: ${added}"
    fi
    logger -t jasper-install -- "event=cgroup_memory.cmdline_updated removed_disable=${removed_disable} added=${added}" 2>/dev/null || true
    _set_reboot_required_reason cgroup_memory "${reason} — kernel cmdline only re-reads at boot"
    _print_reboot_required_marker
    return 0
}
