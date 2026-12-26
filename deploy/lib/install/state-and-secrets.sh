#!/usr/bin/env bash

# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

# State directory, secret compartments and the voice-provider manifest, for
# deploy/install.sh. Only the installer sources this. The functions need its path
# variables and `set -euo pipefail` from the sourcing shell.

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
    local jasper_gid base sidecar
    jasper_gid="$(getent group jasper | cut -d: -f3 || true)"
    if [[ ! "${jasper_gid}" =~ ^[0-9]+$ ]]; then
        echo "  ERROR: could not resolve numeric jasper group id for shared-state heal" >&2
        return 1
    fi

    # Most of these paths are below a group-writable directory, so a root deploy must not
    # use a chgrp or chmod that follows a path: a group member could put a symlink there
    # between the check and the change. O_NOFOLLOW + fstat pins the inode first; an
    # unexpected type aborts the install.
    #
    # Spec kinds: `f` regular file, `d` directory.
    local -a heal_specs=()
    # The graphs of CamillaDSP: jasper-web and jasper-control read them.
    for base in "${CAMILLA_CONFIGS_DIR}"/*.yml; do
        heal_specs+=("f:0640:${base}")
    done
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
        # jasper-control reads these from disk as group `jasper`: it is not restarted when
        # a page saves, so systemd's EnvironmentFile= gives it old values.
        "f:0640:${ENV_DIR}/jasper.env"
        "f:0640:${STATE_DIR}/voice_provider.env"
        "f:0640:${STATE_DIR}/household_secret"
        "f:0640:${STATE_DIR}/sound_profile.json"
        "f:0640:${STATE_DIR}/sound_settings.json"
        "f:0640:${STATE_DIR}/transit.env"
        "f:0640:${STATE_DIR}/weather.env"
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
    install -m 0644 "${REPO_DIR}/deploy/tmpfiles/jts-secrets.conf" /etc/tmpfiles.d/
    # setgid: new files inherit group jasper-secrets.
    install -d -m 2770 -g jasper-secrets "${SECRETS_DIR}"
}

# The Home Assistant token and the Spotify credentials and token cache, for jasper-voice,
# jasper-control, jasper-mux and jasper-web. A sibling of STATE_DIR for the reason above.
ensure_intsecrets_dir() {
    install -m 0644 "${REPO_DIR}/deploy/tmpfiles/jts-intsecrets.conf" /etc/tmpfiles.d/
    # setgid: a refreshed OAuth token file inherits group jasper-intsecrets.
    install -d -m 2770 -g jasper-intsecrets "${INTSECRETS_DIR}"
}

# Repairs drift: a manual `chmod o+r` or a restored backup would otherwise stay open. The
# tmpfiles spec holds the mode of each file: a group member can put a symlink into these
# folders, and systemd-tmpfiles follows none. `chown -R` changes the link, not its target.
reassert_secrets_compartment_perms() {
    ensure_secrets_dir
    chown -R root:jasper-secrets "${SECRETS_DIR}" 2>/dev/null || true
    systemd-tmpfiles --create /etc/tmpfiles.d/jts-secrets.conf
    migrate_voice_keys_split
    migrate_google_routes_key
}

reassert_intsecrets_compartment_perms() {
    ensure_intsecrets_dir
    chown -R root:jasper-intsecrets "${INTSECRETS_DIR}" 2>/dev/null || true
    systemd-tmpfiles --create /etc/tmpfiles.d/jts-intsecrets.conf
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
}

# Never fails the install: the speaker works without either result.
adopt_active_wifi() {
    "${INSTALL_DIR}/.venv/bin/python" -m jasper.net.wifi \
        || echo "  WARN: could not harden or stash the active Wi-Fi profile" >&2
}
