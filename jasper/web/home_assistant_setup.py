# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Home Assistant connection wizard at /assistant/ha/.

Three states: no URL configured (mDNS browse next to a manual URL field;
cross-subnet networks return zero mDNS hits, so the manual path is
first-class), URL set but no/invalid token (paste a Long-Lived Access Token),
and connected.

Token validation hits `GET /api/` (cheap), NOT `/api/conversation/process`,
which could cost real money on LLM-backed HA agents.

No OAuth: HA's IndieAuth requires the client_id to be a publicly reachable URL
with a `<link rel="redirect_uri">` tag, so the wizard uses a pasted token.
"""
from __future__ import annotations

import asyncio
import functools
import html
import json
import logging
import urllib.parse
from collections.abc import Mapping
from http.server import BaseHTTPRequestHandler
from typing import Any

from jasper.control.service_restart import restart_voice_daemon
from jasper.tools import home_assistant_client as _ha_mod
from ..net import mdns
from jasper.platform.log_event import log_event
from jasper.platform.atomic_io import write_env_file
from jasper.platform.env_file import delete_env_file, read_env_file
from ..control.service_restart import RestartOutcome
from ._common import (
    Flash,
    Refused,
    RouteTable,
    WizardHandler,
    begin_request,
    csrf_field_html,
    flash_refusals,
    form_guarded,
    read_guarded,
    mask_secret,
    saving,
    send_html_response,
    SECRET_ENV_MODE,
    typed_back,
)
from .chrome import canonical_page, json_island, return_to_href

logger = logging.getLogger(__name__)


HA_ENV_FILE = _ha_mod.HA_ENV_FILE
HA_ENV_OWNER = "JTS /assistant/ha wizard"

# What the official HA zeroconf integration advertises; python-zeroconf needs the
# trailing `.local.`.
HA_SERVICE_TYPE = "_home-assistant._tcp.local."

# python-zeroconf re-broadcasts queries with backoff (1s, 2s, 4s); 4s captures the
# common PTR → SRV → TXT roundtrip on most home networks, and longer rarely
# surfaces new instances.
DISCOVERY_TIMEOUT_SEC = 4.0

RECENT_URLS_MAX = 3

ENV_URL = _ha_mod.ENV_URL
ENV_TOKEN = _ha_mod.ENV_TOKEN
ENV_AGENT_ID = _ha_mod.ENV_AGENT_ID
ENV_VERIFY_SSL = _ha_mod.ENV_VERIFY_SSL
ENV_RECENT_URLS = _ha_mod.ENV_RECENT_URLS


def _bracket_ipv6(host: str) -> str:
    """Wrap an IPv6 literal in brackets: in `http://fe80::1:8123` the colons of
    the literal collide with the host:port separator. Anything else is
    unchanged."""
    s = str(host)
    if not s or s.startswith("["):
        return s
    # Only an IPv6 literal has a colon; IPv4 and mDNS hostnames never do.
    if ":" in s:
        return f"[{s}]"
    return s


def _normalize_url(raw: str) -> str:
    """The base URL of what the user typed or pasted, with no trailing slash and
    no /api suffix. Empty input, or a scheme other than http and https, returns
    ''. The default scheme is http, and HA's default port 8123 is appended to an
    http URL without a port; an https URL keeps its port or none.
    """
    s = (raw or "").strip()
    if not s:
        return ""
    if "://" not in s:
        s = "http://" + s
    try:
        parsed = urllib.parse.urlparse(s)
    except ValueError:  # an unbalanced IPv6 bracket
        return ""
    if parsed.scheme not in ("http", "https"):
        return ""
    netloc = parsed.netloc
    # Reject obvious garbage: "://not-a-url" parses to a netloc that is not a
    # real host.
    host_part = netloc.split("@")[-1]
    bare_host = host_part.split(":")[0].lstrip("[").rstrip("]")
    if not bare_host or not bare_host[0].isalnum():
        return ""
    # A DNS label holds 63 characters at most. A pasted access token has longer
    # parts; saved as an address, it would show on the page.
    if max(map(len, bare_host.split("."))) > 63:
        return ""
    if ":" not in host_part.split("]")[-1]:  # a colon inside [ipv6] is no port
        if parsed.scheme == "http":
            netloc = netloc + ":8123"
    return f"{parsed.scheme}://{netloc}".rstrip("/").removesuffix("/api").rstrip("/")


def _recent_urls(state: dict[str, str]) -> list[str]:
    raw = state.get(ENV_RECENT_URLS, "").strip()
    if not raw:
        return []
    try:
        urls = json.loads(raw)
    except (ValueError, TypeError):
        return []
    if not isinstance(urls, list):
        return []
    return [u for u in urls if isinstance(u, str) and u][:RECENT_URLS_MAX]


def _push_recent_url(existing: list[str], url: str) -> list[str]:
    out = [u for u in existing if u != url]
    out.insert(0, url)
    return out[:RECENT_URLS_MAX]


def _write_url(
    path: str, url: str, existing: dict[str, str], *,
    token: str = "", agent_id: str = "", verify_ssl: bool = True,
) -> None:
    values = {ENV_URL: url}
    recent = _recent_urls(existing)
    if token:
        values.update({
            ENV_TOKEN: token,
            ENV_AGENT_ID: agent_id,
            ENV_RECENT_URLS: json.dumps(_push_recent_url(recent, url)),
        })
    if not verify_ssl:
        values[ENV_VERIFY_SSL] = "0"
    if recent and not token:
        values[ENV_RECENT_URLS] = json.dumps(recent)
    write_env_file(path, values, mode=SECRET_ENV_MODE, owner=HA_ENV_OWNER)


def discover_sync(timeout: float = DISCOVERY_TIMEOUT_SEC) -> list[dict[str, str]]:
    """Browse the LAN for Home Assistant, at most one entry per mDNS service name;
    [] across subnets (mDNS is link-local)."""
    try:
        out: list[dict[str, str]] = []
        for svc in mdns.browse_once(HA_SERVICE_TYPE, timeout=timeout):
            # The SRV record is the reliable source for host:port: TXT fields like
            # internal_url / external_url / base_url are often empty in practice.
            host = (svc.server or "").rstrip(".")
            port = svc.port or 8123
            # Over IPv4 mDNS a responder may still advertise AAAA records.
            target_host = _bracket_ipv6(svc.addresses[0]) if svc.addresses else host
            if not target_host:
                continue
            url = _normalize_url(f"http://{target_host}:{port}")
            out.append({
                "name": svc.name,
                "host": host,
                "port": str(port),
                "location_name": svc.txt.get("location_name", "") or "Home Assistant",
                "version": svc.txt.get("version", ""),
                "url": url,
            })
        return out
    except Exception:  # noqa: BLE001 — discovery is best-effort; never 500 /discover
        logger.exception("ha discover: scan failed")
        return []


async def _verify_async(
    url: str, token: str, *, verify_ssl: bool = True,
) -> dict[str, Any]:
    """The answer of ./verify: {ok, error}, with the outcome when HA was asked, and
    on success also instance_name, version and the agents. HAClient owns every HA
    REST detail; this function only maps failures to user-facing strings.
    """
    url = _normalize_url(url)
    if not url:
        return {"ok": False, "error": "URL is empty or unparseable."}
    if not token.strip():
        return {"ok": False, "error": "Token is empty."}

    client = _ha_mod.HAClient(url=url, token=token, verify_ssl=verify_ssl)
    try:
        health, cfg, agents = await client.probe()
    finally:
        await client.aclose()
    if not health.ok:
        return {
            "ok": False, "outcome": health.outcome,
            "error": _health_error(url, health.outcome),
        }

    return {
        "ok": True,
        "url": url,
        "instance_name": str(cfg.get("location_name") or "Home Assistant"),
        "version": str(cfg.get("version") or ""),
        "agents": agents,
    }


def _health_error(url: str, outcome: str) -> str:
    if outcome == _ha_mod.OUTCOME_TIMEOUT:
        return (
            f"Connection to {url} timed out. "
            "Check the URL and that the speaker can see it on the network."
        )
    if outcome == _ha_mod.OUTCOME_NETWORK:
        return (
            f"Couldn't reach Home Assistant at {url}. "
            "Check the URL and that the speaker can see it on the network."
        )
    return {
        _ha_mod.OUTCOME_AUTH:
            "Token wasn't accepted. Make sure you copied the whole "
            "token from Home Assistant — they're around 180 characters long.",
        _ha_mod.OUTCOME_NOT_HA:
            "URL didn't look like a Home Assistant instance "
            "(/api/ returned a different response).",
        _ha_mod.OUTCOME_AGENT_ERROR:
            "Home Assistant answered with a server error. Check its logs, "
            "then try again.",
    }.get(outcome, "Home Assistant returned an unexpected response body.")


def verify_sync(
    url: str, token: str, *, verify_ssl: bool = True,
) -> dict[str, Any]:
    try:
        return asyncio.run(_verify_async(url, token, verify_ssl=verify_ssl))
    except Exception as e:  # noqa: BLE001
        log_event(logger, "ha.verify", outcome="error", error_type=type(e).__name__, level=logging.ERROR)
        return {"ok": False, "error": "Internal error during validation."}


def ready_sync(
    url: str, token: str, *, verify_ssl: bool = True,
) -> dict[str, Any]:
    """One HTTP call to GET /api/, where `verify_sync` makes 3: the page polls it
    once a second for up to 15 s after a save."""
    if not url or not token.strip():
        return {"ok": False}

    async def _probe() -> bool:
        client = _ha_mod.HAClient(url=url, token=token, verify_ssl=verify_ssl)
        try:
            return (await client.probe_health()).ok
        finally:
            await client.aclose()

    try:
        return {"ok": asyncio.run(_probe())}
    except Exception as e:  # noqa: BLE001
        log_event(logger, "ha.ready", outcome="error", error_type=type(e).__name__, level=logging.DEBUG)
        return {"ok": False}


def _profile_link(url: str) -> str:
    """HA's Profile → Security tab, where Long-Lived Access Tokens live."""
    if not url:
        return ""
    return f"{url}/profile/security"


