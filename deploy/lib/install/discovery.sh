#!/usr/bin/env bash

# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

# mDNS discovery for deploy/install.sh: the jasper-control advert, the peering template and peer_id.

install_avahi_jasper_control() {
    # The advert carries the speaker name for /rooms, so the live file is RENDERED. The
    # template stays OUT of /etc/avahi/services/: Avahi would parse it. A rename on
    # /speaker/ renders it again.
    install -d -m 0755 /etc/jasper/avahi-templates
    install -m 0644 \
        "${REPO_DIR}/deploy/avahi/jasper-control.service.template" \
        /etc/jasper/avahi-templates/jasper-control.service

    # The non-root jasper-control writes jasper-peer.service here, and os.replace needs
    # WRITE on the directory; ReadWritePaths= does not give that. setgid: new files inherit
    # group jasper. An avahi upgrade can reset the directory to root:root 0755, and the
    # next deploy repairs it.
    install -d -m 2775 -g jasper /etc/avahi/services
    # _jasper-control._tcp must always be advertised: /rooms and the doctor need it. A
    # failed render falls back to the static file below.
    local rendered=0
    if [[ -x "${INSTALL_DIR}/.venv/bin/python" ]] \
       && "${INSTALL_DIR}/.venv/bin/python" - <<'PY'
import sys

from jasper.identity.control_advert import render_control_advert

# name=None -> read the current /speaker name (env-first then
# /var/lib/jasper/speaker_name.env), empty -> hostname default, so the
# TXT is never empty. render_control_advert only atomic-writes the file;
# Avahi picks up the change on its own via inotify.
sys.exit(0 if render_control_advert() else 1)
PY
    then
        rendered=1
        echo "  Advertised _jasper-control._tcp via avahi (port 8780, name= TXT)"
    fi

    if [[ "${rendered}" != "1" ]]; then
        # No venv yet, or the render failed. The static file has no name TXT until the next
        # good render.
        echo "  WARNING: control-advert render unavailable; installing static jasper-control.service (no name= TXT)"
        install -m 0644 \
            "${REPO_DIR}/deploy/avahi/jasper-control.service" \
            /etc/avahi/services/jasper-control.service
        # Avahi also sees new files through inotify, but a reload is more certain on a first
        # install. The daemon may not run yet on a fresh image.
        systemctl reload avahi-daemon 2>/dev/null \
            || systemctl restart avahi-daemon 2>/dev/null \
            || true
        echo "  Advertised _jasper-control._tcp via avahi (port 8780)"
    fi
}

ensure_peer_id() {
    # Peers know this speaker by it across reboots. Replace it only when nothing usable is
    # there: jasper/peering/config.py and verify_or_record_peer_id in scripts/_lib.sh accept
    # any non-empty id, and a new one makes the next deploy abort as after a re-image. The
    # strip equals theirs, so that a trailing CR means the same in all three places.
    local file="${STATE_DIR}/peer_id" pid tmp
    if [[ -f "${file}" ]] \
        && [[ -n "$(tr -d '[:space:]' 2>/dev/null < "${file}")" ]]; then
        return 0
    fi
    pid="$(tr -d '[:space:]' 2>/dev/null < /proc/sys/kernel/random/uuid || true)"
    if [[ -z "${pid}" ]]; then
        echo "  ERROR: could not generate peer_id (kernel uuid unreadable)" >&2
        exit 1
    fi
    tmp="$(mktemp "${STATE_DIR}/.peer_id.XXXXXX")"
    printf '%s\n' "${pid}" > "${tmp}"
    chmod 0644 "${tmp}"
    mv -f "${tmp}" "${file}"
    echo "  Generated stable peer_id at ${file}"
}

install_peering_template() {
    # OUT of /etc/avahi/services/: Avahi would parse its placeholders. jasper-control's
    # peering daemon renders it there while JASPER_PEERING=on in peering.env (the
    # /sound/pair/ page). With peering off, this speaker is invisible to the others.
    install -d -m 0755 /etc/jasper/avahi-templates
    install -m 0644 \
        "${REPO_DIR}/deploy/avahi/jasper-peer.service.template" \
        /etc/jasper/avahi-templates/jasper-peer.service
    ensure_state_dir
    ensure_peer_id
    echo "  Peering template installed; peering is OFF by default — enable at http://${JASPER_HOSTNAME:-jts.local}/sound/pair/"
}
