# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""The page for adding household Spotify accounts (http://jts.local/spotify/).

Auth is Spotify Authorization Code with PKCE; the Client Secret is not used and
the user pastes only the Client ID. Spotify's post-2025 rules require HTTPS for
any non-loopback redirect URI, so two modes side-step that:

  - bounce (default): Spotify redirects the phone to a static page on GitHub
    Pages (`https://jaspercurry.github.io/spotify-oauth-callback/
    ?host=<JASPER_HOSTNAME>`), which bounces the browser to
    `http://<JASPER_HOSTNAME>/spotify/oauth-callback?code=…&state=…` over plain
    HTTP, so the speaker needs no cert. The bounce page is a separate public
    repo (`jaspercurry/spotify-oauth-callback`) with no analytics or
    third-party scripts.
  - manual: Spotify redirects to `http://127.0.0.1:8888/callback` (the loopback
    exception). The phone cannot reach 127.0.0.1, so Safari shows "cannot
    connect"; the user pastes that URL into the setup page, which extracts the
    code. The wizard pre-warns about the error page.

State CSRF: each /start generates a random nonce, Spotify's `state` parameter
and the key of an in-memory pending-flows map (10-min TTL) whose value holds the
account name and the PKCE verifier/challenge pair. On callback unknown or expired
nonces are rejected.
"""
from __future__ import annotations

import functools
import html
import logging
import re
import time
import urllib.parse
from collections.abc import Mapping
from http.server import BaseHTTPRequestHandler
from typing import Any

from jasper.control.service_restart import restart_voice_daemon
from jasper.platform.env_load import SPOTIFY_CREDENTIALS_ENV_PATH
from jasper.platform.account_registry import ACCOUNT_NAME_PATTERN, valid_account_name
from jasper.local_sources.spotify_accounts import (
    Account,
    Registry,
    build_cache_handler,
    default_cache_path_for,
    registry_path,
)
from jasper.local_sources.spotify_router import (
    ACCOUNT_NEEDS_OAUTH,
    ACCOUNT_OK,
    ACCOUNT_REVOKED,
    SPOTIFY_SCOPE,
    AccountStatus,
    BuildResult,
    build_clients,
)
from jasper.local_sources.spotify_oauth import resolved_spotify_redirect_uri
from jasper.tools.spotify_uri import parse_playlist_uri, playlist_id_from_uri
from jasper.platform.log_event import log_event
from jasper.platform.secret_redaction import redact_secrets
from jasper.platform.atomic_io import write_env_file
from jasper.platform.env_file import delete_env_file, read_env_file
from ..control.service_restart import RestartOutcome, restart_systemd_units
from ._common import (
    SECRET_ENV_MODE,
    Flash,
    Refused,
    RouteTable,
    WizardHandler,
    begin_request,
    csrf_field_html,
    failure_text,
    flash_refusals,
    form_guarded,
    saving,
    send_html_response,
    typed_back,
    value_for_env,
)
from .oauth_pending import PendingFlows, new_nonce
from .chrome import canonical_page, return_to_href

logger = logging.getLogger(__name__)

# Spotify Developer App ID format: 32 lowercase hex characters.
_CLIENT_ID_RE = re.compile(r"^[0-9a-f]{32}$")

# OAuth flow modes. `bounce` redirects through the static GitHub Pages
# page; `manual` uses the loopback IP and a paste-the-URL fallback.
OAUTH_MODES = ("bounce", "manual")

DEFAULT_MANUAL_REDIRECT_URI = "http://127.0.0.1:8888/callback"


def _creds(cfg: dict[str, Any]) -> tuple[str, str]:
    """Client ID + OAuth mode, read fresh from the file per request. jasper.env
    is the fallback, as it is for the daemons."""
    creds = read_env_file(cfg["creds_path"])
    mode = value_for_env(creds, "SPOTIFY_OAUTH_MODE", "bounce")
    if mode not in OAUTH_MODES:
        logger.warning("unknown SPOTIFY_OAUTH_MODE=%r; defaulting to bounce", mode)
        mode = "bounce"
    return value_for_env(creds, "SPOTIFY_CLIENT_ID"), mode


def _redirect_uri_for_mode(mode: str, cfg: dict[str, Any]) -> str:
    if mode == "manual":
        return cfg.get("manual_redirect_uri") or DEFAULT_MANUAL_REDIRECT_URI
    return cfg["bounce_redirect_uri"]


# (account, code_verifier, code_challenge). Keep both PKCE halves: spotipy's
# SpotifyPKCE.get_access_token regenerates both when either is None, and
# Spotify then rejects the exchange with invalid_grant.
_PENDING_FLOWS = PendingFlows[tuple[str, str, str]]()


def _write_creds_file(client_id: str, mode: str, *, path: str) -> None:
    write_env_file(path, {
        "SPOTIFY_CLIENT_ID": client_id,
        "SPOTIFY_OAUTH_MODE": mode,
    }, mode=SECRET_ENV_MODE, owner="JTS /spotify wizard")


def _restart_spotify_consumers() -> RestartOutcome:
    # jasper-control holds the restart broker, so its own restart goes last.
    voice = restart_voice_daemon().outcome
    others = restart_systemd_units("jasper-control", "jasper-mux")
    return others if others is RestartOutcome.REFUSED else voice


# "Spotify setup" reads like it covers everything, but basic Spotify Connect
# (picking JTS in the app) needs nothing here.
_DISAMBIGUATION_BANNER = """
<div class="info-card advanced-note">
  <p>Spotify Connect already works from the Spotify app. Link accounts
  here for voice-start playback and household routing. Source on/off
  lives on the <a href="/sources/">Sources page</a>.</p>