def _state_machine(state: dict[str, str]) -> str:
    """'none' / 'partial' / 'connected', from the env file alone: 'connected' means
    that URL + token are set, not that HA answers."""
    url = state.get(ENV_URL, "").strip()
    token = state.get(ENV_TOKEN, "").strip()
    if url and token:
        return "connected"
    if url and not token:
        return "partial"
    return "none"


def _render_index(
    state: dict[str, str],
    csrf_token: str = "",
    *,
    status_msg: str = "",
    back_href: str = "/assistant/",
    submitted: Mapping[str, str] | None = None,
) -> bytes:
    machine = _state_machine(state)
    if machine == "connected":
        body = _state_connected_html(state, csrf_token, submitted)
    elif machine == "partial":
        body = _state_partial_html(state, csrf_token)
    else:
        body = _state_none_html(state, csrf_token, submitted)
    return canonical_page(
        "Home Assistant", body,
        page_css_href="/assets/home-assistant/home-assistant.css",
        module="/assets/home-assistant/js/main.js",
        csrf_token=csrf_token, status_msg=status_msg, back_href=back_href,
    )


def _state_none_html(
    state: dict[str, str], csrf_token: str = "",
    submitted: Mapping[str, str] | None = None,
) -> str:
    """State 1: no URL set. Recent URLs ride in escaped data-url attributes;
    discovered instance names/URLs are untrusted (mDNS-advertised), and the page's
    module builds those rows with DOM text APIs."""
    recent = _recent_urls(state)
    recent_html = ""
    if recent:
        chips = " ".join(
            f'<button type="button" class="btn btn--ghost recent-link" '
            f'data-url="{html.escape(u, quote=True)}">{html.escape(u)}</button>'
            for u in recent
        )
        recent_html = f"""
        <div class="recent-urls">
          <span class="eyebrow">Recent</span> {chips}
        </div>"""
    typed_url = typed_back(submitted, "url")
    if "@" in typed_url or len(typed_url) > 100:
        # A login in the URL, or a token (about 180 characters) in this field.
        typed_url = ""
    return f"""
<p class="form-hint">Connect your speaker to Home Assistant so it can control
your smart-home devices when you ask (lights, switches, thermostats,
scenes, scripts, automations).</p>

<div class="info-card">
  <h2 class="section__title">Choose a Home Assistant instance</h2>
  <div class="form-actions">
    <button id="discover-btn" type="button" class="btn btn--default">Find Home Assistant on this network</button>
    <span id="discover-status" class="form-hint"></span>
  </div>
  <div id="discover-results" class="discover-list"></div>
  {recent_html}
</div>

<form id="manual-form" method="post" action="./save">
  {csrf_field_html(csrf_token)}
  <div class="field">
    <label for="url">Or enter the URL manually</label>
    <input type="text" name="url" id="url" placeholder="http://homeassistant.local:8123"
           value="{html.escape(typed_url)}"
           autocomplete="off" autocapitalize="off" spellcheck="false">
    <p class="form-hint">Common values: <code>homeassistant.local:8123</code>,
    <code>192.168.1.42:8123</code>, or whatever address you use to open
    Home Assistant in your browser.</p>
  </div>
  <input type="hidden" name="token" value="">
  <input type="hidden" name="agent_id" value="">
  <div class="form-actions">
    <button type="submit" class="btn btn--primary">Continue &rarr;</button>
  </div>
</form>
"""


