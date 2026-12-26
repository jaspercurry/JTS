# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

# shellcheck shell=bash
# Sourced by the laptop-side bash scripts, never executed:
#
#   . "$(dirname "$0")/_lib.sh"
#
# Exports REPO_ROOT, PI_HOST, PI_USER, JTS_TARGET_FROM, JTS_TARGET_FILE_HOST and the
# optional JASPER_HOSTNAME.

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"

# Which speaker does this invocation target? PI_HOST is the SSH transport, JASPER_HOSTNAME the
# speaker's identity (the Host: header). The two move as ONE record from one source, which
# JTS_TARGET_FROM names:
#
#   caller   PI_HOST and/or JASPER_HOSTNAME in the environment; `.env.local` adds nothing. A
#            lone JASPER_HOSTNAME also supplies PI_HOST. A lone PI_HOST leaves JASPER_HOSTNAME
#            unset, for the caller to resolve from that host.
#   file     this checkout's `.env.local` (scripts/onboard.sh and scripts/use write it).
#   unset    no target, and the script needs none (JTS_LIB_TARGET_OPTIONAL=1).
#
# Otherwise REFUSE (exit 78). A guess of `jts.local` could silently deploy to, or measure, the
# wrong speaker: on a LAN with several, that name is whichever box claimed it (#3498).
#
# Never resolve per KEY: transport from one source and identity from the other deploys to one
# speaker under another's name. `.env.local` is sourced under `set -a`, so its values would also
# overwrite a PI_HOST that the operator typed (#2689).
#
# PI_USER is a login, not an identity: caller, then file, then `pi`.
#
# JTS_TARGET_FILE_HOST is the file's own host, or empty. Non-negotiable 4: the peer_id in
# `.env.local` describes that host. A caller who names the same host verifies and records as
# usual, which is how onboard.sh creates the record. A DIFFERENT host is a redirect, and
# deploy-to-pi.sh then gives the guard no state file: to read it would bless the wrong Pi, and to
# write it would corrupt the checkout's own record.
target_is_on_record() {
    [[ "${JTS_TARGET_FROM:-}" != "caller" || "$PI_HOST" == "${JTS_TARGET_FILE_HOST:-}" ]]
}

# A script whose --help runs AFTER the source sets JTS_LIB_TARGET_OPTIONAL=1 and calls this once
# it knows that it needs a speaker.
jts_lib_require_target() {
    if [[ -n "${PI_HOST:-}" ]]; then
        return 0
    fi
    printf '%s%s\n' \
        "_lib.sh: no target speaker — set PI_HOST=<host> or JASPER_HOSTNAME=<name>, " \
        "or run scripts/onboard.sh <host> / scripts/use <host> for this checkout" >&2
    exit 78
}

# Prefixed: this file is sourced INTO other scripts, whose variables must survive.
_jts_lib_caller_host="${PI_HOST:-}"
_jts_lib_caller_hostname="${JASPER_HOSTNAME:-}"
_jts_lib_caller_user="${PI_USER:-}"

# Cleared first: a file that names no host would otherwise seem to name the caller's, and
# JTS_TARGET_FILE_HOST would then report a match.
unset PI_HOST
if [[ -f "${REPO_ROOT}/.env.local" ]]; then
    set -a
    # shellcheck disable=SC1091
    . "${REPO_ROOT}/.env.local"
    set +a
fi
export JTS_TARGET_FILE_HOST="${PI_HOST:-}"

if [[ -n "$_jts_lib_caller_host" || -n "$_jts_lib_caller_hostname" ]]; then
    export JTS_TARGET_FROM=caller
    export PI_HOST="${_jts_lib_caller_host:-$_jts_lib_caller_hostname}"
    if [[ -n "$_jts_lib_caller_hostname" ]]; then
        export JASPER_HOSTNAME="$_jts_lib_caller_hostname"
    else
        unset JASPER_HOSTNAME
    fi
elif [[ -n "${PI_HOST:-}" || -n "${JASPER_HOSTNAME:-}" ]]; then
    export JTS_TARGET_FROM=file
    export PI_HOST="${PI_HOST:-${JASPER_HOSTNAME:-}}"
elif [[ "${JTS_LIB_TARGET_OPTIONAL:-}" == "1" ]]; then
    export JTS_TARGET_FROM=unset
    unset PI_HOST
else
    jts_lib_require_target
