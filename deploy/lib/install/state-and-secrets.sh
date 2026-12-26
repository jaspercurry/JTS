#!/usr/bin/env bash

# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

# State directory, secret compartments and the voice-provider manifest, for
# deploy/install.sh. Only the installer sources this. The functions need ENV_DIR,
# STATE_DIR and INSTALL_DIR, and `set -euo pipefail`, from the sourcing shell.

ensure_state_dir() {
    # `install -d -m` re-chmods an EXISTING directory: a 0770 dir would go to 0750
    # for a moment at each call, and a jasper-group writer would get EACCES.
    [[ -d "${STATE_DIR}" ]] || install -d -m 0750 "${STATE_DIR}"
    # 0770: the non-root daemons replace files here by tempfile and rename, which
    # needs write on the directory. The group does not exist yet on a fresh install.
    if getent group jasper >/dev/null 2>&1; then
        chgrp jasper "${STATE_DIR}" 2>/dev/null || true
        chmod 0770 "${STATE_DIR}" 2>/dev/null || true
    fi
}

# Shared, multi-writer state files must be 0660. jasper-voice is the only
# StateDirectory=jasper owner, so its restart re-chowns the tree to its user, and
# another writer of the group then cannot write a 0644 file that it no longer owns:
# the voice databases raise "attempt to write a readonly database". The daemons'
# UMask=0007 covers new files.
#
# An ALLOWLIST, not a recursive chmod: that would also open the single-writer files in
# STATE_DIR to the group.
heal_shared_state_modes() {
    local group_line jasper_gid base sidecar
    group_line="$(getent group jasper 2>/dev/null || true)"
    [[ -n "${group_line}" ]] || return 0
    jasper_gid="$(printf '%s\n' "${group_line}" | awk -F: 'NR == 1 { print $3 }')"
    if [[ ! "${jasper_gid}" =~ ^[0-9]+$ ]]; then
        echo "  ERROR: could not resolve numeric jasper group id for shared-state heal" >&2
        return 1
    fi

    # These paths are below a group-writable directory, so a root deploy must not use a
    # chgrp or chmod that follows a path: a group member could put a symlink there
    # between the check and the change. O_NOFOLLOW + fstat pins the inode first; an
    # unexpected type aborts the install.
    #
    # Spec kinds: `f` regular file, `d` directory.
    local -a heal_specs=()
    for base in \
        "${STATE_DIR}/usage.db" \
        "${STATE_DIR}/timers.db" \
        "${STATE_DIR}/wake-events/wake-events.sqlite3"; do
        for sidecar in "${base}" "${base}-wal" "${base}-shm" "${base}-journal"; do
            heal_specs+=("f:0660:${sidecar}")
        done
    done
    heal_specs+=(
        "f:0660:${STATE_DIR}/speaker_volume.json"
        "f:0660:${STATE_DIR}/audio_health_incidents.json"
        "f:0660:${STATE_DIR}/mux_mode.json"
        "f:0640:${STATE_DIR}/output_topology.json"
        "f:0640:${STATE_DIR}/active_speaker_design_draft.json"
        "f:0660:${STATE_DIR}/grouping.env"
        "f:0660:${STATE_DIR}/.grouping.env.lock"
        "f:0660:${STATE_DIR}/source_intent.env"
        "f:0660:${STATE_DIR}/.source_intent.env.lock"
        "f:0660:${STATE_DIR}/source_intent.env.request.lock"
        "f:0660:${STATE_DIR}/source_intent.env.reconcile.lock"
        "d:0770:${STATE_DIR}/wake-events"
        # jasper-control reads it as group `jasper` for /state.
        "f:0640:${STATE_DIR}/active_speaker_baseline_profile.json"
        # Shared by the measurement daemon and the /sound/ commissioning pages.
        # install_camilladsp() creates them; this repairs a box where a UMask=0077
        # writer made them root:root 0700 first.
        "d:2770:${STATE_DIR}/active_speaker"
        "d:2770:${STATE_DIR}/active_speaker/campaigns"
        "d:2770:${STATE_DIR}/active_speaker/sessions"
        "d:2770:${STATE_DIR}/active_speaker_captures"
        "d:2770:${STATE_DIR}/active_speaker_sweeps"
        "d:2770:${STATE_DIR}/active_speaker_stimuli"
    )
    /usr/bin/python3 - "${jasper_gid}" "${heal_specs[@]}" <<'PY'
import os
import stat
import sys

gid = int(sys.argv[1])
for spec in sys.argv[2:]:
    kind, mode_text, path = spec.split(":", 2)
    flags = os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW | os.O_NONBLOCK
    if kind == "d":
        flags |= os.O_DIRECTORY
    try:
        fd = os.open(path, flags)
    except FileNotFoundError:
        continue
    except OSError as exc:
        raise SystemExit(
            f"ERROR: refusing unsafe shared-state path {path}: {exc}"
        ) from exc
    try:
        file_stat = os.fstat(fd)
        expected = stat.S_ISDIR(file_stat.st_mode) if kind == "d" else stat.S_ISREG(file_stat.st_mode)
        if not expected:
            raise SystemExit(
                f"ERROR: refusing unexpected shared-state file type at {path}"
            )
        # O_NOFOLLOW stops a SYMLINK redirect, but not a HARDLINK: a group
        # member could pre-create one of these names as a hardlink onto a
        # root-owned file, and fstat would see a plain regular file. A file we
        # own or created has st_nlink == 1; more than one name means the inode
        # is aliased elsewhere, so refuse rather than fchown/fchmod a target we
        # cannot see. Holds regardless of the fs.protected_hardlinks sysctl.
        if not stat.S_ISDIR(file_stat.st_mode) and file_stat.st_nlink != 1:
            raise SystemExit(
                f"ERROR: refusing hardlinked shared-state path {path}"
            )
        os.fchown(fd, -1, gid)
        os.fchmod(fd, int(mode_text, 8))
    finally:
        os.close(fd)
PY
}

