# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Shared backend for three Sound pages: /sound/eq/, /sound/speaker/, /sound/output/.

nginx names the page in ``X-JTS-Sound-Page`` and strips the public prefix, so
the routes this server answers are the bare paths of the tables below. EQ owns
preference profiles, Speaker setup owns the driver/layout domain, Output owns
the I2S HAT and volume shaping.

The page is built on the canonical design system (jasper.web.chrome.
canonical_page + /assets/app.css). The view's Off / Saved / Draft tabs
ARE the live source: Off auditions bypass, Saved applies a chosen
profile, Draft hot-loads the working bands via /live-draft while editing
and commits via the Save footer. All durable writes go through /apply;
the safety floor (volume_limit, headroom preamp, room-PEQ preservation)
lives in the backend and is untouched here.
"""

from __future__ import annotations

import asyncio
import logging
import os
import time
import urllib.parse
from collections.abc import Coroutine
from contextlib import AbstractContextManager
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable

from jasper.active_speaker.audition import (
    AuditionRefused, REFUSE_LOAD, REFUSE_RESTORE,
    set_compare_state, start_web_audition_holder,
)
from jasper.platform.systemd import no_hold
from jasper.platform.log_event import log_event
from jasper.platform.paths import CANONICAL_CAMILLA_CONFIG_DIR
from jasper.sound.profile import (
    PROFILE_LIBRARY_PATH,
    PROFILE_PATH,
    SoundProfile,
    delete_named_profile,
    load_profile,
    rename_named_profile,
    save_named_profile,
)
from jasper.sound.settings import load_sound_settings

from ..control.service_restart import bonded_follower_active
from ._common import (
    JsonAnswer,
    Refused,
    RouteFn,
    WizardHandler,
    begin_request,
    bonded_follower_leader_web_url,
    json_body,
    read_json_object,
    route_path,
    send_html_response,
)
from .chrome import (
    canonical_page,
    follower_delegation_page,
)
from .volume_floor_tone import VOLUME_FLOOR_TONE_SESSION
from . import sound_speaker_setup
from .sound_active_speaker import (
    _active_speaker_baseline_profile_payload,
    _active_speaker_tuning_handoff_payload,
    _cardioid_compare_payload,
    _output_topology_payload,
    _save_i2s_hat_payload,
)
from .sound_profile_apply import (
    _EQ_CARRIER_NOT_PROBED,
    _apply_profile,
    _apply_settings,
    _camilla,
    _carrier_refusal,
    _live_draft_profile,
    _state_payload,
)

logger = logging.getLogger(__name__)

_FOLLOWER_BLOCKED_CONTENT_DSP_POSTS = frozenset({
        "/apply",
        "/live-draft",
        "/cardioid-compare",
        "/settings",
        "/volume-floor/audition",
        "/volume-floor/stop",
        "/profiles/save",
        "/profiles/rename",
        "/profiles/delete",
})
DEFAULT_CONFIG_DIR = str(CANONICAL_CAMILLA_CONFIG_DIR)
MAX_JSON_BYTES = 64 * 1024

#: The public path of each ``X-JTS-Sound-Page`` mode nginx may set. Any other
#: header value renders EQ, the one page every profile serves.
_PAGE_PATHS = {
    "eq": "/sound/eq/",
    "speaker": "/sound/speaker/",
    "output": "/sound/output/",
}


def _coerce_page_mode(page_mode: str) -> str:
    return page_mode if page_mode in _PAGE_PATHS else "eq"


PAGE_CSS_HREF = "/assets/sound-profile/sound.css"
_VIEW_BODY = """
  <div id="view-body"></div>
  <div class="status-line" id="status" role="status" aria-live="polite"></div>
