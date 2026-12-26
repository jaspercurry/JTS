#!/usr/bin/env bash

# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

# Management web surface for deploy/install.sh: landing page, nginx, polkit rules, writable dirs.

install_management_static_assets() {
    local index_src="$1"
    local app_css_ver

    install -d -m 0755 /usr/share/jasper-web
    install -m 0644 "${index_src}" /usr/share/jasper-web/index.html
    # Not from build.txt: the manifest is written LAST, so it still holds the SHA of
    # the previous install.
    app_css_ver="$(resolve_build_sha_short)"
    [[ -n "${app_css_ver}" && "${app_css_ver}" != "unknown" ]] || app_css_ver="dev"
    # The renderer reads the profile marker, which this run already wrote.
    if ! PYTHONPATH="${REPO_DIR}" python3 -m jasper.web.landing \
            /usr/share/jasper-web/index.html \
            --app-css-version "${app_css_ver}" \
            --hub-dir /usr/share/jasper-web; then
        echo "  ERROR: failed to render the landing page; refusing to ship a broken page" >&2
        return 1
    fi
    echo "  landing page + /sound/ and /assistant/ hubs: rendered (capabilities, icon sprite)"
    install_web_assets
}

tune_nginx_worker_processes() {
    # `auto` starts one worker per core for a loopback-only management proxy: ~14 MB
    # Pss on a Pi 5. One is enough.
    #
    # Rewritten in nginx.conf, not in a file under modules-enabled/: nginx rejects a
    # second main-context worker_processes as a duplicate, and `nginx -t` would then
    # fail each install. nginx.conf is a dpkg conffile, so a package upgrade reports it
    # as changed and keeps this copy. To undo, put `worker_processes auto;` back by
    # hand.
    #
    # Every failure below leaves the packaged value and does not fail the deploy.
    local main="${JTS_NGINX_MAIN_CONF:-/etc/nginx/nginx.conf}"
    if [[ ! -f "${main}" ]]; then
        echo "  ${main} not present; skipping nginx worker tuning."
        return 0
    fi
    local tmp mode
    if ! tmp="$(mktemp "${main}.jts.XXXXXX" 2>/dev/null)"; then
        echo "  WARN: could not stage an ${main} rewrite; workers left as packaged."
        return 0
    fi
    if ! sed -E 's/^([[:space:]]*)worker_processes[[:space:]]+[^;]+;/\1worker_processes 1;/' \
            "${main}" > "${tmp}"; then
        rm -f "${tmp}"
        echo "  WARN: could not rewrite ${main}; workers left as packaged."
        return 0
    fi
    if ! grep -qE '^[[:space:]]*worker_processes[[:space:]]+1;' "${tmp}"; then
        printf 'worker_processes 1;\n' >> "${tmp}"
    fi
    if cmp -s "${tmp}" "${main}"; then
        rm -f "${tmp}"
        return 0
    fi
    mode="$(stat -c '%a' "${main}" 2>/dev/null || stat -f '%Lp' "${main}" 2>/dev/null || true)"
    if ! { chmod "${mode:-644}" "${tmp}" && mv -f "${tmp}" "${main}"; }; then
        rm -f "${tmp}"
        echo "  WARN: could not publish ${main}; workers left as packaged."
        return 0
    fi
    echo "  nginx worker_processes pinned to 1 in ${main}"
}

install_nginx_site_conf() {
    # <site conf source> <nginx config root>. The site conf holds the listener and
    # includes its routes from ${root}/snippets/ by absolute path.
    #
    # A conf in sites-enabled is on disk at once, and the next nginx restart loads it
    # (Restart=always), so what `nginx -t` rejects is put back, with each snippet, from a
    # snapshot directory outside sites-enabled: nginx.conf includes that one without a
    # filter. Remove this guard when the conf comes from a package that tests first.
    local src="${1}" root="${2}" prev="${2}/.jasper-site-prev" rel="" snip=""
    local site="sites-enabled/jasper.conf"
    local -a snips=("${REPO_DIR}"/deploy/nginx/*.conf)
    local -a rels=("${site}")
    for snip in "${snips[@]}"; do
        rels+=("snippets/${snip##*/}")
    done
    rm -rf "${prev}"
    install -d -m 0755 "${root}/snippets" "${prev}"
    for rel in "${rels[@]}"; do
        [[ -f "${root}/${rel}" ]] || continue
        cp -a "${root}/${rel}" "${prev}/"
    done
    for snip in "${snips[@]}"; do
        install -m 0644 "${snip}" "${root}/snippets/${snip##*/}"
    done
    install -m 0644 "${src}" "${root}/${site}"
    # nginx-light's enabled `default` site clashes with our default_server.
    rm -f "${root}/sites-enabled/default"
    if ! nginx -t; then
        echo "  ERROR: event=install.nginx_conf_rejected src=${src}" >&2
        for rel in "${rels[@]}"; do
            rm -f "${root}/${rel}"
            [[ -f "${prev}/${rel##*/}" ]] || continue
            cp -a "${prev}/${rel##*/}" "${root}/${rel}"
        done
        rm -rf "${prev}"
        return 1
    fi
    rm -rf "${prev}"
    systemctl enable --now nginx 2>/dev/null || true
    systemctl reload nginx
    # A running jasper-web has the routes of the old code; its .socket starts the
    # new one.
    systemctl stop jasper-web.service 2>/dev/null || true
}