</div>
"""


_PAGE_ASSETS = {
    "page_css_href": "/assets/spotify/spotify.css",
    "module": "/assets/spotify/js/main.js",
}


def _mode_picker_html(*, selected: str = "bounce") -> str:
    """Changing mode afterwards means resetting credentials and re-choosing."""
    bounce_checked = ' checked' if selected == 'bounce' else ''
    bounce_class = ' selected' if selected == 'bounce' else ''
    manual_checked = ' checked' if selected == 'manual' else ''
    manual_class = ' selected' if selected == 'manual' else ''
    return f"""
<div class="mode-picker">
  <label class="mode-option{bounce_class}">
    <input type="radio" name="mode" value="bounce"{bounce_checked}>
    <span class="mode-title">Bounce (recommended)</span>
    <span class="mode-sub">
      Smoothest setup. Spotify signs in through a static GitHub Pages
      redirect, then returns to this speaker.
    </span>
  </label>
  <label class="mode-option{manual_class}">
    <input type="radio" name="mode" value="manual"{manual_checked}>
    <span class="mode-title">Manual paste</span>
    <span class="mode-sub">
      No external redirect page. After Spotify approval, copy the
      browser URL and paste it back here.
    </span>
  </label>
</div>
"""


def _setup_wizard_html(
    csrf_token: str = "", *, status_msg: str = "", back_href: str = "/",
    submitted: Mapping[str, str] | None = None,
) -> bytes:
    """State 1: no CLIENT_ID configured."""
    csrf = csrf_field_html(csrf_token)
    # A Client Secret in this field must not come back; it looks like a Client ID.
    typed_id = typed_back(submitted, "client_id")
    if re.search(r"(?i)[0-9a-f]{32}", typed_id):
        typed_id = ""
    body = f"""
<p class="form-hint">Add the Spotify app identity JTS uses for voice playback.</p>

<h2>Step 1: Create a Spotify Developer App</h2>
<p><a class="btn btn--default" href="https://developer.spotify.com/dashboard"
       target="_blank" rel="noopener">Open Spotify Developer Dashboard &#8599;</a></p>
<p class="form-hint">Create an app, then copy its Client ID. The Client
   Secret is not needed.</p>

<form method="post" action="setup-credentials" id="creds-form">
  {csrf}

  <h2>Step 2: Pick how Spotify should send you back here</h2>
  {_mode_picker_html(selected=typed_back(submitted, "mode") or "bounce")}

  <h2>Step 3: Paste the Client ID</h2>
  <div class="field">
    <label for="client_id">Client ID</label>
    <input id="client_id" name="client_id" type="text" required
           autocomplete="off" autocapitalize="off" autocorrect="off" spellcheck="false"
           value="{html.escape(typed_id)}"
           placeholder="32 hex characters, e.g. 1a2b3c&hellip;">
    <p class="form-hint">Stored locally on the speaker. The Client Secret is not needed.</p>
  </div>

  <div class="form-actions">
    <button type="submit" class="btn btn--primary">Save and continue &rarr;</button>
  </div>
</form>
"""
    return canonical_page(
        "Set up Spotify on this speaker",
        _DISAMBIGUATION_BANNER + body, **_PAGE_ASSETS,
        csrf_token=csrf_token, status_msg=status_msg, back_href=back_href,
    )


def _redirect_uri_section_html(redirect_uri: str, client_id: str, mode: str) -> str:
    dashboard_link = f"https://developer.spotify.com/dashboard/{html.escape(client_id)}"
    redirect_safe = html.escape(redirect_uri)
    mode_note = (
        "This is the static redirect page hosted on GitHub Pages. "
        "Spotify accepts it because it's HTTPS; the page bounces "
        "you back to your speaker over plain HTTP."
        if mode == "bounce" else
        "This is a loopback IP address — Spotify allows it as a "
        "literal exception. Your phone can't actually reach 127.0.0.1, "
        "which is the point: the OAuth flow lands on a connection-refused "
        "page and you copy the URL back here."
    )
    return f"""
<h2>Add this redirect URL to your Spotify app</h2>
<p>Spotify needs to know where to send users back after they sign in.
   Paste this URL into your Developer App's <strong>Redirect URIs</strong> list.</p>

<div class="copy-row">
  <input id="redirect-uri" type="text" readonly value="{redirect_safe}"
         aria-label="Redirect URL" data-select-on-click>
  <button type="button" class="btn btn--default"
          data-copy="redirect-uri">Copy</button>
</div>
<p class="form-hint">{mode_note}</p>

<ol class="steps">
  <li>Click <strong>Open this app's settings &#8599;</strong> below &mdash; opens in a new tab.</li>
  <li>On Spotify's page, click <strong>Settings</strong> (or <strong>Edit</strong>),
      scroll to <strong>Redirect URIs</strong>, paste the URL above, click
      <strong>Add</strong>, then <strong>Save</strong> at the bottom.</li>
  <li>Come back here and add your account below.</li>
</ol>

