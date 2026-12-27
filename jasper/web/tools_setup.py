# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Tool catalog wizard at /assistant/tools/.

This page READS the catalog jasper-voice wrote at /run/jasper/tools.json and
writes tool_state.env and tool_prompt_overrides.json under /var/lib/jasper. The
light jasper.tools.tool_catalog_view reader keeps the tool factories out of this
socket-activated wizard.

Toggle stages, Apply commits, two-step on purpose: a restart drops any
in-progress conversation and makes the speaker briefly deaf, and an unthrottled
per-toggle restart can spend jasper-voice's restart burst. The page reads each
tool's on/off back through the overlay (catalog_view), so it converges without
waiting on a restart.
"""
from __future__ import annotations
from jasper.control.service_restart import restart_voice_daemon, voice_restart_skip_reason

import functools
import logging
import math
import os
import threading
import time
import urllib.parse
from collections.abc import Callable, Mapping
from dataclasses import replace
from http.server import BaseHTTPRequestHandler
from typing import Any

from jasper.platform import atomic_io
from jasper.platform.env_load import TOOL_STATE_ENV_PATH
from jasper.platform.log_event import log_event
from ..tools.tool_prompt_overrides import DEFAULT_PATH as PROMPT_OVERRIDES_FILE
from ..tools.tool_prompt_overrides import read_prompt_overrides, write_prompt_overrides
from ..tools.tool_catalog_view import DEFAULT_CATALOG_PATH, catalog_view
from ..tools.tool_state import read_tool_state, write_tool_state
from ..control.service_restart import RestartOutcome
from ._common import (
    Refused,
    RouteTable,
    WizardHandler,
    begin_request,
    json_body,
    resolve_samples,
    saving,
    send_html_response,
)
from .chrome import canonical_page, json_island

logger = logging.getLogger(__name__)

TOOLS_PAGE_CSS_HREF = "/assets/tools/tools.css"
_JSON_BODY_LIMIT = 65536

# Seconds between voice restarts from this page: one start limit window holds fewer
# Apply-driven restarts than jasper-voice's burst, so nobody can park the assistant
# `failed` by spamming Apply. The staged change is already persisted, so a
# throttled Apply loses nothing.
_APPLY_MIN_INTERVAL_SEC = 40.0

# The override ships verbatim to the realtime model, which has a hard
# instructions+tools token ceiling (~16k on OpenAI Realtime) that tool descriptions
# already press against. 8000 chars (~2k tokens) sits well above the longest
# shipped description (~3.8k chars).
MAX_PROMPT_OVERRIDE_CHARS = 8000

# Serializes the read-modify-write of tool_state.env and the apply timestamp across
# the server's request threads.
_STATE_LOCK = threading.Lock()

# In-memory floor for the Apply rate limit. The persisted timestamp covers a
# process exit, but when it can't be written (read-only rootfs after an unclean
# shutdown, disk full) the file reads as 0.0 and the throttle would collapse.
_LAST_APPLY = [0.0]


def _toggle_index(catalog_path: str, state_path: str) -> dict[str, dict[str, Any]]:
    """name -> overlaid catalog entry, so 'is this toggleable?' matches the page."""
    view = catalog_view(catalog_path, state_path)
    return {
        t["name"]: t
        for t in view.get("tools", [])
        if isinstance(t.get("name"), str)
    }


def _pack_index(catalog_path: str, state_path: str) -> dict[str, dict[str, Any]]:
    view = catalog_view(catalog_path, state_path)
    return {
        p["id"]: p
        for p in view.get("packs", [])
        if isinstance(p, dict) and isinstance(p.get("id"), str)
    }


def _read_apply_ts(path: str) -> float:
    """Last /apply restart time (epoch seconds), 0.0 when unreadable. nan/inf are
    rejected: both parse as floats but break the `remaining > 0` comparison."""
    try:
        with open(path, encoding="utf-8") as fh:
            v = float(fh.read().strip() or "0")
    except (OSError, ValueError):
        return 0.0
    return v if math.isfinite(v) else 0.0


def _write_apply_ts(path: str, ts: float) -> None:
    try:
        atomic_io.atomic_write_text(path, f"{ts:.3f}\n", mode=0o644)
    except OSError as e:
        logger.warning("could not write apply timestamp %s: %s", path, e)


def _index_html(csrf_token: str = "") -> bytes:
    guide_link = (
        '<a class="btn btn--ghost tools-guide-link" href="/assistant/tools/guide/" '
        'target="_blank" rel="noopener">Guide</a>'
    )
    body = """  <div class="tools-search">
    <input type="search" id="tools-search" placeholder="Search tools&hellip;"
           autocomplete="off" aria-label="Search tools">
  </div>
  <div id="tools-list" aria-busy="true">
    <div class="info-card tool-empty"><p>Loading the tool catalog&hellip;</p></div>
  </div>
  <div class="tools-apply" id="tools-apply" hidden>
    <span class="tools-apply__note">Staged changes restart the assistant once.</span>
    <button type="button" class="btn" id="tools-apply-btn">Apply changes</button>
  </div>
  <div class="status-line" id="status" role="status" aria-live="polite"></div>"""
    return canonical_page(
        "Tools", body, csrf_token=csrf_token, page_css_href=TOOLS_PAGE_CSS_HREF,
        back_href="/assistant/", back_label="Assistant", right_html=guide_link,
        module="/assets/tools/js/main.js",
    )


def _pack_id_from_path(path: str) -> str | None:
    prefix = "/pack/"
    if not path.startswith(prefix):
        return None
    raw = path[len(prefix):].strip("/")
    if not raw or "/" in raw:
        return None
    return urllib.parse.unquote(raw)


def _detail_html(pack_id: str, csrf_token: str = "") -> bytes:
    body = f"""  <div id="tool-detail" aria-busy="true">
    <div class="info-card tool-empty"><p>Loading the tool pack&hellip;</p></div>
  </div>
  <div class="tools-apply" id="tools-apply" hidden>
    <span class="tools-apply__note">Staged changes restart the assistant once.</span>
    <button type="button" class="btn" id="tools-apply-btn">Apply changes</button>
  </div>
  <div class="status-line" id="status" role="status" aria-live="polite"></div>
  {json_island("tool-detail-data", {"pack_id": pack_id})}"""
    return canonical_page(
        "Tool pack", body, csrf_token=csrf_token, page_css_href=TOOLS_PAGE_CSS_HREF,
        back_href="/assistant/tools/", back_label="Tools",
        module="/assets/tools/js/detail.js",
    )


def _get_detail(handler: BaseHTTPRequestHandler, pack_id: str) -> None:
    ctx = begin_request(handler)
    send_html_response(handler, _detail_html(pack_id, ctx["csrf_token"]))


@resolve_samples({
    "/pack/sample": functools.partial(_get_detail, pack_id="sample"),
})
def _detail_route(path: str) -> Callable[[BaseHTTPRequestHandler], None] | None:
    """Bind /pack/<id> to a route callable; None when `path` is not one. Not
    `prefix_route`: a nested `/pack/a/b` is not this family."""
    pack_id = _pack_id_from_path(path)
    if pack_id is None:
        return None
    return functools.partial(_get_detail, pack_id=pack_id)


def _guide_html(csrf_token: str = "") -> bytes:
    body = """  <article class="info-card tool-guide">
    <p class="tool-guide__lede">This is the house style for first-party and
      trusted-PR capability packs. It is documentation and UI guidance only:
      no marketplace, install flow, sandbox, secret broker, or untrusted-code
      runtime lives here.</p>

    <section class="tool-guide__section">
      <h2>Tool or Pack</h2>
      <p>A tool is one callable leaf the model can invoke. A capability pack
        is the copyable user-facing unit that owns metadata, setup, runtime
        clients, tools, and tests.</p>
      <ul>
        <li>Create a new pack when the capability has its own user-facing
          identity, setup state, account, backend, or runtime client graph.</li>
        <li>Extend an existing pack when the new callable shares that identity
          and setup contract, such as another Spotify or transit action.</li>
        <li>Add a label when the distinction is taxonomy only, such as a city,
          mode, topic, or search facet that does not own behavior.</li>
      </ul>
    </section>

    <section class="tool-guide__section">
      <h2>Runtime Boundary</h2>
      <p>The runtime path is source-neutral:
        <code>CapabilityPack</code> -&gt; <code>ToolDefinition</code> +
        <code>ToolExecutor</code> -&gt; registry -&gt; serializers, catalog,
        and <code>dispatch_tool()</code>. First-party code and trusted PRs use
        the same boundary.</p>
      <ul>
        <li><code>ToolDefinition</code> owns the provider-neutral schema,
          model-facing prompt, labels, timeout, and risk metadata.</li>
        <li><code>ToolExecutor</code> only runs the backing implementation.
          Dispatch owns timeout, logging, scalar wrapping, and error shaping.</li>
        <li>The tools wizard reads catalog JSON and wizard-owned state. It must
          not import tool modules or build the registry.</li>
      </ul>
    </section>

    <section class="tool-guide__section">
      <h2>Reference Shapes</h2>
      <ul>
        <li><code>time</code>: simple explicit definition and Python executor,
          no setup.</li>
        <li><code>weather</code>: API-backed tool with local setup state and a
          clear upstream-failure answer.</li>
        <li><code>spotify</code> and <code>playback</code>: source-backed music
          actions that share existing renderer/router services.</li>
        <li><code>transit</code>: deep pack with wizard-owned configuration,
          provider registries, and several related tools.</li>
        <li><code>home_assistant</code>: high-risk action pack with longer
          timeout and consequential-action confirmation.</li>
      </ul>
    </section>

    <section class="tool-guide__section">
      <h2>Prompt Writing</h2>
      <ul>
        <li>Start with a short purpose sentence.</li>
        <li>Use positive call conditions: "Call this when..." with concrete
          user utterances and parameter rules.</li>
        <li>Use "Do not call when..." only for load-bearing false positives,
          routing boundaries, or safety constraints.</li>
        <li>State the response shape and voice-answer style the model should
          speak from.</li>
        <li>Include the failure contract. On hard failure, return
          <code>{"error": "short speakable sentence"}</code>, not an empty
          success payload.</li>
      </ul>
    </section>

    <section class="tool-guide__section">
      <h2>Docstrings and Descriptions</h2>
      <p>Keep rich docstrings for humans. Use
        <code>llm_description</code> only when the model needs a shorter
        prompt than the engineer-facing docstring. The provider sees user
        override, then <code>llm_description</code>, then the default
        <code>ToolDefinition.description</code>.</p>
    </section>

    <section class="tool-guide__section">
      <h2>Metadata</h2>
      <ul>
        <li>Add useful <code>labels</code>; they are catalog facets, not model
          prompt text.</li>
        <li>Set <code>untrusted_output=True</code> for tools returning
          outsider-controlled text such as email, calendar, web, or chat
          content.</li>
        <li>Set <code>consequential=True</code> for real-world or irreversible
          actions.</li>
        <li>Raise <code>timeout</code> only when a backend is legitimately slow,
          and use <code>log_payload=False</code> or <code>log_args=False</code>
          when logs would otherwise contain household content or secrets.</li>
      </ul>
    </section>

    <section class="tool-guide__section">
      <h2>Setup Ownership</h2>
      <p>Per-pack setup belongs in the pack and its wizard-owned state under
        <code>/var/lib/jasper/</code>. Defaults should fail safe and loudly:
        missing setup means <code>needs_setup</code> or a speakable
        <code>error</code>, not a silent empty answer. Do not add central
        <code>Config</code> fields for per-pack configuration unless the value
        is truly cross-cutting.</p>
    </section>

    <section class="tool-guide__section">
      <h2>Tests</h2>
      <ul>
        <li>Cover pack registration, derived manifest/catalog output, and
          dispatch behavior.</li>
        <li>Pin setup gates, failure contracts, timeout/redaction choices, and
          risk metadata when they are load-bearing.</li>
        <li>Add or update a <code>tests/voice_eval/regression/</code> scenario
          when model-visible behavior changes.</li>
      </ul>
    </section>

    <section class="tool-guide__section">
      <h2>Non-goals</h2>
      <p>This phase does not add a sandbox, marketplace, install flow, secret
        broker, no-code executable builder, MCP bridge, or untrusted-code
        runtime. Those belong only after JTS runs code the maintainer has not
        personally vetted.</p>
    </section>
  </article>"""
    return canonical_page(
        "Tool authoring guide", body,
        csrf_token=csrf_token, page_css_href=TOOLS_PAGE_CSS_HREF,
        back_href="/assistant/tools/", back_label="Tools",
    )


def _pending(cfg: dict[str, Any]) -> bool:
    return bool(
        catalog_view(
            cfg["catalog_path"], cfg["state_path"], cfg["prompt_overrides_path"],
        ).get("pending")
    )


def _toggled(members: frozenset[str], key: str, member: bool) -> frozenset[str]:
    return members | {key} if member else members - {key}


def _get_index(handler: BaseHTTPRequestHandler) -> None:
    ctx = begin_request(handler)
    send_html_response(handler, _index_html(ctx["csrf_token"]))


def _get_catalog(cfg: dict[str, Any], _handler: BaseHTTPRequestHandler) -> dict[str, Any]:
    return catalog_view(
        cfg["catalog_path"], cfg["state_path"], cfg["prompt_overrides_path"],
    )


def _get_guide(handler: BaseHTTPRequestHandler) -> None:
    ctx = begin_request(handler)
    send_html_response(handler, _guide_html(ctx["csrf_token"]))


def _post_toggle(cfg: dict[str, Any], handler: Any, body: dict[str, Any]) -> dict[str, Any]:
    name = body.get("name")
    enabled = body.get("enabled")
    if not isinstance(name, str) or not isinstance(enabled, bool):
        raise Refused("name (str) and enabled (bool) required")
    # Only configured tools are toggleable: a crafted POST can't put garbage in the
    # disabled set, and an entry for an unconfigured tool means nothing.
    index = _toggle_index(cfg["catalog_path"], cfg["state_path"])
    entry = index.get(name)
    if entry is None:
        raise Refused("unknown tool")
    if entry.get("disabled_by_pack") is True:
        raise Refused("pack disabled")
    if entry.get("status") not in ("active", "off"):
        raise Refused("tool not configured")
    with _STATE_LOCK:
        state = read_tool_state(cfg["state_path"])
        disabled = _toggled(state.disabled_tools, name, not enabled)
        if disabled != state.disabled_tools:
            staged = replace(state, disabled_tools=disabled)
            with saving("save failed"):
                write_tool_state(cfg["state_path"], staged)
            log_event(
                logger, "tools.toggle",
                name=name, enabled=enabled,
                client=handler.address_string(),
            )
    return {"ok": True, "name": name, "enabled": enabled, "pending": _pending(cfg)}


def _post_toggle_pack(cfg: dict[str, Any], handler: Any, body: dict[str, Any]) -> dict[str, Any]:
    pack_id = body.get("id")
    enabled = body.get("enabled")
    if not isinstance(pack_id, str) or not isinstance(enabled, bool):
        raise Refused("id (str) and enabled (bool) required")
    index = _pack_index(cfg["catalog_path"], cfg["state_path"])
    entry = index.get(pack_id)
    if entry is None:
        raise Refused("unknown pack")
    singleton_tool = entry.get("singleton_tool_name")
    setup_only = (
        int(entry.get("setup_required_count") or 0)
        >= int(entry.get("tool_count") or 0)
        and int(entry.get("tool_count") or 0) > 0
    )
    with _STATE_LOCK:
        state = read_tool_state(cfg["state_path"])
        if setup_only:
            staged = replace(state, setup_enabled_packs=_toggled(
                state.setup_enabled_packs, pack_id, enabled,
            ))
        elif isinstance(singleton_tool, str):
            staged = replace(state, disabled_tools=_toggled(
                state.disabled_tools, singleton_tool, not enabled,
            ))
        else:
            staged = replace(state, disabled_packs=_toggled(
                state.disabled_packs, pack_id, not enabled,
            ))
        if staged != state:
            with saving("save failed"):
                write_tool_state(cfg["state_path"], staged)
            log_event(
                logger, "tools.toggle_pack",
                pack=pack_id, enabled=enabled,
                singleton_tool=(
                    singleton_tool
                    if isinstance(singleton_tool, str)
                    else None
                ),
                client=handler.address_string(),
            )
    return {
        "ok": True,
        "id": pack_id,
        "enabled": enabled,
        "pending": _pending(cfg),
        "setup_required": setup_only,
    }


def _post_prompt(cfg: dict[str, Any], handler: Any, body: dict[str, Any]) -> dict[str, Any]:
    name = body.get("name")
    prompt = body.get("prompt")
    if not isinstance(name, str) or not isinstance(prompt, str):
        raise Refused("name (str) and prompt (str) required")
    if not prompt.strip():
        raise Refused("prompt cannot be blank")
    if len(prompt) > MAX_PROMPT_OVERRIDE_CHARS:
        raise Refused(f"prompt too long (max {MAX_PROMPT_OVERRIDE_CHARS} characters)")
    index = _toggle_index(cfg["catalog_path"], cfg["state_path"])
    if name not in index:
        raise Refused("unknown tool")
    # Saving the exact code default is a reset: storing it would keep the
    # "customized" badge until an explicit Reset.
    default_text = (index[name].get("default_description") or "").strip()
    reset_to_default = prompt.strip() == default_text
    with _STATE_LOCK:
        overrides = read_prompt_overrides(cfg["prompt_overrides_path"])
        if reset_to_default:
            changed = overrides.pop(name, None) is not None
        else:
            changed = overrides.get(name) != prompt
            if changed:
                overrides[name] = prompt
        if changed:
            with saving("save failed"):
                write_prompt_overrides(cfg["prompt_overrides_path"], overrides)
            log_event(
                logger, "tools.prompt_override_saved",
                name=name, reset=reset_to_default,
                client=handler.address_string(),
            )
    return {"ok": True, "name": name, "pending": _pending(cfg)}


def _post_prompt_reset(cfg: dict[str, Any], handler: Any, body: dict[str, Any]) -> dict[str, Any]:
    name = body.get("name")
    if not isinstance(name, str):
        raise Refused("name (str) required")
    index = _toggle_index(cfg["catalog_path"], cfg["state_path"])
    if name not in index:
        raise Refused("unknown tool")
    with _STATE_LOCK:
        overrides = read_prompt_overrides(cfg["prompt_overrides_path"])
        if name in overrides:
            del overrides[name]
            with saving("save failed"):
                write_prompt_overrides(cfg["prompt_overrides_path"], overrides)
            log_event(
                logger, "tools.prompt_override_reset",
                name=name, client=handler.address_string(),
            )
    return {"ok": True, "name": name, "pending": _pending(cfg)}


def _post_apply(cfg: dict[str, Any], handler: Any) -> dict[str, Any]:
    if skip_reason := voice_restart_skip_reason():
        reason, message = {
            "provider_unset": ("no_provider", "Saved. Choose a voice provider at "
                               "/assistant/voice/ to start the assistant."),
            "bonded_follower": ("bonded", "Saved. Changes apply when this speaker "
                                "leaves the stereo pair."),
        }[skip_reason]
        return {"restarted": False, "reason": reason, "message": message}
    with _STATE_LOCK:
        now = time.time()
        last = max(_read_apply_ts(cfg["apply_ts_path"]), _LAST_APPLY[0])
        remaining = _APPLY_MIN_INTERVAL_SEC - (now - last)
        if remaining > 0:
            return {
                "restarted": False,
                "reason": "throttled",
                "retry_after": int(remaining) + 1,
                "message": "Your changes are saved. The assistant restarted a "
                f"moment ago; press Apply again in {int(remaining) + 1} seconds.",
            }
        log_event(logger, "tools.apply", client=handler.address_string())
        outcome = restart_voice_daemon().outcome
        if outcome is RestartOutcome.RAN:
            _LAST_APPLY[0] = now
            _write_apply_ts(cfg["apply_ts_path"], now)
            return {
                "restarted": True,
                "message": "Restarting the assistant to apply your changes…",
            }
    return {
        "restarted": False,
        "reason": outcome.name.lower(),
        "message": "Saved, but the assistant did not restart — "
        "press Apply again, or open the Status page and press Reboot speaker.",
    }


def _make_handler(overrides: Mapping[str, Any] | None = None) -> type[WizardHandler]:
    cfg = {
        "catalog_path": DEFAULT_CATALOG_PATH,
        "state_path": TOOL_STATE_ENV_PATH,
        "prompt_overrides_path": PROMPT_OVERRIDES_FILE,
        **(overrides or {}),
    }
    cfg.setdefault(
        "apply_ts_path",
        os.path.join(os.path.dirname(cfg["state_path"]), "tools_apply.ts"),
    )

    _GET_ROUTES: RouteTable = {
        "/": _get_index,
        "/catalog.json": functools.partial(_get_catalog, cfg),
        "/guide": _get_guide,
    }
    _POST_ROUTES: RouteTable = {
        "/toggle": json_body(functools.partial(_post_toggle, cfg)),
        "/toggle-pack": json_body(functools.partial(_post_toggle_pack, cfg)),
        "/prompt": json_body(functools.partial(_post_prompt, cfg)),
        "/prompt-reset": json_body(functools.partial(_post_prompt_reset, cfg)),
        "/apply": functools.partial(_post_apply, cfg),
    }

    class Handler(WizardHandler):
        # Abort a connection whose client stalls mid-request (e.g. a Content-Length
        # that never sends the body) instead of pinning a request thread: a request
        # in flight also holds off the idle exit.
        timeout = 30
        get_routes = _GET_ROUTES
        post_routes = _POST_ROUTES
        get_resolve = _detail_route
        max_json_bytes = _JSON_BODY_LIMIT

    return Handler