# The LLM API keys, the Google client secret and the OAuth token tree, for jasper-voice
# and jasper-web only. A SIBLING of STATE_DIR: that is jasper-voice's StateDirectory, and
# its recursive chown would give these files to group `jasper`, so to each daemon.
ensure_secrets_dir() {
    getent group jasper-secrets >/dev/null 2>&1 || return 0
    if [[ -f "${REPO_DIR}/deploy/tmpfiles/jts-secrets.conf" ]]; then
        install -m 0644 "${REPO_DIR}/deploy/tmpfiles/jts-secrets.conf" \
            /etc/tmpfiles.d/ 2>/dev/null || true
    fi
    # setgid: new files inherit group jasper-secrets.
    install -d -m 2770 -g jasper-secrets "${SECRETS_DIR}"
}

# The Home Assistant token and the Spotify credentials and token cache, for jasper-voice,
# jasper-control, jasper-mux and jasper-web. A sibling of STATE_DIR for the reason above.
ensure_intsecrets_dir() {
    getent group jasper-intsecrets >/dev/null 2>&1 || return 0
    if [[ -f "${REPO_DIR}/deploy/tmpfiles/jts-intsecrets.conf" ]]; then
        install -m 0644 "${REPO_DIR}/deploy/tmpfiles/jts-intsecrets.conf" \
            /etc/tmpfiles.d/ 2>/dev/null || true
    fi
    # setgid: a refreshed OAuth token file inherits group jasper-intsecrets.
    install -d -m 2770 -g jasper-intsecrets "${INTSECRETS_DIR}"
}