<p><a class="btn btn--default" href="{dashboard_link}" target="_blank" rel="noopener">Open this app's settings &#8599;</a></p>
"""


def _add_account_form_html(
    csrf_token: str = "", submitted: Mapping[str, str] | None = None,
) -> str:
    csrf = csrf_field_html(csrf_token)
    return f"""
<h2>Add an account</h2>
<form method="post" action="start">
  {csrf}
  <div class="field">
    <label for="name">Your name (label only)</label>
    <input id="name" name="name" type="text" required pattern="{ACCOUNT_NAME_PATTERN}"
           value="{html.escape(typed_back(submitted, "name"))}"
           placeholder="brittany" autocapitalize="off" autocorrect="off">
    <p class="form-hint">Lowercase, no spaces. Just an internal label &mdash; pick anything.</p>
  </div>

  <div class="form-actions">
    <button type="submit" class="btn btn--primary">Continue with Spotify &rarr;</button>
  </div>
  <p class="form-hint">You'll be sent to Spotify to log in once. The token stays on this speaker.</p>
</form>
"""


def _redirect_uri_page_html(
    redirect_uri: str, client_id: str, mode: str,
    csrf_token: str = "", *, status_msg: str = "", back_href: str = "/",
    submitted: Mapping[str, str] | None = None,
) -> bytes:
    """State 2: creds saved, no accounts yet."""
    masked = client_id[:4] + "…" + client_id[-4:] if len(client_id) > 8 else "configured"
    csrf = csrf_field_html(csrf_token)
    body = f"""
<p class="form-hint">Credentials saved (Client ID:
   <span class="credchip">{html.escape(masked)}</span>,
   mode: <strong>{html.escape(mode)}</strong>).
   Two steps left.</p>

{_redirect_uri_section_html(redirect_uri, client_id, mode)}

{_add_account_form_html(csrf_token, submitted)}

<form method="post" action="reset-credentials"
      data-confirm="Clear the saved Client ID? You'll need to paste it again."
      data-confirm-danger="1">
  {csrf}
  <div class="form-actions">
    <button type="submit" class="btn btn--danger">Reset Spotify credentials</button>
  </div>
</form>
"""
    return canonical_page(
        "Almost there — connect Spotify",
        _DISAMBIGUATION_BANNER + body, **_PAGE_ASSETS,
        csrf_token=csrf_token, status_msg=status_msg, back_href=back_href,
    )


def _manual_paste_form_html(csrf_token: str = "", *, hint: str | None = None) -> str:
    """The primary path in manual mode, and the fallback in bounce mode when the
    auto-redirect could not reach the speaker (a phone on cellular)."""
    extra = f'<p class="form-hint">{html.escape(hint)}</p>' if hint else ""
    csrf = csrf_field_html(csrf_token)
    return f"""
<form method="post" action="paste-callback">
  {csrf}
  <div class="field">
    <label for="pasted">Paste the redirect URL Spotify sent you to</label>
    <textarea id="pasted" name="pasted" required
              autocomplete="off" autocapitalize="off" autocorrect="off"
              spellcheck="false"
              placeholder="http://127.0.0.1:8888/callback?code=AQAAA&hellip;&amp;state=&hellip;"></textarea>
    {extra}
  </div>
  <div class="form-actions">
    <button type="submit" class="btn btn--primary">Finish connecting &rarr;</button>
  </div>
</form>
"""


def _manual_prewarn_page_html(
    authorize_url: str, account_name: str, csrf_token: str = "",
) -> bytes:
    """Shown in manual mode in place of the redirect to Spotify, so that the
    "cannot connect" page at the end does not look like a failure."""
    auth_safe = html.escape(authorize_url)
    body = f"""
<p class="form-hint">Adding account <strong>{html.escape(account_name)}</strong>
   in manual mode.</p>

<div class="banner banner--warn">
  <h3>What's going to happen</h3>
  <ol class="steps">
    <li>Tap <strong>Open Spotify Authorization</strong> below.</li>
    <li>Approve on Spotify.</li>
    <li>Your phone will try to load <code>http://127.0.0.1:8888/&hellip;</code>
        and show <strong>"cannot connect"</strong>.
        <strong>That's expected.</strong></li>
    <li>Copy the URL from your browser's address bar &mdash; the whole thing,
        starting with <code>http://127.0.0.1:8888/callback?code=&hellip;</code>.</li>
    <li>Come back to this page and paste it below.</li>
  </ol>
</div>

<p><a class="btn btn--primary" href="{auth_safe}" target="_blank" rel="noopener">Open Spotify Authorization &#8599;</a></p>

{_manual_paste_form_html(csrf_token,
    hint=("Paste the entire URL — the speaker will pick out the code "
          "and state automatically.")
)}