"""
_EQ_TABS = (
    '<div><div class="segmented" role="tablist" aria-label="Sound source">'
    '<button class="segmented__btn" id="tab-off" data-view="off" aria-pressed="true">Off</button>'
    '<button class="segmented__btn" id="tab-saved" data-view="saved" aria-pressed="false">Saved</button>'
    '<button class="segmented__btn" id="tab-draft" data-view="draft" aria-pressed="false">Draft</button>'
    '</div></div>'
)
_NOW_PLAYING = """  <section class="now-playing" id="now-playing">
    <div class="row-between">
      <h2 class="eyebrow">Now playing</h2>
      <span class="now-playing__label" id="live-label">Bypass</span>
    </div>
    <div class="graph-card">
      <svg class="eq-graph" id="plot" viewBox="0 0 620 200" preserveAspectRatio="none"
           role="img" aria-label="EQ response preview"></svg>
    </div>
    <div class="sr-only" id="plot-summary" aria-live="polite"></div>
  </section>"""


def _follower_sound_html(
    csrf_token: str = "", *, page_mode: str, title: str
) -> bytes:
    """Content controls belong to the leader; local driver setup stays usable."""
    page_mode = _coerce_page_mode(page_mode)
    local = page_mode == "speaker"
    return follower_delegation_page(
        title,
        "Sound is controlled by the pair leader",
        """This speaker is an active follower, so content EQ,
    room correction, and volume shaping are rendered by the leader while the
    pair is active. Local crossover and driver-protection work stays with the
    speaker that owns the DAC path.""",
        leader_url=bonded_follower_leader_web_url(_PAGE_PATHS[page_mode]),
        leader_label="Open leader sound",
        extra_actions=[] if local else [
            '<a class="btn" href="/sound/speaker/">Open local speaker setup</a>',
        ],
        main_extra=_VIEW_BODY if local else "",
        csrf_token=csrf_token,
        page_css_href=PAGE_CSS_HREF,
        back_href="/sound/", back_label="Sound", back_id="back",
        module="/assets/sound-profile/js/speaker.js" if local else "",
    )


def _index_html(csrf_token: str = "", *, page_mode: str = "eq") -> bytes:
    page_mode = _coerce_page_mode(page_mode)
    # One title chain for both renderers: the §5.1 conventions guard reads
    # these literals out of the scope that calls the page shell.
    title = (
        "EQ" if page_mode == "eq"
        else "Speaker setup" if page_mode == "speaker"
        else "Output"
    )
    if bonded_follower_active():
        return _follower_sound_html(csrf_token, page_mode=page_mode, title=title)
    is_eq = page_mode == "eq"
    return canonical_page(
        title,
        _NOW_PLAYING + _VIEW_BODY if is_eq else _VIEW_BODY,
        csrf_token=csrf_token,
        page_css_href=PAGE_CSS_HREF,
        back_href="/sound/", back_label="Sound", back_id="back",
        tabs_html=_EQ_TABS if is_eq else "", tabs_id="eq-tabs",
        module=f"/assets/sound-profile/js/{'main' if is_eq else page_mode}.js",
    )


def _requested_page_mode(headers: Any) -> str:
    """Which split page a request is for: nginx sets the header per location."""
    return _coerce_page_mode(headers.get("X-JTS-Sound-Page", "eq"))


def _error_body(exc: BaseException) -> dict[str, Any]:
    """One refusal body: the prose, plus the raise site's code when it named one."""
    body: dict[str, Any] = {"error": str(exc)}
    if (code := getattr(exc, "code", None)) is not None:
        body["code"] = code
    return body


def _eq_carrier_block(*, config_dir: str | Path, camilla_factory: Callable[[], Any]) -> Any:
    """An unavailable controller leaves the editor open; writes still validate."""
    from jasper.sound.graph_carrier import eq_block_for_loaded_config

    try:
        current_path = asyncio.run(
            camilla_factory().get_config_file_path(best_effort=True)
        )
        if not current_path:
            return _EQ_CARRIER_NOT_PROBED
        return eq_block_for_loaded_config(current_path=current_path, config_dir=config_dir)
    except (AttributeError, OSError, RuntimeError, TypeError, ValueError):
        logger.warning("sound: eq-carrier probe unavailable", exc_info=True)
        return _EQ_CARRIER_NOT_PROBED