def _state_partial_html(state: dict[str, str], csrf_token: str = "") -> str:
    """State 2: URL set, token missing or invalid."""
    url = state.get(ENV_URL, "")
    profile_url = _profile_link(url)
    is_https = url.startswith("https://")
    verify_ssl = _ha_mod.verify_ssl_from_state(state)
    # HTTPS only: plain HTTP has no TLS to verify. The field is named for the
    # user's action, so checked means verify_ssl=False.
    ssl_block = ""
    if is_https:
        checked_attr = "checked" if not verify_ssl else ""
        ssl_block = f"""
  <label class="check-field">
    <input type="checkbox" name="accept_self_signed" value="on" {checked_attr}>
    <span><strong>Accept a self-signed certificate.</strong>
    <span class="form-hint">
      Enable this only for Home Assistant instances on your own LAN
      that don't have a publicly-trusted certificate. Leaving it off
      is the safe default and works for Nabu Casa / Let's Encrypt /
      any other valid TLS.
    </span></span>
  </label>
  <input type="hidden" name="accept_self_signed_present" value="1">"""
    return f"""
<p class="form-hint">Step 2 of 2 — paste a token so the speaker can talk to
Home Assistant.</p>

<div class="info-card">
  <span class="eyebrow">Home Assistant URL</span>
  <p class="url-display">{html.escape(url)}</p>
</div>

<form method="post" action="./save">
  {csrf_field_html(csrf_token)}
  <input type="hidden" name="url" value="{html.escape(url)}">

  <div class="field">
    <label for="token">Long-Lived Access Token</label>
    <textarea name="token" id="token" rows="3" class="token-input"
              autocomplete="off" autocapitalize="off" spellcheck="false"
              placeholder="eyJ0eXAiOi…  (~180 characters)"></textarea>
    <p class="form-hint">In Home Assistant, open
      <a href="{html.escape(profile_url)}" target="_blank" rel="noopener">{html.escape(profile_url)}</a>,
      scroll to the bottom, click <strong>Create Token</strong>, name it
      something like &ldquo;JTS Speaker&rdquo;, and paste the value here.
      The token is shown only once — copy it carefully.</p>
  </div>
  {ssl_block}

  <div class="form-actions">
    <button type="submit" class="btn btn--primary">Verify and save</button>
    <a class="btn btn--ghost" href="./reset">Use a different URL</a>
  </div>
</form>
"""