<p><a href=".">&larr; Cancel and go back</a></p>
"""
    return canonical_page(
        f"Connecting {account_name} on Spotify — manual mode",
        _DISAMBIGUATION_BANNER + body, **_PAGE_ASSETS, back_href="/", csrf_token=csrf_token,
    )


def _account_playlists_section_html(
    account: Account, csrf_token: str = "", typed_playlist: str = "",
) -> str:
    csrf = csrf_field_html(csrf_token)
    rows = []
    for uri, name in account.playlists.items():
        # The playlist name is untrusted (it comes from Spotify), so it rides in
        # the escaped data-confirm attribute, never interpolated into JS.
        confirm_msg = html.escape(f"Remove {name}?", quote=True)
        rows.append(f"""
          <li title="{html.escape(uri)}">
            <span class="pl-name">{html.escape(name)}</span>
            <form method="post" action="playlist-remove"
                  data-confirm="{confirm_msg}" data-confirm-danger="1">
              {csrf}
              <input type="hidden" name="account" value="{html.escape(account.name)}">
              <input type="hidden" name="uri" value="{html.escape(uri)}">
              <button class="btn btn--ghost" type="submit"
                      aria-label="Remove playlist">&times;</button>
            </form>
          </li>""")
    list_html = (
        f"<ul class='pl-list'>{''.join(rows)}</ul>" if rows
        else "<p class='pl-empty'>No custom playlists yet.</p>"
    )
    acct = html.escape(account.name)
    return f"""
<div class="pl-section" data-account="{acct}">
  <h3>Custom playlists</h3>
  {list_html}
  <button type="button" class="btn btn--ghost add-playlist-btn"
          data-target="pl-add-{acct}"{" hidden" * bool(typed_playlist)}>+ Add Spotify playlist</button>
  <form method="post" action="playlist-add" class="pl-add" id="pl-add-{acct}"{" hidden" * (not typed_playlist)}>
    {csrf}
    <input type="hidden" name="account" value="{acct}">
    <input type="text" class="pl-input" name="url_or_uri" aria-label="Playlist link"
           value="{html.escape(typed_playlist)}"
           placeholder="https://open.spotify.com/playlist/&hellip; or spotify:playlist:&hellip;"
           autocomplete="off" autocapitalize="off" autocorrect="off" spellcheck="false">
    <button type="submit" class="btn btn--primary pl-submit"{" disabled" * (not typed_playlist)}>Add</button>
    <span class="pl-preview"></span>
  </form>
</div>"""


def _health_badge_html(status: AccountStatus | None) -> str:
    """Per-account badge. The glyphs are deliberate: a long account list scans by
    shape as well as colour."""
    if status is None:
        return ""
    if status.state == ACCOUNT_OK:
        return (
            '<span class="badge badge--ok"'
            ' title="Token is valid">✓ linked</span>'
        )
    if status.state == ACCOUNT_REVOKED:
        return (
            '<span class="badge badge--danger"'
            ' title="Spotify signed this account out. '
            'Click Re-link below.">⚠ signed out</span>'
        )
    if status.state == ACCOUNT_NEEDS_OAUTH:
        return (
            '<span class="badge badge--warn"'
            ' title="No cached token — re-OAuth needed">'
            '○ not linked</span>'
        )
    detail = html.escape(status.detail or "unknown")
    return (
        f'<span class="badge badge--warn" title="{detail}">'
        '? status unknown</span>'
    )


def _relink_notice_html(status: AccountStatus | None, name: str, csrf_token: str = "") -> str:
    """The revoked card's notice. Its button POSTs to /start with the account name
    filled in; the OAuth callback then overwrites the same cache file."""
    if status is None or status.state != ACCOUNT_REVOKED:
        return ""
    safe_name = html.escape(name)
    return f"""
<div class="banner banner--danger">
  <p><strong>Spotify signed {safe_name} out of this speaker.</strong>
     Voice commands targeting this account won't work until you re-link.
     This usually happens after a password change, signing out of all
     devices on Spotify, or a long stretch without using the app.</p>
  <form method="post" action="start">
    {csrf_field_html(csrf_token)}
    <input type="hidden" name="name" value="{safe_name}">
    <button class="btn btn--primary" type="submit">Re-link {safe_name}</button>
  </form>
</div>"""


def _account_card_html(
    account: Account, *, is_default: bool, is_open: bool,
    status: AccountStatus | None = None,
    csrf_token: str = "", typed_playlist: str = "",
) -> str:
    pl_count = len(account.playlists)
    if pl_count == 0:
        count_label = "no custom playlists"
    elif pl_count == 1:
        count_label = "1 custom playlist"
    else:
        count_label = f"{pl_count} custom playlists"
    name = html.escape(account.name)
    badges = []
    if is_default:
        badges.append('<span class="badge badge--ok">default</span>')
    health = _health_badge_html(status)
    if health:
        badges.append(health)
    badge_html = " ".join(badges)
    auto_open = is_open or (status is not None and status.state == ACCOUNT_REVOKED)
    open_attr = " open" if auto_open else ""
    set_default_btn = (
        '<button class="btn btn--default" type="submit" disabled>Default</button>'
        if is_default else
        '<button class="btn btn--default" type="submit">Set default</button>'
    )
    csrf = csrf_field_html(csrf_token)
    remove_confirm = html.escape(f"Remove {account.name}?", quote=True)
    return f"""
<details class="account"{open_attr}>
  <summary>
    <span class="acct-name">{name}</span>
    {badge_html}
    <span class="pl-count">{count_label}</span>
  </summary>
  <div class="account-body">
    {_relink_notice_html(status, name, csrf_token)}
    <div class="account-actions">
      <form method="post" action="default">
        {csrf}
        <input type="hidden" name="name" value="{name}">
        {set_default_btn}
      </form>
      <form method="post" action="remove"
            data-confirm="{remove_confirm}" data-confirm-danger="1">
        {csrf}
        <input type="hidden" name="name" value="{name}">
        <button class="btn btn--danger" type="submit">Remove account</button>
      </form>
    </div>
    {_account_playlists_section_html(account, csrf_token, typed_playlist)}
  </div>