# Repairs drift: a manual `chmod o+r` or a restored backup would otherwise stay open. The
# doctor's check_jasper_secrets_compartment fails on such a file.
reassert_secrets_compartment_perms() {
    getent group jasper-secrets >/dev/null 2>&1 || return 0
    ensure_secrets_dir

    local new_google="${SECRETS_DIR}/google"
    local new_creds="${SECRETS_DIR}/google_credentials.env"
    local stash="${SECRETS_DIR}/wifi_guardian.env"

    # setgid works on NEW files only, so the chown repairs what is already there.
    install -d -m 2770 -g jasper-secrets "${new_google}" "${new_google}/tokens"
    chown -R root:jasper-secrets "${SECRETS_DIR}" 2>/dev/null || true
    chmod 0640 "${new_creds}" 2>/dev/null || true
    chmod 0640 "${new_google}/accounts.json" 2>/dev/null || true
    find "${new_google}/tokens" -type f -name '*.json' \
        -exec chmod 0640 {} + 2>/dev/null || true
    # Holds the Wi-Fi password: 0600 and owned by its writer, the /wifi/ page (jasper-web),
    # so that jasper-voice, the other group member, cannot read it.
    if [[ -f "${stash}" && ! -L "${stash}" ]]; then
        chmod 0600 "${stash}" 2>/dev/null || true
        chown -h jasper-web "${stash}" 2>/dev/null || true
    fi

    migrate_voice_keys_split
    migrate_google_routes_key

    # migrate_voice_keys_split sets the mode only when it WRITES the file.
    if [[ -f "${SECRETS_DIR}/voice_keys.env" ]]; then
        chmod 0640 "${SECRETS_DIR}/voice_keys.env" 2>/dev/null || true
    fi
    if [[ -f "${SECRETS_DIR}/google_routes.env" ]]; then
        chmod 0640 "${SECRETS_DIR}/google_routes.env" 2>/dev/null || true
    fi

    # Also shows a syntax error in the tmpfiles spec early.
    systemd-tmpfiles --create --prefix="${SECRETS_DIR}" 2>/dev/null || true
}

# Drift repair, as above. The Spotify caches are read-write for all four users: each can
# refresh and save a token.
reassert_intsecrets_compartment_perms() {
    getent group jasper-intsecrets >/dev/null 2>&1 || return 0
    ensure_intsecrets_dir

    local new_ha="${INTSECRETS_DIR}/home_assistant.env"
    local new_spotify_creds="${INTSECRETS_DIR}/spotify_credentials.env"
    local new_spotify="${INTSECRETS_DIR}/spotify"

    # setgid works on NEW files only, so the chown repairs what is already there.
    install -d -m 2770 -g jasper-intsecrets \
        "${new_spotify}" "${new_spotify}/caches"
    chown -R root:jasper-intsecrets "${INTSECRETS_DIR}" 2>/dev/null || true
    chmod 0640 "${new_ha}" 2>/dev/null || true
    chmod 0640 "${new_spotify_creds}" 2>/dev/null || true
    chmod 0640 "${new_spotify}/accounts.json" 2>/dev/null || true
    find "${new_spotify}/caches" -type f -name '*.json' \
        -exec chmod 0640 {} + 2>/dev/null || true

    # Also shows a syntax error in the tmpfiles spec early.
    systemd-tmpfiles --create --prefix="${INTSECRETS_DIR}" 2>/dev/null || true
}

render_voice_provider_ids_manifest() {
    local provider_ids_file="${STATE_DIR}/voice_provider_ids"
    local python_bin="${JASPER_INSTALL_PYTHON:-${INSTALL_DIR}/.venv/bin/python}"
    local tmp

    ensure_state_dir
    tmp="$(mktemp "${STATE_DIR}/.voice_provider_ids.XXXXXX")"
    if ! "${python_bin}" - <<'PY' > "${tmp}"
from jasper.voice.catalog import provider_ids_manifest_text

print(provider_ids_manifest_text(), end="")
PY
    then
        rm -f "${tmp}" "${provider_ids_file}"
        echo "  warning: could not generate ${provider_ids_file}"
        echo "  jasper-voice will remain parked until a successful install regenerates it"
        return 0
    fi
    chmod 0644 "${tmp}"
    mv "${tmp}" "${provider_ids_file}"
    echo "  voice provider id manifest: ${provider_ids_file}"
}