def _logged_view(event: str, view: Callable[[Any], JsonAnswer]) -> RouteFn:
    """A read-only JSON route whose failure is one `event` record and a 502."""
    def route(handler: Any) -> JsonAnswer:
        try:
            return view(handler)
        except Exception as e:  # noqa: BLE001
            log_event(logger, event, level=logging.ERROR, exc_info=True, result="error")
            return {"error": str(e)}, 502
    return route


def _tuning_handoff(handler: BaseHTTPRequestHandler) -> JsonAnswer:
    query = urllib.parse.parse_qs(urllib.parse.urlparse(handler.path).query)
    try:
        return _active_speaker_tuning_handoff_payload(query.get("program", ["speaker"])[0])
    except ValueError as e:
        return _error_body(e), HTTPStatus.BAD_REQUEST


def _run_post_route(handler: Any, route: RouteFn, path: str) -> JsonAnswer:
    """The seam's guarded-call hook (`post_run`). Content-DSP POSTs are the
    pair leader's while this speaker is a bonded follower."""
    if path in _FOLLOWER_BLOCKED_CONTENT_DSP_POSTS and bonded_follower_active():
        log_event(
            logger,
            "sound.follower_content_dsp_blocked",
            path=path,
        )
        raise Refused(
            "sound profile is controlled on the pair leader "
            "while this speaker is a follower",
            HTTPStatus.CONFLICT,
        )
    try:
        return route(handler)
    except ValueError as e:
        return _error_body(e), 400
    except (OSError, RuntimeError) as e:
        log_event(
            logger,
            "sound.post_dispatch_failed",
            path=path,
            error_type=type(e).__name__,
            level=logging.ERROR,
            exc_info=True,
        )
        return _error_body(e), 502


def _write_profile(path: str, write: Coroutine[Any, Any, dict[str, Any]]) -> JsonAnswer:
    try:
        return asyncio.run(write)
    except Exception as e:  # noqa: BLE001
        refusal = _carrier_refusal(e)
        if refusal is None:
            logger.exception("sound profile apply failed")
            return _error_body(e), 502
        # The loaded graph cannot host EQ: a known, handled state, not a
        # server error. 200 with a typed body, NOT the 409 used for the
        # follower-block — the page reads reason_code/message from the body,
        # and a 4xx would be swallowed by its `if (!resp.ok) throw` into a
        # generic error, losing the honest reason.
        log_event(logger, "sound.eq_blocked", path=path, reason=refusal.reason_code)
        return refusal.to_payload()


def _play_volume_floor(tone: Coroutine[Any, Any, dict[str, Any]]) -> JsonAnswer:
    try:
        return asyncio.run(tone)
    except (OSError, RuntimeError, ValueError, TypeError) as e:
        logger.exception("volume floor tone failed")
        return _error_body(e), 502


@json_body
def _post_i2s_hat(_handler: Any, body: dict[str, Any]) -> JsonAnswer:
    profile_id = body.get("profile_id")
    if profile_id is not None and not isinstance(profile_id, str):
        raise Refused("profile_id must be a string or null")
    payload, result = _save_i2s_hat_payload(profile_id)
    if result.get("ok"):
        return payload
    error = result.get("error") or result.get("stderr")
    payload["error"] = str(error or "hardware apply failed")
    return payload, 502