# A self-contained prompt that the user pastes into any coding agent. Its two
# placeholders ({HA_URL_PLACEHOLDER}, {HA_TOKEN_PLACEHOLDER}) are filled in the
# browser with fill-in-yourself text, never the stored values.
VOICE_PACK_PROMPT = """\
# JTS smart speaker — Home Assistant voice setup

You're helping me wire my Home Assistant scenes/scripts to natural
voice phrases so my JTS smart speaker
(https://github.com/jaspercurry/JTS) can control them reliably.

## Why this is needed

JTS forwards smart-home commands to my Home Assistant's conversation
API. HA's default conversation agent is rule-based — it only
understands precise phrasing like "turn off the bedroom lights", not
"bedroom off" or "bedroom dark". The fix is **sentence-trigger
automations** in HA, one per phrase, that bypass HA's NLU and route
directly to a scene or script.

## Credentials

- HA URL: `{HA_URL_PLACEHOLDER}`
- Long-lived access token: `{HA_TOKEN_PLACEHOLDER}`

If either is a placeholder, ask me to paste the real value. The token
comes from `<HA URL>/profile/security` → "Long-Lived Access Tokens" →
Create.

## Step 0 — Confirm I've taken a backup

Before any writes, ask me to take an HA backup (Settings → System →
Backups → Create backup). 30 seconds, gives a clean rollback point.
Wait for my confirmation before continuing.

## Step 1 — Audit my actual usage (~21 days of logbook)

Authenticate every HA request with `Authorization: Bearer <token>`.

Pull the logbook:

```
GET <HA_URL>/api/logbook/<ISO-8601 start with +00:00 offset>?end_time=<ISO-8601 end>
```

(Default window is ~1 day if you omit `end_time` — supply both.)

Each entry has fields: `entity_id`, `name`, `when`, `domain` (e.g.
`'homekit'`), `context_domain`, `context_name`, `context_user_id`,
`message`. **Use these to classify each scene/script firing by
source:**

- `domain == 'homekit'` OR `context_domain == 'homekit'` → **HomeKit /
  Siri / Home app** (user voice today)
- `context_domain == 'automation'` AND `context_name` matches
  "Hue Remote" / "Remote" / "Btn" → **physical button**
- `context_domain == 'automation'` AND `context_name` matches "Motion"
  → **motion sensor** (skip — automatic, not voice-relevant)
- `context_domain == 'automation'` AND `context_name` matches
  "Door Unlocked" / "Unlock" → **door-unlock chain** (automatic)
- `context_domain == 'conversation'` → **existing HA voice** (possibly
  JTS already)
- `context_domain == 'alexa'` → **Alexa voice**
- `context_domain == 'mobile_app'` → **HA mobile app**
- Otherwise → **manual / dashboard / schedule**

Aggregate per scene/script: total fires, breakdown by source, friendly
name.

Also pull `/api/states` to get the canonical `friendly_name` for every
scene/script — HomeKit sometimes overwrites friendly_name to
"HomeKit" in logbook entries.

## Step 2 — Ask me clarifying questions

Based on what you find, ask me ~3–6 focused questions:

- **Layout** — any open-plan / shared rooms? ("Kitchen and living room
  are one space" changes whether "kitchen off" should kill both rooms
  or just kitchen-side fixtures.)
- **Naming — the load-bearing question.** For each scene/script that
  fires more than a handful of times, ask what I'd actually **say** to
  trigger it. HA's `friendly_name` often describes *what the lights
  do* (e.g. "Cook Mode" — bright kitchen for cooking) rather than *how
  I'd describe them* (e.g. "kitchen bright"). Walk the list with me
  and capture phrase → target pairs explicitly. This is the step that
  prevents "I said 'kitchen bright' and nothing happened" 48 hours
  after deploy.
- **Door unlocks** — should I add voice for unlocks? Default is **no**
  — voice unlock is a weaker security posture than phone + FaceID.
  Lock is safe to add.
- **Existing voice surfaces** — am I migrating from HomeKit/Alexa to
  JTS, or supplementing? (Affects which targets to prioritize.)
- **Sanity check** — anything from your audit that looks like a
  phrase I'd say but isn't obvious to you.

## Step 3 — Propose, then wait for explicit OK

Present the proposal in **two sections** so I can see both what you're
wiring AND what you're skipping. The second section is the one that
prevents gaps from shipping.

### Section A — Phrases I propose to wire

Grouped **by room/area** (not by priority — by where in the house
they live). For each row:

- Phrase aliases (3–6 variants — HA syntax supports `(a|b|c)` and
  `[optional]`; be liberal, natural speech varies)
- → target `entity_id`
- Fire count over the audit window + source breakdown
- Priority hint (P1 = heavy voice use today / P2 = occasional /
  P3 = obvious gap, no voice today)

Example:

```
BEDROOM
  "bedroom (medium|med|med bright)" / "set [the] bedroom to (medium|med)"
    → scene.warm_bedroom_med_bright_side_floor_lamps
    (20 fires: 11 Hue Remote, 9 HomeKit voice — P1)
```

### Section B — Scenes/scripts I did NOT wire (and why)

List **every other scene and script in my HA** with a 1-line reason
each:

- "Motion-only — fires N times via sensor, never voice-relevant"
- "Never fired in the audit window — likely unused"
- "Friendly name `<X>` is ambiguous — what phrase would you say?"
- "Has Hue Remote button but no clear verbal phrase — confirm before
  wiring"
- "Bundled into another target's phrases (e.g. covered by `kitchen
  off` which fires `<combined_script>`)"

For each in this section, ask whether I want it wired. **This is
where gaps surface**: e.g. a `Cook Mode` script I'd call "kitchen
bright" — if I don't see "kitchen bright" in Section A, this is
where I notice and ask you to add it before deploy.

---

**Wait for me to say "proceed" before deploying anything.** I will
likely edit either section first — moving entries from B → A,
renaming phrases, tightening aliases.

## Step 4 — Deploy via HA's config API

For each approved automation:

1. **Check for existing** — GET `/api/states`, find any automation
   whose `attributes.friendly_name` equals `"Voice: <Alias>"`. If
   found, reuse its `attributes.id` (a numeric string). If not,
   generate a fresh id, e.g. `str(int(time.time() * 1000) + index)`.
2. **POST** to `/api/config/automation/config/{numeric_id}` with body:

```json
{
  "alias": "Voice: <Alias>",
  "description": "Auto-generated by JTS voice pack. Target: <entity_id>",
  "mode": "single",
  "trigger": [{"platform": "conversation",
               "command": ["phrase1", "phrase2"]}],
  "condition": [],
  "action": [{
    "service": "scene.turn_on",
    "target": {"entity_id": "<entity_id>"},
    "metadata": {}
  }]
}
```

For scripts use `"service": "script.turn_on"`.

3. After all writes, POST `/api/services/automation/reload` with body
   `{}` so changes take effect immediately.
4. **Verify** by GETting each `/api/config/automation/config/{id}`
   back. Confirm alias, the conversation trigger commands list, and
   the action target entity_id.

## Step 5 — Hand off

Tell me which phrases to try, grouped by room. Format: "Say to JTS:
'bedroom dark' / 'open the blinds' / ...". **Do NOT trigger them
yourself** via `/api/conversation/process` — that fires the action
immediately, which moves real things in my home (lights, blinds,
locks). I'll test on JTS.

## Idempotency / re-runs

I may re-paste this prompt weeks from now after adding new HA
scenes/scripts. When you re-run:

- Detect existing `Voice:` automations from `/api/states` (filter
  where `friendly_name` starts with `"Voice: "`).
- Propose only **net-new** targets and **updates** to existing
  aliases. Don't re-create what's already there.
- If renaming a `Voice:` automation (alias change), **UPDATE in
  place** at its existing numeric id. **Never CREATE a new automation
  with the new name** — that orphans the old one with the same
  trigger phrases still active.

## DO NOT

- **Don't fire test actions** via `/api/conversation/process`. It
  executes; for blinds, locks, or scenes affecting rooms I might be
  in, that's disruptive. Verify by GET only.
- **Don't add voice for door unlocks** unless I explicitly say yes,
  even if my data shows heavy unlock use today. Lock is fine.
- **Don't modify any automation that doesn't start with `Voice:`.**
  My Hue Remote automations, motion sensors, and door-unlock chains
  are out of scope.
- **Don't propose voice for entities with zero fires** in the audit
  window. Low signal, high clutter.
- **Don't propose more than ~20 phrases** in one batch. If the pack
  is large, prioritize P1 first and offer to add more later.
- **Don't assume I want to replace HomeKit/Alexa.** Ask first.
- **Don't leave orphans on rename.** UPDATE in place at the existing
  numeric id; never CREATE under the new alias.

## API reference

| Method | Path | Purpose |
|---|---|---|
| GET | `/api/` | Confirm token works |
| GET | `/api/logbook/{iso_start}?end_time={iso_end}` | Usage history |
| GET | `/api/states` | Find entities + existing `Voice:` automations |
| GET | `/api/config/automation/config/{numeric_id}` | Read a UI-managed automation |
| POST | `/api/config/automation/config/{numeric_id}` | Create or update |
| POST | `/api/services/automation/reload` (body `{}`) | Reload after writes |

Authenticate with `Authorization: Bearer <token>`. Conversation trigger
schema is `{"platform": "conversation", "command": [...]}` at the top
of the `trigger` list. HA's config API normalizes singular
`trigger`/`action` keys to plural `triggers`/`actions` on read —
accept both shapes when verifying.

---

Begin by acknowledging the brief and (if URL/token are placeholders)
asking me for the real values. Then proceed with the audit and report
what you find before proposing.
"""