fi
if [[ -n "$_jts_lib_caller_user" ]]; then
    export PI_USER="$_jts_lib_caller_user"
fi
export PI_USER="${PI_USER:-pi}"
unset _jts_lib_caller_host _jts_lib_caller_hostname _jts_lib_caller_user

# ServerAlive bounds a severed transport to a ~60 s ssh error (#2340). ssh keeps the FIRST value
# of a repeated -o, so a caller that overrides one puts its own before the array.
SSH_BATCH_OPTS=(-o BatchMode=yes -o StrictHostKeyChecking=accept-new -o ConnectTimeout=5 -o ServerAliveInterval=15 -o ServerAliveCountMax=4)

ssh_remote() {
    ssh "${SSH_BATCH_OPTS[@]}" "${PI_USER}@${PI_HOST}" "$@"
}

# With a terminal on the Pi, for a sudo that asks for a password.
ssh_remote_tty() {
    ssh -tt "${SSH_BATCH_OPTS[@]}" "${PI_USER}@${PI_HOST}" "$@"
}

die() {
    printf '%s\n' "$*" >&2
    exit 1
}

# The Python for laptop tools: $PYTHON, this checkout's venv, the main checkout's venv (from a
# linked worktree), python3. $PYTHON is one token, used as it is, so that a wrong one fails
# visibly.
resolve_repo_python() {
    if [[ -n "${PYTHON:-}" ]]; then
        printf '%s\n' "$PYTHON"
        return 0
    fi

    local candidate="${REPO_ROOT}/.venv/bin/python"
    if [[ -x "$candidate" ]]; then
        printf '%s\n' "$candidate"
        return 0
    fi

    local common_dir="" common_parent=""
    if common_dir="$(git -C "$REPO_ROOT" rev-parse --git-common-dir 2>/dev/null)" \
        && [[ -n "$common_dir" ]]; then
        if [[ "$common_dir" != /* ]]; then
            common_dir="${REPO_ROOT}/${common_dir}"
        fi
        common_parent="$(cd "$(dirname "$common_dir")" && pwd)"
        candidate="${common_parent}/.venv/bin/python"
        if [[ -x "$candidate" ]]; then
            printf '%s\n' "$candidate"
            return 0
        fi
    fi

    printf '%s\n' python3
}

is_ipv4_host() {
    [[ "$1" =~ ^[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+$ ]]
}

# Quote one value for a remote shell.
shell_quote() {
    printf '%q' "$1"
}

# Quote every argument for a remote shell, joined with spaces.
quote_args() {
    local out="" arg
    for arg in "$@"; do
        out+="${out:+ }$(shell_quote "$arg")"
    done
    printf '%s' "$out"
}

# remote_env_file_set_cmd FILE KEY VALUE FILE_MODE DIR_MODE
# Print the remote command that sets KEY in FILE through the installed jasper-env-file.sh (locked,
# atomic). The caller puts its own sudo before it.
remote_env_file_set_cmd() {
    printf "bash -c '. /usr/local/lib/jasper/jasper-env-file.sh && jasper_env_file_set \"\$@\"' _ %s" \
        "$(quote_args "$@")"
}

normalize_speaker_hostname() {
    local host="${1%.}"
    if [[ -z "$host" ]] || is_ipv4_host "$host"; then
        return 1
    fi
    if [[ "$host" != *.* ]]; then
        host="${host}.local"
    fi
    printf '%s\n' "$host"
}

# resolve_speaker_hostname [NAME]
# Print the speaker's name: NAME, else PI_HOST, else, for an IP, the hostname that the Pi reports. An
# IP is never the name. On failure, say why and return 2 (NAME is wrong) or 1 (the Pi's answer is).
resolve_speaker_hostname() {
    local name="${1:-}" reported
    if [[ -n "$name" ]] || ! is_ipv4_host "$PI_HOST"; then
        if ! normalize_speaker_hostname "${name:-$PI_HOST}"; then
            echo "The speaker's name must be a hostname, not an IP: ${name}" >&2
            return 2
        fi
        return 0
    fi
    echo "==> Resolving speaker hostname from ${PI_USER}@${PI_HOST}" >&2
    if ! reported="$(ssh_remote 'hostname -s 2>/dev/null || hostname')"; then
        echo "The target is an IP address, and the Pi's hostname could not be queried." >&2
        return 1
    fi
    reported="${reported%%$'\n'*}"
    if ! normalize_speaker_hostname "$reported"; then
        echo "The target is an IP address, and the Pi reported an unusable hostname: ${reported}" >&2
        return 1
    fi
    echo "    remote hostname: ${reported}" >&2
}

# write_laptop_state SSH_TARGET USER ALIAS [SPEAKER_HOSTNAME] [PEER_ID]
# Write .env.local and CLAUDE.local.md, both gitignored. ALIAS is empty for a raw IP;
# SPEAKER_HOSTNAME is optional when only an IP is known. PEER_ID is the identity on record, from a
# caller who knows that this is still the same speaker; without it, the next deploy records whichever
# speaker answers (verify_or_record_peer_id).
write_laptop_state() {
    local host="$1" usr="$2" alias="$3"
    local speaker_hostname="${4:-}" peer_id="${5:-}"
    local active_line ssh_guidance speaker_line env_speaker_line
    if [[ -z "$speaker_hostname" ]]; then
        speaker_hostname="$(normalize_speaker_hostname "$host" 2>/dev/null || true)"
    fi
    if [[ -n "$speaker_hostname" ]]; then
        speaker_line="- **Speaker hostname**: \`${speaker_hostname}\`"
        env_speaker_line="JASPER_HOSTNAME=${speaker_hostname}"
    else
        speaker_line="- **Speaker hostname**: not recorded yet; deploy will ask the Pi or require \`JASPER_HOSTNAME=<name>.local\`."
        env_speaker_line="# JASPER_HOSTNAME=<speaker-hostname>.local"
    fi
    if [[ -n "$alias" ]]; then
        active_line="Active SSH target: \`${host}\` (SSH alias \`${alias}\` in \`~/.ssh/config\`)."
        ssh_guidance="When running commands against this Pi, prefer \`ssh ${alias} <cmd>\` over inline \`${usr}@${host}\` references — the alias is more durable across IP changes and keeps commands consistent."
    else
        active_line="Active SSH target: \`${host}\` (IP target — no SSH alias was created)."
        ssh_guidance="When running commands against this Pi, use \`ssh ${usr}@${host} <cmd>\` directly. If you'd prefer a stable alias, re-onboard with the mDNS hostname instead of the IP once it resolves."
    fi
    # A here-document into an external command can block forever on a loaded macOS host.
    printf '%s\n' \
        "# Laptop-side state. Gitignored. Written by scripts/onboard.sh" \
        "# (full setup) or scripts/use (quick target switch)." \
        "PI_HOST=${host}" \
        "PI_USER=${usr}" \
        "${env_speaker_line}" \
        ${peer_id:+"PI_PEER_ID=${peer_id}"} > "${REPO_ROOT}/.env.local"
    printf '%s\n' \
        "# Active speaker for this checkout (gitignored)" \
        "" "${active_line}" \
        "" "${ssh_guidance}" "" \
        "- **SSH target**: \`${usr}@${host}\`" \
        "${speaker_line}" \
        "- **Activated**: $(date -u +%Y-%m-%dT%H:%M:%SZ)" \
        "" "Switch this checkout to a different speaker without re-onboarding:" \
        "\`bash scripts/use <hostname>\`. Full re-onboard (rsync + install.sh" \
        "+ jasper-doctor): \`bash scripts/onboard.sh <hostname> --adopt\`. See" \
        "[AGENTS.md](AGENTS.md) for the full convention." > "${REPO_ROOT}/CLAUDE.local.md"
}

# verify_or_record_peer_id <remote_id> <env_file> [accept_new]
#
# The deploy's identity guard (TOFU). An mDNS name is transport, not identity: after an Avahi
# collision rename or a re-image, PI_HOST can resolve to a DIFFERENT speaker. The first deploy
# records the target's /var/lib/jasper/peer_id in .env.local, and later deploys compare.
#
# Echoes one token:
#   unavailable    the remote value is not a peer_id (no file, or not a UUID): skip
#   no_state_file  no .env.local to record into: skip
#   recorded       first contact, PI_PEER_ID=<id> appended
#   match
#   rerecorded     a mismatch with accept_new=1: the record is replaced
#   mismatch       the caller must abort
# Returns 1 only on mismatch.
verify_or_record_peer_id() {
    local remote_id="$1" env_file="$2" accept_new="${3:-}"
    remote_id="$(printf '%s' "$remote_id" | tr -d '[:space:]')"
    # install.sh writes a lowercase UUID. A sudo prompt or an error string in the capture must
    # never be recorded or compared.
    if [[ ! "$remote_id" =~ ^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$ ]]; then
        echo "unavailable"
        return 0
    fi
    if [[ ! -f "$env_file" ]]; then
        echo "no_state_file"
        return 0
    fi
    local recorded
    recorded="$(build_manifest_value "$(cat "$env_file")" PI_PEER_ID)"
    if [[ -z "$recorded" ]]; then
        # A hand-edited file can lack the last newline; the append would then corrupt the last
        # line (`PI_USER=piPI_PEER_ID=…`). $() is empty when the last byte is a newline.
        if [[ -s "$env_file" && -n "$(tail -c 1 "$env_file")" ]]; then
            printf '\n' >> "$env_file"
        fi
        printf 'PI_PEER_ID=%s\n' "$remote_id" >> "$env_file"
        echo "recorded"
        return 0
    fi
    if [[ "$recorded" == "$remote_id" ]]; then
        echo "match"
        return 0
    fi
    if [[ "$accept_new" == "1" ]]; then
        if sed -i.bak "s/^PI_PEER_ID=.*/PI_PEER_ID=${remote_id}/" "$env_file" 2>/dev/null; then
            rm -f "${env_file}.bak"
            echo "rerecorded"
            return 0
        fi
        rm -f "${env_file}.bak"
        # Not rewritten: report the mismatch, so that no unverified deploy goes on.
    fi
    echo "mismatch recorded=${recorded} remote=${remote_id}"
    return 1
}

# build_manifest_value <text> <key>
# The last KEY=value of a text, or "": .env.local, a build.txt, or a `systemctl show` reply, whose
# properties come in D-Bus order, not in the order asked for. `ssh -tt` rewrites line endings to
# CRLF. No match is not an error under pipefail. In a UTF-8 locale, the tr and sed of macOS stop at a
# byte that is not UTF-8, and the lines after it would be lost.
build_manifest_value() {
    local manifest="$1" key="$2"
    local -x LC_ALL=C
    printf '%s\n' "$manifest" | tr -d '\r' \
        | sed -n "s/^${key}=//p" | tail -n1 | tr -d '[:space:]'
    return 0
}

# _is_ancestor <maybe_ancestor> <descendant>
# Echoes yes, no or error. `git merge-base --is-ancestor` exits >1 when git itself failed (an
# object read race, a lock), and a bare `if` would read that as "no".
_is_ancestor() {
    local rc=0
    git merge-base --is-ancestor "$1" "$2" 2>/dev/null || rc=$?
    case "$rc" in
        0) echo "yes" ;;
        1) echo "no" ;;
        *) echo "error" ;;
    esac
    return 0
}

