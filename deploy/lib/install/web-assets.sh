#!/usr/bin/env bash

# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

# Copies deploy/assets/ to /usr/share/jasper-web/assets/, for deploy/install.sh:
# app.css, fonts/ (with the licence files that must go with them) and, for each other
# directory, its root *.css and js/**/*.js. A new page directory needs NO edit here.
#
# Each copied path goes into assets/.install-manifest, which the doctor's
# check_web_design_assets reads. The temporary file is beside it, not in /tmp (tmpfs), so
# that the rename is atomic: a killed install never leaves a truncated manifest.
#
# JASPER_WEB_SHARE_DIR is the test seam for the destination, here and in that check.
install_web_assets() {
    local web_root="${JASPER_WEB_SHARE_DIR:-/usr/share/jasper-web}"
    local assets_root="${web_root}/assets"
    local manifest="${assets_root}/.install-manifest"
    local manifest_tmp asset_dir page f rel
    install -d -m 0755 "${assets_root}"
    rm -f "${manifest}.tmp."*
    manifest_tmp="$(mktemp "${manifest}.tmp.XXXXXX")"

    _ship() {
        local dest="${assets_root}/${2}"
        [[ -d "${dest%/*}" ]] || install -d -m 0755 "${dest%/*}"
        install -m 0644 "${1}" "${dest}"
        echo "${2}" >> "${manifest_tmp}"
    }

    _ship "${REPO_DIR}/deploy/assets/app.css" "app.css"

    for f in "${REPO_DIR}/deploy/assets/fonts/"*; do
        _ship "${f}" "fonts/$(basename "${f}")"
    done

    for asset_dir in "${REPO_DIR}/deploy/assets/"*/; do
        page="$(basename "${asset_dir}")"
        [[ "${page}" == "fonts" ]] && continue
        if compgen -G "${asset_dir}"*.css > /dev/null; then
            for f in "${asset_dir}"*.css; do
                _ship "${f}" "${page}/$(basename "${f}")"
            done
        fi
        if [[ -d "${asset_dir}js" ]]; then
            while IFS= read -r -d '' f; do
                _ship "${f}" "${page}/${f#"${asset_dir}"}"
            done < <(find "${asset_dir}js" -type f -name '*.js' -print0)
        fi
    done
    LC_ALL=C sort "${manifest_tmp}" -o "${manifest_tmp}"
    chmod 0644 "${manifest_tmp}"
    mv -f "${manifest_tmp}" "${manifest}"

    # Read back from disk, so that the prune and the doctor use the same list. LC_ALL=C on
    # comm too: an ssh session forwards the laptop's LANG, and comm would then compare in
    # another order than the sorted streams.
    LC_ALL=C comm -23 <(find "${assets_root}" ! -type d ! -path "${manifest}" | while IFS= read -r f; do
        printf '%s\n' "${f#"${assets_root}"/}"; done | LC_ALL=C sort) "${manifest}" |
    while IFS= read -r rel; do
        rm -f -- "${assets_root}/${rel}"
        echo "  pruned stale web asset: ${rel}"
    done
    find "${assets_root}" -mindepth 1 -type d -empty -delete
}