def _make_handler(
    *,
    profile_path: str | Path,
    library_path: str | Path,
    config_dir: str | Path,
    camilla_factory: Callable[[], Any] = _camilla,
    idle_hold: Callable[[str], AbstractContextManager[Any]] = no_hold,
) -> type[BaseHTTPRequestHandler]:
    # The routes live in this closure so the bodies can read the paths.
    def _state(**fields: Any) -> dict[str, Any]:
        return _state_payload(
            load_profile(profile_path),
            library_path=library_path,
            include_library=True,
            **fields,
        )

    def _get_index(handler: BaseHTTPRequestHandler) -> None:
        ctx = begin_request(handler)
        send_html_response(handler, _index_html(
            ctx["csrf_token"], page_mode=_requested_page_mode(handler.headers),
        ))

    def _get_state(handler: BaseHTTPRequestHandler) -> dict[str, Any]:
        eq_block: Any = _EQ_CARRIER_NOT_PROBED
        if _requested_page_mode(handler.headers) == "eq":
            eq_block = _eq_carrier_block(
                config_dir=config_dir, camilla_factory=camilla_factory,
            )
        return _state(settings_snapshot=load_sound_settings(), eq_block=eq_block)

    def _get_setup(_handler: BaseHTTPRequestHandler) -> dict[str, Any]:
        return dict(sound_speaker_setup.load_setup_view())

    @json_body
    def _post_setup(handler: BaseHTTPRequestHandler, body: dict[str, Any]) -> dict[str, Any]:
        return sound_speaker_setup.update_setup(
            route_path(handler.path), body, camilla_factory=camilla_factory,
        )

    @json_body
    def _post_cardioid_compare(_handler: Any, body: dict[str, Any]) -> JsonAnswer:
        try:
            requested = str(body.get("state", ""))
            compare = _cardioid_compare_payload(cached_only=True)
            if requested != "normal" and not compare["available"]:
                raise AuditionRefused("cardioid_compare_unavailable", "This tune cannot compare the rear output.")
            level = compare.get("level_match", {})
            trim = level.get("trim_db") if requested == level.get("louder") else 0.0
            state = asyncio.run(set_compare_state(requested, cam=camilla_factory(), trim_db=trim or 0.0))
            if state["status"] == "auditioning":
                start_web_audition_holder(state, camilla_factory,
                                         lambda: idle_hold("speaker audition"))
        except AuditionRefused as e:
            return ({"error": e.reason, "message": e.detail},
                    502 if e.reason in {REFUSE_LOAD, REFUSE_RESTORE} else 409)
        except Exception as e:  # noqa: BLE001 - holder failures must answer after restore (ADR-0329)
            log_event(logger, "sound.cardioid_compare", result="error",
                      level=logging.ERROR, exc_info=True, error=type(e).__name__)
            return {"error": REFUSE_LOAD, "message": str(e)}, 400 if isinstance(e, ValueError) else 502
        active = state["status"] == "auditioning"
        return {**compare, "state": requested if active else "normal",
                "expires_in_s": max(0, int(state["deadline_at"] - time.time())) if active else None}

    @json_body
    def _post_apply(_handler: Any, body: dict[str, Any]) -> JsonAnswer:
        return _write_profile("/apply", _apply_profile(
            SoundProfile.from_mapping(body),
            profile_path=profile_path,
            library_path=library_path,
            config_dir=config_dir,
            camilla_factory=camilla_factory,
        ))

    @json_body
    def _post_live_draft(_handler: Any, body: dict[str, Any]) -> JsonAnswer:
        profile = SoundProfile.from_mapping(body.get("profile", body))
        expected_epoch = body.get("dsp_write_epoch")
        if not isinstance(expected_epoch, str) or not expected_epoch:
            raise Refused("missing dsp_write_epoch")
        return _write_profile("/live-draft", _live_draft_profile(
            profile,
            expected_dsp_write_epoch=expected_epoch,
            config_dir=config_dir,
            profile_path=profile_path,
            camilla_factory=camilla_factory,
        ))

    @json_body
    def _post_settings(_handler: Any, body: dict[str, Any]) -> dict[str, Any]:
        return asyncio.run(_apply_settings(
            body,
            profile_path=profile_path,
            library_path=library_path,
            config_dir=config_dir,
            camilla_factory=camilla_factory,
        ))

    @json_body
    def _post_volume_floor_audition(_handler: Any, body: dict[str, Any]) -> JsonAnswer:
        return _play_volume_floor(VOLUME_FLOOR_TONE_SESSION.start_or_update(
            body, camilla_factory=camilla_factory,
        ))

    @json_body
    def _post_volume_floor_stop(_handler: Any, body: dict[str, Any]) -> JsonAnswer:
        return _play_volume_floor(VOLUME_FLOOR_TONE_SESSION.stop(
            camilla_factory=camilla_factory, reason=str(body.get("reason") or "stop"),
        ))

    def _entry_saved(entry: Any, action: str) -> dict[str, Any]:
        log_event(
            logger,
            "sound.profile_library",
            action=action,
            profile_id=entry.id,
            curve=entry.profile.curve_id,
            bands=len(entry.profile.parametric_bands),
        )
        return {**_state(), "profile_entry": entry.to_payload()}

    @json_body
    def _post_profile_save(_handler: Any, body: dict[str, Any]) -> dict[str, Any]:
        requested_id = str(body.get("id") or "")
        entry = save_named_profile(
            SoundProfile.from_mapping(body.get("profile")),
            name=body.get("name"),
            path=library_path,
            profile_id=requested_id,
        )
        return _entry_saved(entry, "update" if requested_id == entry.id else "create")

    @json_body
    def _post_profile_rename(_handler: Any, body: dict[str, Any]) -> dict[str, Any]:
        entry = rename_named_profile(
            str(body.get("id") or ""), name=str(body.get("name") or ""), path=library_path,
        )
        return _entry_saved(entry, "rename")

    @json_body
    def _post_profile_delete(_handler: Any, body: dict[str, Any]) -> dict[str, Any]:
        deleted_id = str(body.get("id") or "")
        delete_named_profile(deleted_id, path=library_path)
        log_event(logger, "sound.profile_library", action="delete", profile_id=deleted_id)
        return {**_state(), "deleted_profile_id": deleted_id}

    _GET_ROUTES = {
        "/": _get_index,
        "/setup": _get_setup,
        "/state": _get_state,
        "/output-topology": _logged_view(
            "sound.output_topology", lambda _: _output_topology_payload(),
        ),
        "/cardioid-compare": _logged_view(
            "sound.cardioid_compare", lambda _: _cardioid_compare_payload(),
        ),
        "/active-speaker/baseline-profile": _logged_view(
            "sound.active_speaker_baseline_profile",
            lambda _: _active_speaker_baseline_profile_payload(),
        ),
        "/active-speaker/tuning-handoff": _logged_view(
            "sound.active_speaker_tuning_handoff", _tuning_handoff,
        ),
    }
    _POST_ROUTES = {
        "/setup/layout": _post_setup,
        "/setup/save-layout": _post_setup,
        "/setup/details": _post_setup,
        "/setup/research": _post_setup,
        "/setup/geometry": _post_setup,
        "/setup/apply": _post_setup,
        "/setup/reset": _post_setup,
        "/cardioid-compare": _post_cardioid_compare,
        "/apply": _post_apply,
        "/live-draft": _post_live_draft,
        "/settings": _post_settings,
        "/volume-floor/audition": _post_volume_floor_audition,
        "/volume-floor/stop": _post_volume_floor_stop,
        "/profiles/save": _post_profile_save,
        "/profiles/rename": _post_profile_rename,
        "/profiles/delete": _post_profile_delete,
        "/i2s-hat": _post_i2s_hat,
    }

    class Handler(WizardHandler):
        get_routes = _GET_ROUTES
        post_routes = _POST_ROUTES
        post_run = _run_post_route

        def _read_json(self) -> dict[str, Any]:
            return read_json_object(self, max_bytes=MAX_JSON_BYTES)

    return Handler


def make_server(
    target,
    *,
    profile_path: str | Path | None = None,
    library_path: str | Path | None = None,
    config_dir: str | Path | None = None,
    idle_hold: Callable[[str], AbstractContextManager[Any]] = no_hold,
) -> ThreadingHTTPServer:
    from ..platform import systemd

    return systemd.make_http_server(
        target,
        _make_handler(
            profile_path=profile_path
            or os.environ.get(
                "JASPER_SOUND_PROFILE_PATH",
                PROFILE_PATH,
            ),
            library_path=library_path or PROFILE_LIBRARY_PATH,
            config_dir=config_dir or DEFAULT_CONFIG_DIR,
            idle_hold=idle_hold,
        ),
    )