# classify_deploy_direction <local_sha> <installed_sha>
#
# The commit to deploy against the one in the Pi's build manifest, in this checkout's history,
# without the `-dirty` suffix. Echoes one token:
#
#   same               the installed commit again
#   forward            installed is an ancestor of local
#   downgrade          local is an ancestor of installed: this deploy would REVERT commits
#   diverged           neither contains the other (two branches deploy to one Pi)
#   unknown_installed  the installed commit is not in this history, or git failed: the caller
#                      fetches and tries once more
#
# Always returns 0: the caller owns the override and so the abort.
classify_deploy_direction() {
    local local_sha="${1%-dirty}" installed_sha="${2%-dirty}"
    if [[ -z "$local_sha" || -z "$installed_sha" ]]; then
        echo "unknown_installed"
        return 0
    fi
    if [[ "$local_sha" == "$installed_sha" ]]; then
        echo "same"
        return 0
    fi
    if ! git cat-file -e "${installed_sha}^{commit}" 2>/dev/null; then
        echo "unknown_installed"
        return 0
    fi
    case "$(_is_ancestor "$installed_sha" "$local_sha")" in
        yes) echo "forward"; return 0 ;;
        error) echo "unknown_installed"; return 0 ;;
    esac
    case "$(_is_ancestor "$local_sha" "$installed_sha")" in
        yes) echo "downgrade"; return 0 ;;
        error) echo "unknown_installed"; return 0 ;;
    esac
    echo "diverged"
    return 0
}

