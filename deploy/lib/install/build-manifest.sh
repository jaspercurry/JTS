#!/usr/bin/env bash

# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

# The build SHA and the verified-install build manifest for deploy/install.sh.

# The short SHA of THIS install run: the deploy environment (the normal path), then git in
# the checkout, then the previous manifest, then "unknown". The app.css cache key and the
# manifest use the same value.
resolve_build_sha_short() {
    local sha="${JASPER_DEPLOY_SHA:-}"
    if [[ -z "${sha}" ]] && command -v git >/dev/null 2>&1 && \
       { [[ -d "${REPO_DIR}/.git" ]] || git -C "${REPO_DIR}" rev-parse --git-dir >/dev/null 2>&1; }; then
        sha=$(git -C "${REPO_DIR}" rev-parse --short HEAD 2>/dev/null || true)
    fi
    if [[ -z "${sha}" && -f "${STATE_DIR}/build.txt" ]]; then
        sha=$(grep -E '^JASPER_GIT_SHA=' "${STATE_DIR}/build.txt" 2>/dev/null | head -1 | cut -d= -f2-)
    fi
    printf '%s\n' "${sha:-unknown}"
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
    git_full="${JASPER_DEPLOY_SHA_FULL:-}"
    git_branch="${JASPER_DEPLOY_BRANCH:-}"
    if [[ ( -z "${git_full}" || -z "${git_branch}" ) ]] && command -v git >/dev/null 2>&1 && \
       { [[ -d "${REPO_DIR}/.git" ]] || git -C "${REPO_DIR}" rev-parse --git-dir >/dev/null 2>&1; }; then
        [[ -z "${git_full}" ]] && git_full=$(git -C "${REPO_DIR}" rev-parse HEAD 2>/dev/null || true)
        [[ -z "${git_branch}" ]] && git_branch=$(git -C "${REPO_DIR}" rev-parse --abbrev-ref HEAD 2>/dev/null || true)
    fi
    if [[ ( -z "${git_full}" || -z "${git_branch}" ) && -f "${STATE_DIR}/build.txt" ]]; then
        [[ -z "${git_full}" ]] && git_full=$(grep -E '^JASPER_GIT_SHA_FULL=' "${STATE_DIR}/build.txt" 2>/dev/null | head -1 | cut -d= -f2-)
        [[ -z "${git_branch}" ]] && git_branch=$(grep -E '^JASPER_GIT_BRANCH=' "${STATE_DIR}/build.txt" 2>/dev/null | head -1 | cut -d= -f2-)
    fi
    git_full="${git_full:-unknown}"
    git_branch="${git_branch:-unknown}"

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
