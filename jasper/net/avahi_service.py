# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""The one Avahi ``*.service`` renderer for JTS.

Templates live outside ``/etc/avahi/services`` because Avahi would parse their
``__FOO__`` placeholders as XML. Rendering never raises: callers sit on save
and install paths. An unchanged render skips the write so Avahi does not
re-add the service group. Values are XML-escaped because one ``&``, ``<`` or
``>`` makes Avahi drop the whole service.
"""

from __future__ import annotations

import enum
import logging
import re
from pathlib import Path
from xml.sax.saxutils import escape as xml_escape

from jasper.platform.atomic_io import atomic_write_text
from jasper.platform.install_remedy import REDEPLOY
from jasper.platform.log_event import log_event

# Any unresolved __FOO__ placeholder.
_PLACEHOLDER_RE = re.compile(r"__[A-Z][A-Z0-9_]*__")

logger = logging.getLogger(__name__)


class RenderResult(enum.Enum):
    """Outcome of ``render_service``."""

    WROTE = "wrote"
    UNCHANGED = "unchanged"
    FAILED = "failed"


def render_service(
    template_path: str,
    out_path: str,
    substitutions: dict[str, str],
    *,
    escape: bool = True,
) -> RenderResult:
    """Render an Avahi ``*.service`` template and atomic-write it (mode 0644).

    ``substitutions`` keys are the FULL placeholder tokens including the ``__..__``
    markers, e.g. ``{"__SPEAKER_NAME__": "Kitchen"}``. Avahi picks up the change on its
    own via inotify.

    ``FAILED`` covers a missing/unreadable template, a leftover placeholder and a write
    failure; nothing is written. NEVER raises.
    """
    try:
        text = Path(template_path).read_text()
    except FileNotFoundError:
        log_event(
            logger,
            "avahi_service.template_missing",
            path=template_path,
            note=f"advert disabled; {REDEPLOY}",
            level=logging.WARNING,
        )
        return RenderResult.FAILED
    except OSError as e:
        log_event(
            logger,
            "avahi_service.template_unreadable",
            path=template_path,
            error=e,
            level=logging.WARNING,
        )
        return RenderResult.FAILED

    rendered = text
    for token, value in substitutions.items():
        rendered = rendered.replace(token, xml_escape(value) if escape else value)

    stray = _PLACEHOLDER_RE.search(rendered)
    if stray:
        log_event(
            logger,
            "avahi_service.stray_placeholder",
            path=out_path,
            placeholder=repr(stray.group(0)),
            note="refusing to install. Add the substitution in the caller.",
            level=logging.ERROR,
        )
        return RenderResult.FAILED

    try:
        if Path(out_path).read_text() == rendered:
            return RenderResult.UNCHANGED
    except FileNotFoundError:
        pass
    except OSError:
        pass

    try:
        atomic_write_text(out_path, rendered, mode=0o644)
    except OSError as e:
        log_event(
            logger,
            "avahi_service.write_failed",
            path=out_path,
            error=e,
            level=logging.ERROR,
        )
        return RenderResult.FAILED

    log_event(logger, "avahi_service.installed", path=out_path)
    return RenderResult.WROTE