# classify_installed_vs_main <installed_sha> [main_ref]
#
# Is the build that the Pi runs current with origin/main? Two states and never a commit count: 1
# or 120 commits behind, the action is the same. Echoes one token:
#
#   current   origin/main's tip or a descendant
#   behind    anything else
#   unknown   no SHA, no origin/main, the commit is not in this checkout, or git failed
#
# Advisory: always returns 0, never blocks a deploy.
classify_installed_vs_main() {
    local installed_sha="${1%-dirty}" main_ref="${2:-origin/main}"
    if [[ -z "$installed_sha" ]]; then
        echo "unknown"
        return 0
    fi
    if ! git rev-parse --verify --quiet "${main_ref}^{commit}" >/dev/null 2>&1; then
        echo "unknown"
        return 0
    fi
    if ! git cat-file -e "${installed_sha}^{commit}" 2>/dev/null; then
        echo "unknown"
        return 0
    fi
    case "$(_is_ancestor "$main_ref" "$installed_sha")" in
        yes) echo "current"; return 0 ;;
        error) echo "unknown"; return 0 ;;
    esac
    echo "behind"
    return 0
}

# oom_killed_units <kernel_log_text>
# The distinct systemd units of the OOM victims, from the cgroup-v2 task_memcg=/oom_memcg= fields;
# empty on a kernel without them. The unit and not the process name decides (ADR-0174): a console
# script such as jasper-voice runs as `python3`. No match is not an error under pipefail.
oom_killed_units() {
    local text="$1"
    printf '%s\n' "$text" \
        | grep -oE '(task_memcg|oom_memcg)=[^,[:space:]]+' 2>/dev/null \
        | grep -oE '[A-Za-z0-9@._-]+\.service' 2>/dev/null \
        | sort -u || true
    return 0
}