NGINX_PUBLIC_SURFACE="http://<host>/{,sources/,sound/,assistant/,system/} are live"

install_nginx_site() {
    install_management_static_assets "${REPO_DIR}/deploy/index.html"
    tune_nginx_worker_processes
    install_nginx_site_conf "${REPO_DIR}/deploy/nginx-jasper.conf" /etc/nginx
    echo "  nginx reloaded — ${NGINX_PUBLIC_SURFACE}"
}

install_streambox_nginx_site() {
    install_management_static_assets "${REPO_DIR}/deploy/index.html"
    tune_nginx_worker_processes
    install_nginx_site_conf "${REPO_DIR}/deploy/nginx-jasper-streambox.conf" /etc/nginx
    echo "  streambox nginx reloaded — ${NGINX_PUBLIC_SURFACE}"
}

install_jasper_control_polkit() {
    # Without this grant each systemctl, reboot and poweroff of the non-root
    # jasper-control is DENIED with "Interactive authentication required", and the
    # recovery paths break without a sign. polkitd reloads its rules by itself.
    install -d -m 0755 /etc/polkit-1/rules.d
    install -m 0644 \
        "${REPO_DIR}/deploy/polkit/49-jasper-control.rules" \
        /etc/polkit-1/rules.d/49-jasper-control.rules
    echo "  Installed polkit rule for jasper-control (manage-units allowlist + reboot/power-off)"
}

install_jasper_web_polkit() {
    # NetworkManager's implicit defaults DENY a sessionless daemon to scan, connect,
    # forget, switch the radio and read a PSK again. Without this grant /wifi/ cannot
    # repair a headless speaker, which often has no Ethernet.
    install -d -m 0755 /etc/polkit-1/rules.d
    install -m 0644 \
        "${REPO_DIR}/deploy/polkit/49-jasper-web.rules" \
        /etc/polkit-1/rules.d/49-jasper-web.rules
    echo "  Installed polkit rule for jasper-web (NetworkManager wifi management)"
}

widen_jasper_web_writable_dirs() {
    # jasper-web replaces files in both directories, and os.replace() needs WRITE on the
    # DIRECTORY: main.conf for the BlueZ name (/speaker/) and the CamillaDSP profiles of
    # /sound/. setgid: new files inherit group jasper. jasper-control reads the YAML too,
    # so a root:root 0600 file is repaired to 0640. Root CLIs and web flows share the
    # DSP-apply lock.
    if [[ -d /etc/bluetooth ]]; then
        chgrp jasper /etc/bluetooth 2>/dev/null || true
        chmod 2775 /etc/bluetooth 2>/dev/null || true
    fi
    install -d -m 2775 -g jasper /var/lib/camilladsp/configs
    touch /var/lib/camilladsp/configs/.dsp_apply.lock
    chgrp jasper /var/lib/camilladsp/configs/.dsp_apply.lock 2>/dev/null || true
    chmod 0660 /var/lib/camilladsp/configs/.dsp_apply.lock 2>/dev/null || true
    find /var/lib/camilladsp/configs -maxdepth 1 -type f -name '*.yml' \
        -exec chgrp jasper {} + -exec chmod 0640 {} + 2>/dev/null || true
    # NOT here: files under the group-writable /var/lib/jasper. A chgrp or chmod that
    # follows a path there is a local privilege escalation, because a group member can put
    # a symlink onto a root file. heal_shared_state_modes pins each inode first.
    echo "  Widened /etc/bluetooth + /var/lib/camilladsp/configs to root:jasper 2775 (jasper-web writes)"
}
