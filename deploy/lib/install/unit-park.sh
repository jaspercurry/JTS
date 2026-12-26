#!/usr/bin/env bash

# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

# Stop units for an install, keep the fan-in coupling pass out, and start the
# units again. The EXIT trap (build-sandbox.sh) unparks after a failed install.

# shellcheck source=deploy/lib/jasper-core-graph-park-units.sh
source "${REPO_DIR}/deploy/lib/jasper-core-graph-park-units.sh"

OUTPUTD_FAILURE_PARK_RECORD="/run/jasper-outputd-failure-reconcile.park"

# Keeps the fan-in coupling pass out of the core-graph park. The pass holds the
# lock (jasper.route.coupling.ENTRY_LOCK_PATH) across its broker restarts. The
# drop-in refuses a new manual start, whose Wants= start the graph daemons
# before the lock; a runtime mask loses to the unit's file in /etc.
FANIN_COUPLING_ENTRY_LOCK="/run/jasper-fanin-coupling.lock"
FANIN_COUPLING_FENCE_DROPIN="/run/systemd/system/jasper-fanin-coupling-auto.service.d/jts-install-window.conf"
FANIN_COUPLING_PASS_BOUND_SEC=""
SOURCE_INTENT_PASS_BOUND_SEC=""
# 1 while descriptor 8 holds the lock. A fixed number, because bash 3.2 has no
# `{var}>`: fd 3 is main()'s step rows and fd 9 the env-file lock.
_FANIN_COUPLING_LOCKED=0

# From the incoming checkout: the low-memory park runs before the venv exists.
_load_reconcile_pass_bounds() {
    [[ -z "${SOURCE_INTENT_PASS_BOUND_SEC}" ]] || return 0
    local bounds
    bounds="$(
        cd "${REPO_DIR}" &&
        PYTHONPATH="${REPO_DIR}" "${JASPER_SYSTEM_PYTHON:-python3}" - <<'PYTHON'
from jasper.platform.source_intent_units import (
    RECONCILE_BROKER_TIMEOUT_SECONDS, USB_COUPLING_UNIT, unit_action_timeout_sec,
)
print(f'{unit_action_timeout_sec(USB_COUPLING_UNIT, "start"):g} {RECONCILE_BROKER_TIMEOUT_SECONDS:g}')
PYTHON
    )" || {
        echo "  ERROR: could not read the reconcile pass bounds" >&2
        return 1
    }
    read -r FANIN_COUPLING_PASS_BOUND_SEC SOURCE_INTENT_PASS_BOUND_SEC <<< "${bounds}"
}

park_audio_clients_for_core_graph_restart() {
    # Fan-in before outputd: when it loses that pacer while Camilla runs, it can
    # trip its RLIMIT_RTTIME. Record before each stop, so an aborted install
    # restores every unit.
    fence_fanin_coupling
    retire_stale_outputd_park_if_active
    local unit
    for unit in "${JASPER_CORE_GRAPH_RESTART_TARGETS[@]}" \
                "${JASPER_CORE_GRAPH_PARK_UNITS[@]}"; do
        _record_parked_unit "${unit}"
        if ! systemctl stop "${unit}" 2>/dev/null; then
            if [[ "$(systemctl show -p LoadState --value "${unit}" 2>/dev/null)" != "not-found" ]]; then
                echo "  ERROR: could not stop ${unit}; keeping the audio rings" >&2
                return 1
            fi
        fi
        systemctl reset-failed "${unit}" 2>/dev/null || true
    done
}

retire_stale_outputd_park_if_active() {
    systemctl is-active --quiet jasper-outputd.service || return 0
    [[ -e "$OUTPUTD_FAILURE_PARK_RECORD" ]] || return 0
    "${LOCAL_SBIN_DIR}/jasper-unpark" \
        "$OUTPUTD_FAILURE_PARK_RECORD" outputd.retry_admitted
    [[ ! -e "$OUTPUTD_FAILURE_PARK_RECORD" ]] || {
        echo "  ERROR: could not retire the jasper-outputd config-fault park" >&2
        return 1
    }
}

# Entered twice when the build park ran: there, and at the core-graph restart.
fence_fanin_coupling() {
    [[ "${_FANIN_COUPLING_LOCKED}" == 0 ]] || return 0
    _load_reconcile_pass_bounds || return 1
    # Remove the drop-in when jasper-fanin-coupling-auto no longer Wants= the
    # graph daemons.
    install -d -m 0755 "${FANIN_COUPLING_FENCE_DROPIN%/*}"
    printf '[Unit]\nRefuseManualStart=yes\n' >"${FANIN_COUPLING_FENCE_DROPIN}"
    systemctl daemon-reload
    exec 8<>"${FANIN_COUPLING_ENTRY_LOCK}"
    chmod 0600 "${FANIN_COUPLING_ENTRY_LOCK}"
    if ! flock -n 8; then
        _build_sandbox_log "coupling_drain" \
            "waiting up to ${FANIN_COUPLING_PASS_BOUND_SEC}s for the fan-in coupling pass"
        flock -w "${FANIN_COUPLING_PASS_BOUND_SEC}" 8 || {
            echo "  ERROR: a fan-in coupling pass still holds ${FANIN_COUPLING_ENTRY_LOCK}; keeping the audio graph" >&2
            return 1
        }
    fi
    _FANIN_COUPLING_LOCKED=1
}