def _state_connected_html(
    state: dict[str, str], csrf_token: str = "",
    submitted: Mapping[str, str] | None = None,
) -> str:
    """State 3: URL + token both set, shown as healthy without a check; the user
    can hit "Test connection". The token is shown masked only; no route returns
    it."""
    url = state.get(ENV_URL, "")
    token = state.get(ENV_TOKEN, "")
    agent_id = state.get(ENV_AGENT_ID, "")
    # agent_id is free user text: it reaches the module through the escaped data
    # island, never interpolated into executable JS.
    page_data_island = json_island("ha-page-data", {
        "currentAgent": (submitted or {}).get("agent_id", agent_id),
        "voicePackPrompt": VOICE_PACK_PROMPT,
    })
    return f"""
<p class="form-hint">Connected. The speaker will delegate smart-home requests
to this Home Assistant instance.</p>

<div class="info-card">
  <p class="form-hint"><strong>Voice tools.</strong> Manage Home Assistant tool
  prompts and enablement in <a href="/assistant/tools/pack/home-assistant/">Tools</a>.</p>
</div>

<div class="info-card">
  <dl class="deflist">
    <dt>URL</dt>
    <dd>{html.escape(url)}</dd>
    <dt>Token</dt>
    <dd>{html.escape(mask_secret(token))}</dd>
    <dt>Agent</dt>
    <dd id="agent-display">{html.escape(agent_id) if agent_id else "(Home Assistant default)"}</dd>
  </dl>
  <div class="form-actions">
    <button id="test-btn" type="button" class="btn btn--default">Test connection</button>
    <span id="test-status" class="form-hint"></span>
  </div>
</div>

<div class="info-card">
  <h2 class="section__title">Make voice phrases work for your setup</h2>
  <p class="form-hint">HA's default voice agent only understands precise phrasing —
  "turn off the bedroom lights" works, but "bedroom off" or
  "bedroom dark" doesn't. The fix is sentence-trigger automations
  in HA, one per phrase, that route directly to your scenes and
  scripts.</p>
  <p class="form-hint">Rather than write these by hand, copy the prompt below into
  your coding agent of choice (Claude Code, Cursor, Aider, ChatGPT
  with tool use, etc.) and let it audit your actual usage, ask a
  few clarifying questions, and deploy the pack.</p>
  <div class="form-actions">
    <button id="copy-voice-prompt-btn" type="button" class="btn btn--primary">Copy prompt</button>
    <span id="copy-voice-prompt-feedback" class="copy-feedback"></span>
  </div>
  <p class="form-hint"><strong>Recommended:</strong>
  take an HA backup first (Settings → System → Backups → Create
  backup). The agent only creates automations prefixed
  <code>Voice:</code> and never modifies your existing ones, but
  a backup is cheap insurance.</p>
</div>

<details class="info-card">
  <summary><strong>Conversation agent (advanced)</strong></summary>
  <div>
    <p class="form-hint">By default the speaker uses whichever conversation agent you've
    set as the default in Home Assistant — Settings → Voice Assistants
    → Default agent. Override here only when you want JTS to use a
    different agent than your other Home Assistant interfaces (e.g.
    a cheaper rule-based agent for the speaker, an LLM-backed agent
    for the dashboard).</p>

    <form method="post" action="./save">
      {csrf_field_html(csrf_token)}
      <input type="hidden" name="url" value="{html.escape(url)}">
      <!-- Token deliberately omitted. The save handler keeps the
           existing token when the form's token field is empty. -->
      <input type="hidden" name="token" value="">
      <div class="field">
        <label for="agent_id">Agent override</label>
        <select name="agent_id" id="agent_id">
          <option value="">(use Home Assistant's default)</option>
        </select>
        <p class="form-hint">The list populates from your Home Assistant when you open
        this page. Pick an option and click Save.</p>
      </div>
      <div class="form-actions">
        <button type="submit" class="btn btn--primary">Save agent override</button>
      </div>
    </form>
  </div>
</details>

<div class="info-card">
  <p class="form-hint"><strong>Disconnect.</strong> Removes the URL and token from this
  speaker. Smart-home commands will stop working until you reconnect.
  Doesn't change anything in Home Assistant itself.</p>
  <form method="post" action="./disconnect" id="disconnect-form"
        data-confirm="Disconnect this speaker from Home Assistant?"
        data-confirm-danger="1">
    {csrf_field_html(csrf_token)}
    <div class="form-actions">
      <button type="submit" class="btn btn--danger">Disconnect</button>
    </div>
  </form>
</div>

{page_data_island}
"""


