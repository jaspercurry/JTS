# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Render and install the always-on Avahi advert for `_jasper-control._tcp`.

The advert has no uninstall: room management and LAN automation discover the
speaker through it, so the file must always exist. Its ``name=`` TXT record is
the user's free-form speaker name, which ``render_service`` XML-escapes.
Rendering never raises; a later /speaker apply or install render is the retry.
"""

from __future__ import annotations

import logging

from jasper.net import avahi_service
from jasper.identity.reader import resolve_hostname
from jasper.net.avahi_service import RenderResult
from jasper.platform.log_event import log_event

logger = logging.getLogger(__name__)


# Where install.sh drops the template. Lives outside /etc/avahi/services
# so Avahi doesn't try to parse it as-is (the placeholder isn't a valid
# XML value). Owned by root, mode 0644. Mirrors the peering template dir.
CONTROL_AVAHI_TEMPLATE = "/etc/jasper/avahi-templates/jasper-control.service"

# Where the rendered file goes for Avahi to pick up.
CONTROL_AVAHI_SERVICE = "/etc/avahi/services/jasper-control.service"


def _resolve_name(name: str | None) -> str:
    """Resolve the name to advertise, never raising.

    ``None`` reads the canonical speaker name (env-first, then
    /var/lib/jasper/speaker_name.env, then the built-in "JTS" default).
    An empty/blank value falls back to the hostname so the `name=` TXT
    record is never empty and the service always advertises something
    addressable.
    """
    resolved = name
    if resolved is None:
        try:
            # Route the name through the ONE identity reader so the advert
            # agrees with /rooms and the rest of the speaker on "who is
            # this speaker". identity.read_identity().name IS
            # speaker_name.runtime_name() today (with the same "JTS"
            # default), so this is identity-sourced without changing the
            # happy-path value. read_identity() is itself TOTAL; the
            # except stays as defense-in-depth so a read can never break
            # advertising.
            from jasper.identity.reader import read_identity

            resolved = read_identity().name
        except Exception as e:  # noqa: BLE001 — never let a read break advertising
            log_event(
                logger,
                "control_advert.name_read",
                result="failed",
                error=e,
                level=logging.WARNING,
            )
            resolved = ""
    resolved = (resolved or "").strip()
    if not resolved:
        resolved = resolve_hostname()
    return resolved


def _resolve_peer_id() -> str:
    """The stable peer identity for the `peer_id=` TXT record.

    Sourced from the ONE identity reader (``read_identity().peer_id`` —
    /var/lib/jasper/peer_id, UUID, survives renames/IP churn/Avahi
    collision renames) so consumers can address a *specific* speaker
    and treat the advertised hostname as transport, never identity.
    ``read_identity`` is TOTAL (falls back to an ephemeral UUID when
    the file is unwritable); the except is defense-in-depth so a read
    can never break advertising — same posture as ``_resolve_name``.
    """
    try:
        from jasper.identity.reader import read_identity

        return (read_identity().peer_id or "").strip()
    except Exception as e:  # noqa: BLE001 — never let a read break advertising
        log_event(
            logger,
            "control_advert.peer_id_read",
            result="failed",
            error=e,
            level=logging.WARNING,
        )
        return ""


def render_control_advert(
    name: str | None = None,
    *,
    peer_id: str | None = None,
    template: str = CONTROL_AVAHI_TEMPLATE,
    out: str = CONTROL_AVAHI_SERVICE,
) -> bool:
    """Render the always-on `_jasper-control._tcp` advert with the
    speaker's friendly name + stable peer identity and atomic-write it
    into /etc/avahi/services/.

    ``name`` defaults to the canonical speaker name; an empty/unset name
    falls back to the hostname so the advert is never name-less. The name
    is XML-escaped before substitution. ``peer_id`` defaults to the
    stable identity from ``jasper.identity`` (``/var/lib/jasper/peer_id``)
    and rides a second TXT record so consumers can address a *specific*
    speaker across renames / IP churn / Avahi collision renames.

    Returns True if the file was written (or was already up-to-date),
    False on any handled failure (missing/unreadable template, stray
    placeholder, write failure). NEVER raises — the caller (/speaker save,
    deploy/install.sh) degrades gracefully; a later /speaker apply or deploy
    retries the render.

    The render/guard/atomic-write body is delegated to the shared
    ``jasper.net.avahi_service.render_service``. The name is a free-form
    user value, so we substitute with ``escape=True`` (load-bearing: an
    unescaped `&`/`<`/`>` would make Avahi drop the whole service-group and
    break discovery). A byte-stable re-render returns
    ``RenderResult.UNCHANGED`` and skips the write (a needless rewrite tears
    down and re-adds the service-group, opening a discovery gap) — but
    because ``render_service`` reports WROTE-vs-UNCHANGED-vs-FAILED
    directly, this no longer reads the rendered file before/after to detect
    whether a write happened.
    """
    resolved = _resolve_name(name)
    substitutions = {
        "__SPEAKER_NAME__": resolved,
        "__PEER_ID__": peer_id if peer_id is not None else _resolve_peer_id(),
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