</details>"""


def _claim_speaker_section_html() -> str:
    """One-time setup notice for cold-start voice playback.

    Linking an account here gives the voice daemon a Web API client, but it does
    NOT log librespot in as that user: librespot has its own Spotify Connect auth.
    Until someone authenticates it (by tapping JTS in their Spotify app once, or
    with the claim script), the speaker is invisible to ANY account's
    `sp.devices()` list and cold starts fail with a "device not linked" message.

    librespot's OAuth redirects to a hardcoded loopback address, so the auth has
    to land at the Pi via SSH tunnel, which this page cannot do.
    """
    return """
<details class="info-card">
  <summary><strong>Voice-start playback setup</strong></summary>
  <div>
    <p>For <code>"play X"</code> from silence, librespot also needs to
       be claimed by one Spotify account.</p>
    <ol class="steps">
      <li>Open Spotify on any device on this Wi-Fi, tap the device
          picker, and select <strong>JTS</strong> once.</li>
      <li>Or run <code>bash scripts/claim-librespot.sh</code> from your laptop.</li>
    </ol>
    <p class="form-hint">Only one account can claim librespot at a time.
       Phone-initiated Spotify Connect still works for everyone.</p>
  </div>
</details>"""


def _management_html(
    registry: Registry, redirect_uri: str, client_id: str, mode: str,
    csrf_token: str = "", *, status_msg: str = "",
    health_result: BuildResult | None = None, back_href: str = "/",
    submitted: Mapping[str, str] | None = None,
) -> bytes:
    cards = []
    for a in registry.accounts:
        is_default = a.name == registry.default_name
        typed_playlist = (
            typed_back(submitted, "url_or_uri")
            if typed_back(submitted, "account") == a.name else ""
        )
        is_open = is_default or bool(a.playlists or typed_playlist)
        status = (
            _status_by_name(health_result, a.name)
            if health_result is not None else None
        )
        cards.append(_account_card_html(
            a, is_default=is_default, is_open=is_open, status=status,
            csrf_token=csrf_token, typed_playlist=typed_playlist,
        ))

    csrf = csrf_field_html(csrf_token)
    body = f"""
<p class="form-hint">Linked accounts let JTS route voice playback and
   account-specific Spotify requests.</p>

<div class="info-card">
  <p class="form-hint"><strong>Voice tools.</strong> Manage Spotify tool prompts
     and enablement in <a href="/assistant/tools/pack/spotify/">Tools</a>.</p>
</div>

<h2>Accounts</h2>
<p class="form-hint">Open an account to change the default, remove it,
   or add hidden Spotify playlists by URL.</p>
{''.join(cards)}

{_add_account_form_html(csrf_token, submitted)}

{_claim_speaker_section_html()}

<details class="info-card">
  <summary><strong>Spotify app settings (redirect URI, OAuth mode, reset credentials)</strong></summary>
  <div>
    <p>Currently using <strong>{html.escape(mode)}</strong> mode.
       To switch, reset credentials and choose the other mode when re-pasting
       your Client ID.</p>
    {_redirect_uri_section_html(redirect_uri, client_id, mode)}

    <h3>If a phone can't reach the speaker after authorizing</h3>
    <p>This happens on cellular or a different Wi-Fi. Paste the URL from
       the GitHub Pages bounce-page fallback (or from the address bar in
       manual mode) here:</p>
    {_manual_paste_form_html(csrf_token)}

    <form method="post" action="reset-credentials"
          data-confirm="Clear the saved Client ID? Existing OAuthed accounts will keep working until their tokens expire."
          data-confirm-danger="1">
      {csrf}
      <div class="form-actions">
        <button type="submit" class="btn btn--danger">Reset Spotify credentials</button>
      </div>
    </form>
  </div>
</details>
"""
    return canonical_page(
        "Spotify accounts",
        _DISAMBIGUATION_BANNER + body, **_PAGE_ASSETS,
        csrf_token=csrf_token, status_msg=status_msg, back_href=back_href,
    )


_SHARE_PAGE_TIMEOUT_SEC = 5.0
_OG_TITLE_RE = re.compile(r'<meta property="og:title" content="([^"]+)"')


def _fetch_playlist_name_via_share_page(playlist_id: str) -> str | None:
    """Last-resort name lookup: `og:title` from the public open.spotify.com share
    page, for algorithmic personalised playlists, where the Web API answers 404."""
    import urllib.error
    import urllib.request
    url = f"https://open.spotify.com/playlist/{playlist_id}"
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=_SHARE_PAGE_TIMEOUT_SEC) as r:
            body = r.read(50_000).decode("utf-8", errors="replace")
    except (urllib.error.URLError, OSError, TimeoutError) as e:
        logger.info("share-page fetch failed for %s: %s", playlist_id, e)
        return None
    m = _OG_TITLE_RE.search(body)
    if not m:
        return None
    name = m.group(1).strip()
    return name or None


def _resolve_playlist_name(sp, uri: str) -> str | None:
    pid = playlist_id_from_uri(uri)
    if not pid:
        return None
    try:
        info = sp.playlist(pid, fields="name")
    except Exception as e:  # noqa: BLE001
        http_status = getattr(e, "http_status", None)
        if http_status == 404:
            logger.info(
                "Web API 404 for %s — algorithmic playlist suspected, "
                "falling back to share-page scrape", uri,
            )
            return _fetch_playlist_name_via_share_page(pid)
        raise
    name = ((info or {}).get("name") or "").strip()
    return name or None


# A page refresh must not slam Spotify's auth endpoint: build_clients hits
# /api/token once for each account.
_HEALTH_CACHE_TTL_SEC = 60.0
_health_cache: dict[str, Any] = {"at": 0.0, "result": None}


def _invalidate_health_cache() -> None:
    """Call after any mutation that could change a token's validity."""
    _health_cache["at"] = 0.0
    _health_cache["result"] = None