def _forget_connection(path: str) -> None:
    """Drop URL, token and agent but keep the recent URLs, so the user can
    reconnect quickly from state 1. With no recent URLs the file goes."""
    recent = _recent_urls(read_env_file(path))
    if recent:
        write_env_file(
            path, {ENV_RECENT_URLS: json.dumps(recent)},
            mode=SECRET_ENV_MODE, owner=HA_ENV_OWNER,
        )
    else:
        delete_env_file(path)


def _get_index(cfg: dict[str, Any], handler: BaseHTTPRequestHandler) -> None:
    state = read_env_file(cfg["state_path"])
    ctx = begin_request(handler)
    send_html_response(handler, _render_index(
        state, ctx["csrf_token"], status_msg=ctx["flash"],
        back_href=return_to_href(handler.path, default="/assistant/"),
    ))


def _get_reset(cfg: dict[str, Any], _handler: BaseHTTPRequestHandler) -> Flash:
    # A GET that mutates, hence read_guarded on its table entry.
    with saving("Could not reset"):
        _forget_connection(cfg["state_path"])
    return Flash()


def _post_discover(
    cfg: dict[str, Any], _handler: BaseHTTPRequestHandler,
) -> dict[str, Any]:
    # Read-only network probe, so no CSRF token. `read_guarded` still keeps a
    # DNS-rebinding or cross-site origin from triggering the LAN scan.
    instances = discover_sync(
        cfg.get("discovery_timeout", DISCOVERY_TIMEOUT_SEC),
    )
    return {"instances": instances}