# oom_killed_comms <kernel_log_text>
# The distinct process names of the victims, for the reader. The only sign of a build tool
# (cc1plus, cargo), which runs outside a named .service.
oom_killed_comms() {
    local text="$1"
    {
        printf '%s\n' "$text" \
            | grep -oE 'Killed process [0-9]+ \([^)]+\)' 2>/dev/null \
            | sed -E 's/.*\(([^)]+)\)/\1/' || true
        printf '%s\n' "$text" \
            | grep -oE '[, ]task=[^,]+' 2>/dev/null \
            | sed -E 's/.*task=//' || true
    } | sed '/^[[:space:]]*$/d' | sort -u
    return 0
}

# oom_unit_is_production <unit_name>
# 0 when the unit is a live daemon, whose death in an update is an incident (ADR-0174). A test holds
# the names in step with UNITS in jasper/cli/doctor/units.py.
oom_unit_is_production() {
    case "$1" in
        jasper-*.service|nginx.service|shairport-sync.service|librespot.service|\
        nqptp.service|bluealsa.service|bluealsa-aplay.service|bt-agent.service)
            return 0
            ;;
        *)
            return 1
            ;;
    esac
}

# ssh_host_key_changed_advice <ssh-target> [captured-ssh-stderr]
# When ssh refused a CHANGED host key, print the remedy and return 0; else return 1, silently.
# StrictHostKeyChecking=accept-new trusts a first key and refuses a changed one, which is what a
# re-image under the same hostname gives (#2114). Without a captured stderr, ask the host again.
#
# ssh's stderr decides: exit 255 is every transport failure. The operator removes the old key,
# because a changed key is also what a machine-in-the-middle looks like.
ssh_host_key_changed_advice() {
    local target="$1" text="${2-}" host="${1##*@}"
    if [[ $# -lt 2 ]]; then
        text="$(ssh "${SSH_BATCH_OPTS[@]}" "$target" true 2>&1 >/dev/null || true)"
    fi
    [[ "$text" == *"REMOTE HOST IDENTIFICATION HAS CHANGED"* ]] || return 1
    cat >&2 <<EOF

${host} presented a DIFFERENT SSH host key than the one this laptop
recorded, so ssh refused to connect (accept-new trusts a first key,
never a changed one). Re-imaging a Pi under the same hostname does
exactly this.

If you re-imaged or replaced this Pi, forget the old key and re-run:

    ssh-keygen -R ${host}

Nothing here removes it for you: a changed host key is also what a
machine-in-the-middle looks like, so that decision is yours.
EOF
}