# An operator can still put a key into jasper.env; the setup pages own the compartments.
# Never remove a key there before the compartment holds a NON-EMPTY value for it: an
# empty line would shadow a later operator value, because the later EnvironmentFile=
# wins (#4442).
_migrate_secret_keys() {
    local keys_env="$1" jasper_env="${ENV_DIR}/jasper.env"
    shift
    getent group jasper-secrets >/dev/null 2>&1 || return 0
    ensure_secrets_dir
    local key val moved=0
    for key in "$@"; do
        if [[ -z "$(jasper_env_file_get "${keys_env}" "${key}")" ]]; then
            val="$(jasper_env_file_get "${jasper_env}" "${key}")" || continue
            [[ -n "${val}" ]] || continue
            # seed_absent keeps any stated key, so an empty placeholder goes first. A
            # value that the page saves while this waits for the lock survives; one that
            # it saves before the unset does not.
            jasper_env_file_unset "${keys_env}" "${key}" 0640
            jasper_env_file_seed_absent "${keys_env}" 0640 2770 "${key}=${val}"
            [[ -n "$(jasper_env_file_get "${keys_env}" "${key}")" ]] || return 1
            moved=1
        fi
        jasper_env_file_unset "${jasper_env}" "${key}" 0640
    done
    if [[ "${moved}" == "1" ]]; then
        echo "  migrated operator API keys -> ${keys_env}"
    fi
}

migrate_voice_keys_split() {
    _migrate_secret_keys "${SECRETS_DIR}/voice_keys.env" \
        GEMINI_API_KEY OPENAI_API_KEY XAI_API_KEY
}

migrate_google_routes_key() {
    _migrate_secret_keys "${SECRETS_DIR}/google_routes.env" GOOGLE_ROUTES_API_KEY
    if [[ -f "${SECRETS_DIR}/google_routes.env" ]]; then
        chmod 0640 "${SECRETS_DIR}/google_routes.env"
    fi
}