# The explicit unlock matters: install children inherit descriptor 8.
release_fanin_coupling_fence() {
    if [[ "${_FANIN_COUPLING_LOCKED}" == 1 ]]; then
        flock -u 8
        exec 8>&-
        _FANIN_COUPLING_LOCKED=0
    fi
    [[ -e "${FANIN_COUPLING_FENCE_DROPIN}" ]] || return 0
    rm -f "${FANIN_COUPLING_FENCE_DROPIN}"
    systemctl daemon-reload
}

forget_core_graph_park_record() {
    # After a good tail the reconcilers own these units, and one that they left
    # stopped is stopped on purpose. After a degraded tail nobody owns them, so
    # the record stays for the EXIT trap.
    if (( JASPER_CORE_GRAPH_TAIL_DEGRADED )); then
        _build_sandbox_log "core_graph_park_kept" "reason=tail_degraded"
        return 0
    fi
    # Only these: the tail does not restart every unit of the build park.
    local unit dropped=0
    local -a parked=()
    if (( ${#JASPER_UNIT_PARK_RECORD[@]} )); then
        for unit in "${JASPER_UNIT_PARK_RECORD[@]}"; do
            if _jasper_unit_in_list "${unit}" \
                "${JASPER_CORE_GRAPH_RESTART_TARGETS[@]}" \
                "${JASPER_CORE_GRAPH_PARK_UNITS[@]}"; then
                dropped=$(( dropped + 1 ))
                continue
            fi
            parked+=("${unit}")
        done
    fi
    JASPER_UNIT_PARK_RECORD=()
    # bash 3.2 with `set -u` calls an empty array unbound.
    if (( ${#parked[@]} )); then
        JASPER_UNIT_PARK_RECORD=("${parked[@]}")
    fi
    _build_sandbox_log "core_graph_park_forgotten" "dropped=${dropped}"
}

restart_core_camilla_after_dsp_reconcile() {
    # After the DSP reconcile: a stale statefile would open the new ring files
    # with the old chunk size.
    local verb=try-restart
    if (( ${#JASPER_UNIT_PARK_RECORD[@]} )) &&
        _jasper_unit_in_list jasper-camilla.service "${JASPER_UNIT_PARK_RECORD[@]}"; then
        verb=restart
    fi
    systemctl "${verb}" jasper-camilla.service 2>/dev/null || true
}

# Stop fan-in before outputd removes its downstream pacer.
JASPER_CORE_GRAPH_RESTART_TARGETS=(
    jasper-fanin.service
    jasper-camilla.service
)

# What the build park stops together with JASPER_CORE_GRAPH_PARK_UNITS.
JASPER_LOW_MEMORY_BUILD_PARK_UNITS=(
    jasper-fanin.service
    jasper-camilla.service
    jasper-camilla-crossover.service
    jasper-control.service
    jasper-web.service
    jasper-input.service
    jasper-accessory-reconcile.service
    jasper-aec-init.service
    jasper-aec-reconcile.service
    bt-agent.service
)

# The units that this install stopped while they ran, for the EXIT trap.
JASPER_UNIT_PARK_RECORD=()

# Those of them that were already disabled or masked: a reconciler, not
# systemd, starts them (the snapcast pair).
JASPER_UNIT_PARK_OFF_AT_PARK=()

# 1 when a step of the restart tail failed: every one of them only warns.
JASPER_CORE_GRAPH_TAIL_DEGRADED=0

# Restored first, in the order of the units' After=, so that a renderer does
# not attach to a graph with no sink.
JASPER_UNIT_UNPARK_FIRST=(
    jasper-outputd.service
    jasper-fanin.service
    jasper-camilla.service
    jasper-camilla-crossover.service
    jasper-mux.service
)

_jasper_unit_in_list() {
    local needle="$1" candidate
    shift
    for candidate in "$@"; do
        [[ "${candidate}" == "${needle}" ]] && return 0
    done
    return 1
}

_jasper_unit_was_off_at_park() {
    # bash 3.2 with `set -u` calls an empty array unbound.
    (( ${#JASPER_UNIT_PARK_OFF_AT_PARK[@]} )) || return 1
    _jasper_unit_in_list "$1" "${JASPER_UNIT_PARK_OFF_AT_PARK[@]}"
}

_record_parked_unit() {
    local unit="$1" enablement
    if (( ${#JASPER_UNIT_PARK_RECORD[@]} )) &&
        _jasper_unit_in_list "${unit}" "${JASPER_UNIT_PARK_RECORD[@]}"; then
        return 0
    fi
    systemctl is-active --quiet "${unit}" 2>/dev/null || return 0
    JASPER_UNIT_PARK_RECORD+=("${unit}")
    enablement="$(systemctl is-enabled "${unit}" 2>/dev/null || true)"
    case "${enablement}" in
        disabled|masked|masked-runtime)
            JASPER_UNIT_PARK_OFF_AT_PARK+=("${unit}")
            ;;
    esac
    return 0
}

_JASPER_BUILD_PARKED=0

# apt and pip beside the audio daemons do not fit in 415 MB (ADR-0226).
park_smallest_host_units() {
    (( $(host_memtotal_kb) < 600000 )) || return 0
    park_units_before_build
}

# Called just before each step that really builds, so that an install with
# nothing to build keeps the music on until the restart tail. Not from a
# subshell: the EXIT trap reads the record.
park_units_before_build() {
    low_memory_host && (( ! _JASPER_BUILD_PARKED )) || return 0
    _JASPER_BUILD_PARKED=1
    _build_sandbox_log "low_memory_build_park" \
        "stopping runtime units before a constrained build"
    local unit
    local -a core=("${JASPER_CORE_GRAPH_RESTART_TARGETS[@]}" "${JASPER_CORE_GRAPH_PARK_UNITS[@]}")
    local -a others=()
    for unit in "${JASPER_LOW_MEMORY_BUILD_PARK_UNITS[@]}"; do
        _jasper_unit_in_list "${unit}" "${core[@]}" || others+=("${unit}")
    done
    # Before the first stop, which takes other units down with it.
    for unit in "${core[@]}" "${others[@]}"; do
        _record_parked_unit "${unit}"
    done

    park_audio_clients_for_core_graph_restart
    for unit in "${others[@]}"; do
        systemctl stop "${unit}" 2>/dev/null || true
        systemctl reset-failed "${unit}" 2>/dev/null || true
    done
}

_JASPER_UNPARK_RESTORED=0
_JASPER_UNPARK_FAILED=0

_unpark_one_unit() {
    local unit="$1" enablement
    systemctl is-active --quiet "${unit}" 2>/dev/null && return 0

    # Skip a unit that this install turned off on purpose (a full to streambox
    # conversion parks the brain units). A unit that was off before the park is
    # restored: a reconciler starts it and nothing else would before a reboot.
    enablement="$(systemctl is-enabled "${unit}" 2>/dev/null || true)"
    case "${enablement}" in
        disabled|masked|masked-runtime)
            if ! _jasper_unit_was_off_at_park "${unit}"; then
                _build_sandbox_log "unpark_skip" \
                    "unit=${unit} state=${enablement} left off on purpose"
                return 0
            fi
            ;;
    esac

    if systemctl start "${unit}" 2>/dev/null; then
        if [[ "${unit}" == "jasper-outputd.service" &&
              -e "${OUTPUTD_FAILURE_PARK_RECORD}" ]] &&
            ! systemctl is-active --quiet "${unit}" 2>/dev/null; then
            _build_sandbox_log "unpark_skip" \
                "unit=${unit} reason=config_fault_parked"
            return 0
        fi
        _JASPER_UNPARK_RESTORED=$(( _JASPER_UNPARK_RESTORED + 1 ))
        return 0
    fi
    _JASPER_UNPARK_FAILED=$(( _JASPER_UNPARK_FAILED + 1 ))
    # A masked unit cannot start: the advice unmasks it and masks it again,
    # because the mask was somebody's decision.
    local recover="systemctl start ${unit}"
    local recover_sudo="sudo systemctl start ${unit}"
    local remask=""
    case "${enablement}" in
        masked)         remask="systemctl mask ${unit}" ;;
        masked-runtime) remask="systemctl mask --runtime ${unit}" ;;
    esac
    case "${remask}" in
        ?*)
            recover="systemctl unmask ${unit} && ${recover} && ${remask}"
            recover_sudo="sudo systemctl unmask ${unit} && ${recover_sudo} && sudo ${remask}"
            ;;
    esac
    _build_sandbox_log "unpark_failed" \
        "unit=${unit} recover=${recover}"
    echo "  WARN: could not restart ${unit} after a failed install;" >&2
    echo "  recover with: ${recover_sudo}" >&2
}

unpark_recorded_units() {
    # From the EXIT trap. A parked unit exited cleanly, so nothing else would
    # restart it or report it.
    (( ${#JASPER_UNIT_PARK_RECORD[@]} )) || return 0
    local unit
    _JASPER_UNPARK_RESTORED=0
    _JASPER_UNPARK_FAILED=0
    for unit in "${JASPER_UNIT_UNPARK_FIRST[@]}"; do
        _jasper_unit_in_list "${unit}" "${JASPER_UNIT_PARK_RECORD[@]}" || continue
        _unpark_one_unit "${unit}"
    done
    for unit in "${JASPER_UNIT_PARK_RECORD[@]}"; do
        _jasper_unit_in_list "${unit}" "${JASPER_UNIT_UNPARK_FIRST[@]}" && continue
        _unpark_one_unit "${unit}"
    done
    _build_sandbox_log "unpark" \
        "parked=${#JASPER_UNIT_PARK_RECORD[@]} restored=${_JASPER_UNPARK_RESTORED} failed=${_JASPER_UNPARK_FAILED}"
    JASPER_UNIT_PARK_RECORD=()
    JASPER_UNIT_PARK_OFF_AT_PARK=()
}