def _post_ready(
    cfg: dict[str, Any], _handler: BaseHTTPRequestHandler,
) -> dict[str, Any]:
    state = read_env_file(cfg["state_path"])
    return ready_sync(
        state.get(ENV_URL, ""), state.get(ENV_TOKEN, ""),
        verify_ssl=_ha_mod.verify_ssl_from_state(state),
    )


def _post_verify(
    cfg: dict[str, Any], _handler: BaseHTTPRequestHandler,
) -> dict[str, Any]:
    # Uses the saved URL + token. Read-only, so no CSRF token; the response leaks
    # the configured HA URL, instance name, version and agent list, so
    # `read_guarded` keeps a DNS-rebinding or cross-site origin from fetching it.
    state = read_env_file(cfg["state_path"])
    return verify_sync(
        state.get(ENV_URL, ""), state.get(ENV_TOKEN, ""),
        verify_ssl=_ha_mod.verify_ssl_from_state(state),
    )


def _post_save(
    cfg: dict[str, Any], handler: BaseHTTPRequestHandler, form: dict[str, str],
) -> Flash:
    raw_url = (form.get("url") or "").strip()
    raw_token = (form.get("token") or "").strip()
    agent_id = (form.get("agent_id") or "").strip()
    existing = read_env_file(cfg["state_path"])
    # An unchecked box posts nothing, so the hidden marker tells "unchecked" from
    # "not on this form" (state 1): there the saved choice stays, and
    # verification is not silently re-enabled.
    if "accept_self_signed_present" in form:
        verify_ssl = not bool(form.get("accept_self_signed"))
    else:
        verify_ssl = _ha_mod.verify_ssl_from_state(existing)

    shown = {**existing, ENV_VERIFY_SSL: "1" if verify_ssl else "0"}
    page = functools.partial(_render_index, shown, submitted=form)
    normalized_url = _normalize_url(raw_url)
    if not normalized_url:
        raise Refused(
            "That address can't be Home Assistant. Use one that starts with "
            "http:// or https://, such as 'http://homeassistant.local:8123' or "
            "'http://192.168.1.42:8123'.",
            render=page,
        )

    write = functools.partial(_write_url, cfg["state_path"], normalized_url, existing)
    existing_token = existing.get(ENV_TOKEN, "").strip()
    # No token pasted: persist the URL alone and go to state 2 for the token. That
    # is state 1's URL-only submit, or a URL change, which drops the saved token:
    # it belongs to a different HA instance.
    if not raw_token and (
        not existing_token or existing.get(ENV_URL, "") != normalized_url
    ):
        with saving(render=page):
            write()
        return Flash()

    token = raw_token or existing_token
    # Validate before persisting: a broken config would leave the daemon talking to
    # a dead URL.
    result = verify_sync(normalized_url, token, verify_ssl=verify_ssl)
    if not result.get("ok"):
        error = result.get("error", "Connection failed.")
        # HA shows a long-lived token only once: a failed check never removes a
        # stored one.
        if not existing_token:
            with saving(render=page):
                write(verify_ssl=verify_ssl)
        elif not raw_token and result.get("outcome") != _ha_mod.OUTCOME_AUTH:
            raise Refused(error, render=page)
        # State 2 is the only page with a token field.
        raise Refused(
            error + " Paste the token again.",
            render=functools.partial(
                _render_index, {**shown, ENV_URL: normalized_url, ENV_TOKEN: ""},
            ),
        )

    with saving(render=page):
        write(token=token, agent_id=agent_id, verify_ssl=verify_ssl)

    outcome = restart_voice_daemon().outcome
    # No URL/token in the line: the token is a secret and the URL is network
    # topology.
    log_event(logger, "ha.connect", client=handler.address_string())
    instance = result.get("instance_name") or "Home Assistant"
    version = result.get("version")
    label = f"{instance}" + (f" ({version})" if version else "")
    # restarting=1 makes the page poll ./ready behind a "Configuring…" banner. Only
    # when a restart happened, or the banner names one that never comes.
    target = "./?restarting=1" if outcome is RestartOutcome.RAN else "./"
    return Flash(f"Connected to {label}.", to=target, restart=outcome)