def _probe_all_health(cfg: dict[str, Any]) -> BuildResult:
    client_id, mode = _creds(cfg)
    if not client_id:
        return BuildResult(clients={}, statuses=[])
    now = time.monotonic()
    cached = _health_cache.get("result")
    if cached is not None and (now - _health_cache["at"]) < _HEALTH_CACHE_TTL_SEC:
        return cached
    try:
        registry = Registry.load(cfg["registry_path"])
        result = build_clients(
            registry,
            client_id=client_id,
            redirect_uri=_redirect_uri_for_mode(mode, cfg),
        )
    except Exception as e:  # noqa: BLE001
        logger.warning("health probe build_clients failed: %s", e)
        result = BuildResult(clients={}, statuses=[])
    _health_cache["at"] = now
    _health_cache["result"] = result
    return result


def _status_by_name(result: BuildResult, name: str) -> AccountStatus | None:
    for s in result.statuses:
        if s.name == name:
            return s
    return None


def _spotify_client_for_account(cfg: dict[str, Any], account_name: str):
    """None if creds are unset, the account is unknown, or the cached token is
    missing/unusable."""
    if not _creds(cfg)[0]:
        return None
    registry = Registry.load(cfg["registry_path"])
    account = registry.get(account_name)
    if account is None or not account.cache_path:
        return None
    try:
        import spotipy
    except ImportError:
        logger.warning("spotipy not installed; playlist preview unavailable")
        return None
    try:
        auth = _pkce_flow(cfg, account.cache_path)
        if not auth.get_cached_token():
            return None
        return spotipy.Spotify(auth_manager=auth)
    except Exception as e:  # noqa: BLE001
        logger.warning("could not build spotify client for %s: %s", account_name, e)
        return None


def _parse_callback_url(pasted: str) -> tuple[str, str] | None:
    """`code` and `state` from a pasted full URL, its query string, or just
    `code=…&state=…`; None if either is missing."""
    head, sep, tail = pasted.strip().partition("?")
    parts = urllib.parse.parse_qs((tail if sep else head).partition("#")[0])
    code = (parts.get("code") or [""])[0]
    state = (parts.get("state") or [""])[0]
    if not code or not state:
        return None
    return code, state


def _pkce_flow(cfg: dict[str, Any], cache_path: str, *, state: str | None = None) -> Any:
    from spotipy.oauth2 import SpotifyPKCE
    client_id, mode = _creds(cfg)
    return SpotifyPKCE(
        client_id=client_id,
        redirect_uri=_redirect_uri_for_mode(mode, cfg),
        scope=SPOTIFY_SCOPE,
        cache_handler=build_cache_handler(cache_path),
        state=state,
        open_browser=False,
    )


def _render_index(
    cfg: dict[str, Any], csrf_token: str = "", **page: Any,
) -> bytes:
    """The page for the state the speaker is in. `page` is what each state's
    renderer takes: `status_msg`, `back_href`, `submitted`."""
    client_id, mode = _creds(cfg)
    if not client_id:
        return _setup_wizard_html(csrf_token, **page)
    registry = Registry.load(cfg["registry_path"])
    redirect_uri = _redirect_uri_for_mode(mode, cfg)
    if not registry.accounts:
        return _redirect_uri_page_html(
            redirect_uri, client_id, mode, csrf_token, **page,
        )
    return _management_html(
        registry, redirect_uri, client_id, mode, csrf_token,
        health_result=_probe_all_health(cfg), **page,
    )


def _get_index(cfg: dict[str, Any], handler: BaseHTTPRequestHandler) -> None:
    ctx = begin_request(handler)
    send_html_response(handler, _render_index(
        cfg, ctx["csrf_token"], status_msg=ctx["flash"],
        back_href=return_to_href(handler.path),
    ))


def _handle_setup_credentials(
    cfg: dict[str, Any], handler: BaseHTTPRequestHandler, form: dict[str, str],
) -> Flash:
    client_id = form.get("client_id", "").strip()
    mode = form.get("mode", "").strip() or "bounce"
    page = functools.partial(_render_index, cfg, submitted=form)
    if mode not in OAUTH_MODES:
        raise Refused("Invalid OAuth mode.", render=page)
    if not client_id:
        raise Refused("Client ID is required.", render=page)
    if not _CLIENT_ID_RE.fullmatch(client_id):
        raise Refused(
            "Client ID should be 32 lowercase hex characters."
            " Double-check the value from Spotify.",
            render=page,
        )
    with saving("Could not save credentials", render=page):
        _write_creds_file(client_id, mode, path=cfg["creds_path"])
    # The cached verdicts were computed against the old client_id.
    _invalidate_health_cache()
    outcome = _restart_spotify_consumers()
    # No client_id/account in the line.
    log_event(logger, "spotify.credentials", client=handler.address_string())
    return Flash(
        "Credentials saved. Now add the redirect URL to your Spotify app.",
        restart=outcome,
    )


