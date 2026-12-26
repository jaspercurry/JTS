# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

# shellcheck shell=bash
# Shared tool resolution for the executable test lanes (scripts/test-fast,
# scripts/test-merge). Sourced, never executed.
#
# Resolves explicitly and refuses loudly when nothing can be resolved, rather
# than falling back to a bare command that may not exist (issue #1836).
# Announcements and errors go to stderr so a lane's stdout stays pure test
# output for callers that capture it.
#
# The FATAL block is printed with `printf`, a bash builtin, rather than a `cat`
# heredoc. The likeliest reason a tool could not be resolved is a mangled
# `$PATH` -- and an external `cat` would make the message vanish in exactly the
# case it matters most. For the same "the reader may only see a fragment"
# reason the block repeats its headline on the last line: under `| tail -3` the
# opening sentence is truncated away, and the surviving line still has to say
# that nothing ran.
#
# Portability: macOS ships bash 3.2, so this file stays inside that dialect --
# no `${var^^}`, no associative arrays. The override's variable NAME is passed
# in rather than derived from the tool name for exactly that reason; its value
# is then read indirectly with `${!name-}`, which bash 3.2 does support under
# `set -u`.

# resolve_lane_tool <lane> <tool> <override-var-name>
#
# Echoes the executable; returns 1 after a FATAL block on stderr. The callers keep their
# `|| exit 1`, because `set -e` is off inside an `if` or a `&&` chain, and "no tests ran" must not
# pass by accident.
resolve_lane_tool() {
  local lane="$1"
  local tool="$2"
  local override_var="$3"
  local override="${!override_var-}"
  local resolved="" origin=""

  if [[ -n "${override}" ]]; then
    resolved="${override}"
    origin="\$${override_var} override"
  elif [[ -x ".venv/bin/${tool}" ]]; then
    resolved=".venv/bin/${tool}"
    origin="repo .venv"
  else
    resolved="$(command -v "${tool}" 2>/dev/null || true)"
    origin="\$PATH (not in ./.venv)"
  fi

  if [[ -z "${resolved}" ]] || ! command -v "${resolved}" >/dev/null 2>&1; then
    printf "%s: FATAL: could not resolve '%s' -- NO TESTS WERE RUN.\n" \
      "${lane}" "${tool}" >&2
    # An override ends the search, so name the rejected value and not places that nobody looked in.
    if [[ -n "${override}" ]]; then
      printf "  rejected:  \$%s=%s (not an executable)\n" \
        "${override_var}" "${override}" >&2
    else
      printf "  looked in: ./.venv/bin/%s, then '%s' on \$PATH\n" \
        "${tool}" "${tool}" >&2
    fi
    printf "  repo root: %s\n" "$(pwd)" >&2
    printf "Do not read this run as a pass. If this is an agent worktree it has no\n" >&2
    printf ".venv of its own; create one (uv sync --extra full --extra streambox)\n" >&2
    printf "or point \$%s at an interpreter that has the project's dependencies.\n" \
      "${override_var}" >&2
    printf "%s: FATAL: '%s' unresolved -- NO TESTS WERE RUN. (issue #1836)\n" \
      "${lane}" "${tool}" >&2
    return 1
  fi

  printf '==> %s: %s (%s)\n' "${tool}" "${resolved}" "${origin}" >&2
  printf '%s\n' "${resolved}"
}

# The functions below print one `==> <lane>: ...` verdict as the LAST line of stdout, from an EXIT
# trap, so on every exit path (#1850): a caller that pipes through `tail -N` without pipefail still
# sees it. N counts the passed tests of all phases, from pytest's summaries.

# The phases with a readable pytest summary. Without one, `0 passed` would read like "nothing to
# run".
_lane_summary_seen=0

# lane_pipe_pytest <output-file> <command...>
#
# Runs pytest through `tee`, live, and keeps the output for the count. Both pipeline statuses are
# checked: a caller's condition turns `set -e` off, and a failed tee must not leave the summary of an
# earlier phase to look like a pass.
#
# Counts _lane_summary_seen here, in the CURRENT shell: lane_extract_passed_count runs in a
# subshell, whose variables die with it.
lane_pipe_pytest() {
  local output_file="$1"
  shift
  PYTHONUNBUFFERED=1 "$@" | tee "${output_file}"
  # First: every command replaces PIPESTATUS.
  local statuses=("${PIPESTATUS[@]}")
  # Exit 5 must mean pytest selected no tests, never a capture failure.
  [[ "${statuses[1]}" -eq 0 ]] || return 1
  [[ "${statuses[0]}" -eq 0 ]] || return "${statuses[0]}"
  # The shapes of pytest's `-q` summary. The question is "did pytest report?", not "did it pass?",
  # which the exit status answers.
  if grep -Eq \
    '[0-9]+ (passed|failed|errors?|skipped|xfailed|xpassed|deselected|warnings?)|no tests ran' \
    "${output_file}" 2>/dev/null; then
    _lane_summary_seen=$(( ${_lane_summary_seen:-0} + 1 ))
  fi
  return 0
}

# lane_extract_passed_count <output-file>
# The number in pytest's `-q` summary ("3 passed, 1 skipped in 0.4s"), or 0 when it has none. The
# caller has already judged the exit status.
lane_extract_passed_count() {
  local output_file="$1"
  grep -Eo '[0-9]+ passed' "${output_file}" 2>/dev/null | tail -1 | grep -Eo '[0-9]+' || echo 0
}

# lane_emit_verdict <lane-name> <exit-status>
#
# The end of a lane's EXIT trap. The status is a parameter: the trap runs an `rm` first, so the caller
# must save `$?` as ITS first statement. The total is the global `_lane_passed_total`, because bash 3.2
# has no namerefs.
#
# Status 0 alone does not prove a pass. bash runs the EXIT trap after a terminating signal, but not
# always with an honest `$?` (bash 3.2.57):
#
#   SIGTERM, SIGHUP     a stale 0: only `_lane_finished` shows the kill
#   SIGINT              130: hence the `>= 128` test, first, because it can name the signal
#   SIGQUIT             no EXIT trap, so no verdict at all
#
# So a pass needs the mark that the lane reached its end, and a lane that forgets the mark prints
# INTERRUPTED. A second signal in the first milliseconds of the trap can still lose the line.
# `>= 128` also catches a program that chooses such an exit code; neither is a verdict.
lane_emit_verdict() {
  local lane="$1"
  local status="$2"
  if [[ "${status}" -ge 128 ]]; then
    printf '==> %s: INTERRUPTED (signal %s) -- NO VERDICT\n' \
      "${lane}" "$(( status - 128 ))"
  elif [[ "${status}" -ne 0 ]]; then
    printf '==> %s: FAILED\n' "${lane}"
  elif [[ "${_lane_finished:-false}" != true ]]; then
    # The status is not honest here, so there is no signal to name.
    printf '==> %s: INTERRUPTED -- NO VERDICT\n' "${lane}"
  elif [[ "${_lane_summary_seen:-0}" -eq 0 ]]; then
    printf '==> %s: NO VERDICT (no pytest summary parsed)\n' "${lane}"
  else
    printf '==> %s: %s passed\n' "${lane}" "${_lane_passed_total:-0}"
  fi
}