def _post_disconnect(
    cfg: dict[str, Any], handler: BaseHTTPRequestHandler, _form: dict[str, str],
) -> Flash:
    with saving("Could not disconnect"):
        _forget_connection(cfg["state_path"])
    outcome = restart_voice_daemon().outcome
    log_event(logger, "ha.disconnect", client=handler.address_string())
    return Flash("Disconnected.", restart=outcome)


def _make_handler(overrides: Mapping[str, Any] | None = None) -> type[WizardHandler]:
    cfg = {"state_path": HA_ENV_FILE, **(overrides or {})}
    _GET_ROUTES: RouteTable = {
        "/": functools.partial(_get_index, cfg),
        "/reset": read_guarded(flash_refusals(functools.partial(_get_reset, cfg))),
    }
    _POST_ROUTES = {
        "/discover": read_guarded(functools.partial(_post_discover, cfg)),
        "/ready": read_guarded(functools.partial(_post_ready, cfg)),
        "/verify": read_guarded(functools.partial(_post_verify, cfg)),
        "/save": form_guarded(functools.partial(_post_save, cfg)),
        "/disconnect": form_guarded(functools.partial(_post_disconnect, cfg)),
    }

    class Handler(WizardHandler):
        get_routes = _GET_ROUTES
        post_routes = _POST_ROUTES
        post_guard = "per-body"

    return Handler