def _handle_reset_credentials(
    cfg: dict[str, Any], handler: BaseHTTPRequestHandler, _form: dict[str, str],
) -> Flash:
    with saving("Could not clear credentials"):
        delete_env_file(cfg["creds_path"])
    _invalidate_health_cache()
    outcome = _restart_spotify_consumers()
    log_event(logger, "spotify.reset", client=handler.address_string())
    return Flash("Credentials cleared.", restart=outcome)


def _handle_start(
    cfg: dict[str, Any], handler: BaseHTTPRequestHandler, form: dict[str, str],
) -> Flash | None:
    page = functools.partial(_render_index, cfg, submitted=form)
    client_id, mode = _creds(cfg)
    if not client_id:
        raise Refused("Set up Spotify credentials first.", render=page)
    name = form.get("name", "").strip()
    if not valid_account_name(name):
        raise Refused("Invalid name (letters/digits/_- only)", render=page)

    nonce = new_nonce()
    auth = _pkce_flow(cfg, default_cache_path_for(name), state=nonce)
    authorize_url = auth.get_authorize_url()
    _PENDING_FLOWS.add(nonce, (name, auth.code_verifier, auth.code_challenge))

    if mode == "manual":
        # Without the pre-warn the user sees "cannot connect" at the end and
        # assumes something broke.
        send_html_response(handler, _manual_prewarn_page_html(
            authorize_url, name, begin_request(handler)["csrf_token"],
        ))
        return None

    return Flash(to=authorize_url)


def _get_oauth_callback(cfg: dict[str, Any], handler: BaseHTTPRequestHandler) -> Flash:
    """Bounce mode: the GitHub Pages redirect lands here. Protected by the OAuth
    `state` nonce, not by CSRF; the table's own read guard allows the
    redirect-follow navigation."""
    qs = urllib.parse.parse_qs(urllib.parse.urlparse(handler.path).query)
    code = (qs.get("code") or [""])[0]
    state = (qs.get("state") or [""])[0]
    err = (qs.get("error") or [""])[0]
    if err:
        raise Refused(failure_text("Spotify returned error", err))
    if not (code and state):
        raise Refused("Missing code or state from Spotify")
    return _exchange_and_finish(cfg, handler, code, state)


def _handle_paste_callback(
    cfg: dict[str, Any], handler: BaseHTTPRequestHandler, form: dict[str, str],
) -> Flash:
    """The user pasted a callback URL or its query string. No refusal puts it back:
    the code in it is a credential."""
    pasted = form.get("pasted", "").strip()
    if not pasted:
        raise Refused("Paste the full URL including code and state.")
    parsed = _parse_callback_url(pasted)
    if parsed is None:
        raise Refused(
            "Could not find code and state in the pasted URL."
            " Make sure you copied the whole thing.",
        )
    code, state = parsed
    return _exchange_and_finish(cfg, handler, code, state)


def _exchange_and_finish(
    cfg: dict[str, Any], handler: BaseHTTPRequestHandler, code: str, state: str,
) -> Flash:
    if not _creds(cfg)[0]:
        raise Refused("Credentials were cleared mid-flow. Start over.")
    entry = _PENDING_FLOWS.consume(state)
    if entry is None:
        raise Refused(
            "That authorization expired or wasn't started from"
            " this speaker. Start over.",
        )
    account_name, verifier, challenge = entry
    try:
        _exchange_code(cfg, account_name, code, verifier, challenge)
    except Exception as e:  # noqa: BLE001
        logger.warning(
            "oauth exchange failed: %s", redact_secrets(str(e))
        )
        raise Refused(failure_text("Auth exchange failed", e)) from e
    _invalidate_health_cache()
    outcome = _restart_spotify_consumers()
    # No account name in the line — a household-member label is mild PII
    # and the journal gets bundled/shared for debugging.
    log_event(logger, "spotify.link", client=handler.address_string())
    return Flash(f"Linked {account_name} successfully.", restart=outcome)


def _exchange_code(
    cfg: dict[str, Any], account_name: str, code: str,
    verifier: str, challenge: str,
) -> None:
    """Save the token, then the account that points to it. A sign-in that fails
    adds no account and leaves a stored one as it was."""
    stored = Registry.load(cfg["registry_path"]).get(account_name)
    stored_path = stored.cache_path if stored else ""
    cache_path = stored_path or default_cache_path_for(account_name)
    auth = _pkce_flow(cfg, cache_path)
    # Both halves: see `_PENDING_FLOWS`.
    auth.code_verifier = verifier
    auth.code_challenge = challenge
    auth.get_access_token(code, check_cache=False)
    if stored_path:
        return
    registry = Registry.load(cfg["registry_path"])
    registry.add_or_update(Account(name=account_name, cache_path=cache_path))
    try:
        registry.save()
    except OSError:
        # No page can remove a token that no account points to.
        delete_env_file(cache_path)
        raise