# Saves the active Wi-Fi profile as the guardian's recovery stash, for a box that got its
# Wi-Fi from the Imager, raspi-config or nmcli and never opened /wifi/. No WPA-EAP: the
# guardian cannot recreate it.
#
# The PSK is plaintext at 0600, as it is in NetworkManager's own keyfile. Never `echo` it.
#
# Remove this when the /wifi/ page is the only way to set up Wi-Fi.
migrate_wifi_guardian() {
    # Nested, not top-level: tests/test_install_wifi_guardian_migration.py extracts this
    # function with sed, up to the first '}' in column 0.
    #
    # `nmcli -t` escapes ':' in a value as '\:'. A literal '\' stays as it is, as in
    # nm_unescape in deploy/bin/jasper-wifi-guardian; the full parser is
    # jasper.net.wifi._parse_terse.
    _migrate_wifi_unescape_nmcli() {
        printf '%s' "${1//\\:/:}"
    }

    local stash="${SECRETS_DIR}/wifi_guardian.env"

    [[ -f "${stash}" ]] && return 0

    command -v nmcli >/dev/null 2>&1 || return 0

    # TYPE first: it never contains ':', so the first ':' is the field boundary even when
    # NAME has one.
    local active
    active=$(nmcli -t -f TYPE,NAME connection show --active 2>/dev/null \
             | awk -F: '$1 ~ /wifi|wireless/ { sub(/^[^:]*:/, ""); print; exit }')
    active="$(_migrate_wifi_unescape_nmcli "${active}")"
    [[ -z "${active}" ]] && return 0

    # `-s` shows secrets and needs root. A `read` loop, not awk, keeps the PSK out of the
    # argv of another process.
    local ssid="" psk="" key_mgmt=""
    while IFS=: read -r key value; do
        value="$(_migrate_wifi_unescape_nmcli "${value}")"
        case "${key}" in
            "802-11-wireless.ssid")              ssid="${value}" ;;
            "802-11-wireless-security.psk")      psk="${value}" ;;
            "802-11-wireless-security.key-mgmt") key_mgmt="${value}" ;;
        esac
    done < <(
        nmcli -s -t -f \
            802-11-wireless.ssid,\
802-11-wireless-security.psk,\
802-11-wireless-security.key-mgmt \
            connection show "${active}" 2>/dev/null
    )

    [[ -z "${ssid}" ]] && return 0

    [[ "${key_mgmt}" == "wpa-eap" ]] && return 0

    [[ -z "${key_mgmt}" ]] && key_mgmt="none"

    ensure_secrets_dir
    local tmp
    tmp=$(mktemp "${SECRETS_DIR}/.wifi_guardian.XXXXXX")
    # umask first, so that no other user can read the PSK even for a moment.
    (
        umask 077
        cat > "${tmp}" <<EOF
JASPER_WIFI_SSID=${ssid}
JASPER_WIFI_PSK=${psk}
JASPER_WIFI_KEY_MGMT=${key_mgmt}
EOF
    )
    chmod 0600 "${tmp}"
    chown jasper-web "${tmp}" 2>/dev/null || true
    mv "${tmp}" "${stash}"

    echo "  migrate_wifi_guardian: seeded ${stash} from active profile (SSID=${ssid}, key-mgmt=${key_mgmt})"
}

# So that jasper-control, which is not root, can read these from disk: it is not restarted
# when a page saves, so systemd's EnvironmentFile= gives it old values. The pages write
# 0640 themselves; this repairs a file from an old build or a backup. The owner stays:
# readers use the GROUP.
widen_control_secret_env_modes() {
    getent group jasper >/dev/null 2>&1 || return 0

    # The daemons must be able to pass through the directory; each file has its own mode.
    local jasper_env="${ENV_DIR}/jasper.env"
    if [[ -d "${ENV_DIR}" ]]; then
        chmod 0755 "${ENV_DIR}" 2>/dev/null || true
    fi
    if [[ -f "${jasper_env}" ]]; then
        if ! chgrp jasper "${jasper_env}" 2>/dev/null; then
            echo "  ERROR: failed to chgrp ${jasper_env} to jasper" >&2
            return 1
        fi
        if ! chmod 0640 "${jasper_env}" 2>/dev/null; then
            echo "  ERROR: failed to chmod ${jasper_env} to 0640" >&2
            return 1
        fi
    fi

    # Under /var/lib/jasper the group is already right; only the read BIT is missing.
    # transit.env holds a secret, the BusTime API key. household_secret is not
    # overwritten when it exists, so only this repairs its mode.
    #
    # NOT here: wifi_guardian.env. jasper-control does not need the Wi-Fi password, so the
    # file stays 0600.
    #
    # Lock entries: chmod, never unlink, because a live holder may hold the flock.
    local entry f m path
    for entry in voice_provider.env:0640 \
                 household_secret:0640 sound_profile.json:0640 \
                 sound_settings.json:0640 transit.env:0640 weather.env:0640 \
                 .wake_model.env.lock:0660; do
        f="${entry%%:*}"
        m="${entry##*:}"
        path="${STATE_DIR}/${f}"
        if [[ -L "${path}" ]]; then
            echo "  widen_control_secret_env_modes: skipping symlink ${path}"
            continue
        fi
        if [[ -f "${path}" ]]; then
            chmod "${m}" "${path}" 2>/dev/null || true
        fi
    done
    echo "  widen_control_secret_env_modes: config jasper-control reads has its mode (0640, locks 0660)"
}
