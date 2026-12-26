#!/usr/bin/env bash

# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

# The build SHA and the verified-install build manifest for deploy/install.sh.

# _build_fact <value from the deploy> <git rev-parse argument>...
# A fact of THIS install run: from the deploy (the normal path), then from git in
# the checkout, else "unknown". Never from the previous manifest: that names a build
# which this run replaces.
_build_fact() {
    local value="$1"
    shift
    [[ -n "${value}" ]] || value="$(git -C "${REPO_DIR}" rev-parse "$@" 2>/dev/null || true)"
    printf '%s\n' "${value:-unknown}"
}

# The app.css cache key and the manifest use the same value.
resolve_build_sha_short() {
    _build_fact "${JASPER_DEPLOY_SHA:-}" --short HEAD
}

write_build_manifest() {
    # The VERIFIED-INSTALL marker: the final mutation of main(), so under `set -e` every
    # step above completed. An aborted install leaves the PREVIOUS manifest, so the deploy
    # direction guard and /system/ never name a SHA that the box does not run. See ADR-0172.
    #
    # JASPER_INSTALL_STATUS=ok says only that the install completed. The deploy verifier
    # checks the health of the daemons after the restart.
    local git_sha git_full git_branch
    git_sha="$(resolve_build_sha_short)"
    git_full="$(_build_fact "${JASPER_DEPLOY_SHA_FULL:-}" HEAD)"
    git_branch="$(_build_fact "${JASPER_DEPLOY_BRANCH:-}" --abbrev-ref HEAD)"

    # Atomic: a power cut must never leave half a line for the direction guard. No
    # `install -d` for STATE_DIR: it would reset the group-writable mode.
    local tmp="${STATE_DIR}/build.txt.tmp.$$"
    cat > "${tmp}" <<EOF
JASPER_GIT_SHA=${git_sha}
JASPER_GIT_SHA_FULL=${git_full}
JASPER_GIT_BRANCH=${git_branch}
JASPER_INSTALL_AT=$(date -Iseconds)
JASPER_INSTALL_STATUS=ok
EOF
    chmod 0644 "${tmp}"
    mv -f "${tmp}" "${STATE_DIR}/build.txt"
    echo "  Build manifest (verified install): ${git_sha} on ${git_branch}"
}