def _handle_remove(
    cfg: dict[str, Any], handler: BaseHTTPRequestHandler, form: dict[str, str],
) -> Flash:
    name = form.get("name", "")
    registry = Registry.load(cfg["registry_path"])
    removed = registry.remove(name)
    if removed is None:
        raise Refused("Account not found")
    # Not `saving()`: its log would quote the path, which holds the account name.
    try:
        delete_env_file(removed.cache_path)
    except OSError as e:
        raise Refused(failure_text(f"Could not remove {name}", e)) from e
    with saving():
        registry.save()
    _invalidate_health_cache()
    outcome = _restart_spotify_consumers()
    log_event(logger, "spotify.unlink", client=handler.address_string())
    return Flash(f"Removed {name}.", restart=outcome)


def _handle_default(
    cfg: dict[str, Any], handler: BaseHTTPRequestHandler, form: dict[str, str],
) -> Flash:
    name = form.get("name", "")
    registry = Registry.load(cfg["registry_path"])
    if not registry.set_default(name):
        raise Refused("Account not found")
    with saving():
        registry.save()
    outcome = _restart_spotify_consumers()
    log_event(logger, "spotify.default", client=handler.address_string())
    return Flash(f"Default set to {name}.", restart=outcome)


def _get_playlist_preview(
    cfg: dict[str, Any], handler: BaseHTTPRequestHandler,
) -> dict[str, str]:
    qs = urllib.parse.parse_qs(urllib.parse.urlparse(handler.path).query)
    account_name = (qs.get("account") or [""])[0]
    raw = (qs.get("url") or [""])[0]
    uri = parse_playlist_uri(raw)
    if not uri:
        return {"error": "Not a Spotify playlist URL or URI."}
    sp = _spotify_client_for_account(cfg, account_name)
    if sp is None:
        return {"error": f"Account '{account_name}' not found or not signed in."}
    try:
        name = _resolve_playlist_name(sp, uri)
    except Exception as e:  # noqa: BLE001
        logger.info("playlist preview failed for %s: %s", uri, e)
        return {"error": "Spotify couldn't find that playlist."}
    if not name:
        return {"error": "Couldn't find that playlist's name."}
    return {"uri": uri, "name": name}


def _handle_playlist_add(
    cfg: dict[str, Any], handler: BaseHTTPRequestHandler, form: dict[str, str],
) -> Flash:
    account_name = form.get("account", "").strip()
    raw = form.get("url_or_uri", "").strip()
    page = functools.partial(_render_index, cfg, submitted=form)
    uri = parse_playlist_uri(raw)
    if not uri:
        raise Refused("Not a Spotify playlist URL or URI", render=page)
    sp = _spotify_client_for_account(cfg, account_name)
    if sp is None:
        raise Refused(
            f"Account {account_name} not found or not signed in", render=page,
        )
    try:
        name = _resolve_playlist_name(sp, uri)
    except Exception as e:  # noqa: BLE001
        logger.info("playlist add lookup failed for %s: %s", uri, e)
        raise Refused("Spotify couldn't find that playlist", render=page) from e
    if not name:
        raise Refused("Couldn't find that playlist's name", render=page)
    registry = Registry.load(cfg["registry_path"])
    if not registry.add_playlist(account_name, uri, name):
        raise Refused("Account not found", render=page)
    with saving(render=page):
        registry.save()
    return Flash(f"Added {name} to {account_name}.", restart=restart_voice_daemon().outcome)


def _handle_playlist_remove(
    cfg: dict[str, Any], handler: BaseHTTPRequestHandler, form: dict[str, str],
) -> Flash:
    account_name = form.get("account", "").strip()
    uri = form.get("uri", "").strip()
    if not (account_name and uri):
        raise Refused("Missing account or uri")
    registry = Registry.load(cfg["registry_path"])
    if not registry.remove_playlist(account_name, uri):
        raise Refused("Playlist not found")
    with saving():
        registry.save()
    return Flash(
        f"Removed playlist from {account_name}.", restart=restart_voice_daemon().outcome,
    )


def _make_handler(overrides: Mapping[str, Any] | None = None) -> type[WizardHandler]:
    """Tests move the paths through `overrides`."""
    cfg = {
        "creds_path": SPOTIFY_CREDENTIALS_ENV_PATH,
        "registry_path": registry_path(),
        "bounce_redirect_uri": resolved_spotify_redirect_uri(),
        "manual_redirect_uri": DEFAULT_MANUAL_REDIRECT_URI,
        **(overrides or {}),
    }
    _GET_ROUTES: RouteTable = {
        "/": functools.partial(_get_index, cfg),
        "/playlist-preview": functools.partial(_get_playlist_preview, cfg),
        "/oauth-callback": flash_refusals(functools.partial(_get_oauth_callback, cfg)),
    }
    _POST_ROUTES = {
        "/setup-credentials": form_guarded(functools.partial(_handle_setup_credentials, cfg)),
        "/reset-credentials": form_guarded(functools.partial(_handle_reset_credentials, cfg)),
        "/start": form_guarded(functools.partial(_handle_start, cfg)),
        "/paste-callback": form_guarded(functools.partial(_handle_paste_callback, cfg)),
        "/remove": form_guarded(functools.partial(_handle_remove, cfg)),
        "/default": form_guarded(functools.partial(_handle_default, cfg)),
        "/playlist-add": form_guarded(functools.partial(_handle_playlist_add, cfg)),
        "/playlist-remove": form_guarded(functools.partial(_handle_playlist_remove, cfg)),
    }

    class Handler(WizardHandler):
        get_routes = _GET_ROUTES
        post_routes = _POST_ROUTES
        post_guard = "per-body"

    return Handler
