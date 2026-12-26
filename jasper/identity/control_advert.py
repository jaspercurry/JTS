# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Render and install the always-on Avahi advert for `_jasper-control._tcp`.

The advert has no uninstall: room management and LAN automation discover the
speaker through it, so the file must always exist. Its ``name=`` and ``room=``
TXT records are the user's own text, which ``render_service`` XML-escapes.
Rendering never raises; a later /speaker apply or install render is the retry.
"""

from __future__ import annotations

import logging

from jasper.net import avahi_service
from jasper.identity import speaker_name
from jasper.identity.reader import read_identity
from jasper.net.avahi_service import RenderResult
from jasper.platform.log_event import log_event

logger = logging.getLogger(__name__)


# Outside /etc/avahi/services, so Avahi doesn't try to parse the template.
CONTROL_AVAHI_TEMPLATE = "/etc/jasper/avahi-templates/jasper-control.service"

CONTROL_AVAHI_SERVICE = "/etc/avahi/services/jasper-control.service"


def render_control_advert(
    name: str | None = None,
    *,
    peer_id: str | None = None,
    template: str = CONTROL_AVAHI_TEMPLATE,
    out: str = CONTROL_AVAHI_SERVICE,
) -> bool:
    """Render the always-on `_jasper-control._tcp` advert and atomic-write it into
    /etc/avahi/services/.

    A blank ``name`` falls back to the hostname, so the advert is never name-less. The room
    is the one that the user typed, read from its file, and "" when there is none.
    ``peer_id`` ("" when its file cannot be read) lets a consumer address one speaker across
    renames, IP churn and Avahi collision renames.

    True when the file was written or was already up to date, False on any handled failure.
    Never raises.
    """
    identity = read_identity()
    resolved = (identity.name if name is None else name).strip() or identity.hostname
    substitutions = {
        "__SPEAKER_NAME__": resolved,
        "__SPEAKER_ROOM__": speaker_name.read_state().room,
        "__PEER_ID__": identity.peer_id if peer_id is None else peer_id,
    }

    r = avahi_service.render_service(
        template,
        out,
        substitutions,
        escape=True,
    )
    if r is RenderResult.WROTE:
        log_event(
            logger,
            "control_advert.installed",
            path=out,
            name=repr(resolved),
        )
    return r is not RenderResult.FAILED
