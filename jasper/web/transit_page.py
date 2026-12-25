# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Page rendering for the /assistant/transit/ wizard."""
from __future__ import annotations

import html
import logging
import os
from collections.abc import Iterable
from concurrent.futures import ThreadPoolExecutor

from jasper.tools import google_routes
from jasper.tools import location_state
from ..transit import citibike
from ..transit._mta_stations import stations_by_id
from ..transit.base import Stop, TransitError, TransitProvider
from ..transit.registry import covering
from ..transit.bus import parse_bus_stops
from jasper.platform.env_load import BASE_ENV_PATH, TRANSIT_ENV_PATH, parse_bool_value, GOOGLE_ROUTES_ENV_PATH
from jasper.platform.secret_redaction import redact_secrets
from ._common import csrf_field_html, mask_secret, value_for_env as _value_for
from .chrome import canonical_banner, canonical_header, canonical_page

logger = logging.getLogger(__name__)


# Owned by ..google_routes; transit_setup.py imports these from here.
TRAVEL_DEFAULT_MODE_ENV = google_routes.TRAVEL_DEFAULT_MODE_ENV
GOOGLE_ROUTES_API_KEY_ENV = google_routes.GOOGLE_ROUTES_API_KEY_ENV

# The weather page owns the home location; the transit page links there.
HOME_LOCATION_HREF = "/assistant/weather/?return_to=/assistant/transit/"


# Max distance (mi) to a nearest stop before we consider the provider
# uncovered. NYC bbox includes some areas (e.g., Sandy Hook NJ tip)
# that are technically in the rectangle but where the nearest subway
# is 10+ mi away — treat those as no-coverage to spare the user a
# misleading card.
MAX_NEAREST_STOP_MILES = 5.0

Coords = tuple[float, float]

# A picked row posts `<prefix><id>=<label>`, one name per row, because
# `read_form` keeps a single value per name.
BUS_PICK = "nyc_bus_stop:"
CITIBIKE_PICK = "citibike_station:"


def _bus_key_source(state: dict[str, str]) -> str:
    """Return where the bus key lives: 'state' / 'env' / 'none'.

    'state' = persisted in /var/lib/jasper/transit.env (the wizard's
              owned file).
    'env'   = visible in os.environ from a unit EnvironmentFile.
    'none'  = not set anywhere.

    Drives the locked / soft-unlocked / unlocked card states."""
    if state.get("JASPER_MTA_BUSTIME_KEY", "").strip():
        return "state"
    if os.environ.get("JASPER_MTA_BUSTIME_KEY", "").strip():
        return "env"
    return "none"


def _routes_key_source(routes_state: dict[str, str]) -> str:
    """Return where the wizard-owned Google Routes key lives."""
    if routes_state.get(GOOGLE_ROUTES_API_KEY_ENV, "").strip():
        return "state"
    return "none"


def _routes_key_value(routes_state: dict[str, str]) -> str:
    return routes_state.get(GOOGLE_ROUTES_API_KEY_ENV, "").strip()


def _badge_html(configured: bool) -> str:
    """A canonical status badge for a provider card's header."""
    if configured:
        return '<span class="badge badge--ok">configured</span>'
    return '<span class="badge badge--idle">not configured</span>'



# ----------------------------------------------------------------------
# Page rendering.
# ----------------------------------------------------------------------


# Page-specific CSS for the picker rows, cluster headings, locked-bus card,
# home location panel, and no-coverage card lives in the static stylesheet
# served from /assets/ (cache-busted by build SHA via canonical_page). Shared
# primitives (cards, fields, buttons, badges, banner, toggle) come from
# app.css.
TRANSIT_CSS_HREF = "/assets/transit/transit.css"


def wrap_transit_page(
    title: str,
    body_main: str,
    *,
    status_msg: str = "",
    back_href: str = "/assistant/",
) -> bytes:
    """Assemble the canonical document shell around the page's <main> content.

    ``body_main`` is the inner HTML of ``<main class="page">`` (everything
    below the sticky header and the flash banner). This helper prepends the
    canonical header + banner, wraps the content in ``<main>``, appends the
    page's ES module, and hands the lot to ``canonical_page`` so the shared
    stylesheet, CSRF meta tag, and icon sprite are emitted once."""
    body = (
        canonical_header(title, back_href=back_href)
        + '\n<main class="page">\n'
        + canonical_banner(status_msg)
        + body_main
        + '\n</main>\n'
        + '<script type="module" src="/assets/transit/js/main.js"></script>'
    )
    # csrf_token is woven into the forms via csrf_field_html already; the meta
    # tag is unused by this page's module (it posts via real forms, not fetch)
    # but canonical_page only emits it when a token is passed, so pass "" and
    # rely on the hidden form fields for CSRF. Page CSS rides as a real,
    # lintable static file (page_css_href), the preferred canonical form.
    return canonical_page(
        title, body, page_css_href=TRANSIT_CSS_HREF,
    )


def _home_section_html(home: location_state.SavedLocation | None) -> str:
    if home is not None:
        return f"""
<p class="eyebrow">Where you are</p>
<div class="address-result">
  <div class="label">
    <strong>{html.escape(home.display_name) or "(saved location)"}</strong>
    <span class="coords">{home.lat:.3f}, {home.lon:.3f} (~110&nbsp;m precision)</span>
  </div>
  <a class="btn btn--ghost" href="{HOME_LOCATION_HREF}">Change…</a>
</div>"""

    return f"""
<p class="eyebrow">Where you are</p>
<p class="form-hint">Set your home location on the Weather page to find nearby transit stops.</p>
<div class="form-actions">
  <a class="btn btn--primary" href="{HOME_LOCATION_HREF}">Set home location</a>
</div>"""


def _pick_row_html(
    kind: str, field: str, value: str,
    *, name: str, metas: Iterable[str], checked: bool, nested: bool = False,
) -> str:
    """One tappable radio or checkbox row of the save form. `metas` is markup."""
    cls = "stop-row" + " stop-row--nested" * nested + " active" * checked
    return f"""
<label class="{cls}">
  <input type="{kind}" name="{html.escape(field)}" value="{html.escape(value)}" form="save-form"{" checked" * checked}>
  <span class="name">{html.escape(name)}</span>
  {"".join(f'<span class="meta">{meta}</span>' for meta in metas)}
</label>"""


def _saved_rows_html(prefix: str, picks: Iterable[tuple[str, str]]) -> str:
    """Checked rows for the saved picks no fetched row stands for: a pick
    without a row is a pick the next save drops."""
    return "".join(
        _pick_row_html(
            "checkbox", prefix + pick_id, label,
            name=label or pick_id, metas=("saved",), checked=True,
        )
        for pick_id, label in picks
    )


def _subway_card_html(
    provider: TransitProvider, state: dict[str, str], coords: Coords,
) -> str:
    stops = provider.find_stops_near(*coords, count=5)
    if stops and stops[0].distance_mi > MAX_NEAREST_STOP_MILES:
        stops = []
    active_stop = _value_for(state, "JASPER_SUBWAY_STATION_ID")
    if not (stops or active_stop):
        return f"""
<section class="info-card provider-card">
  <div class="provider-card__head">
    <h2 class="provider-card__title">{html.escape(provider.label)}</h2>
    <span class="badge badge--idle">no stations nearby</span>
  </div>
  <p class="provider-card__blurb">Nearest station is more than {MAX_NEAREST_STOP_MILES:.0f}&nbsp;mi away.</p>
</section>"""

    # Default-direction is unset in env when the user picked "both"
    # (or hasn't configured yet). Render "both" selected for that
    # case so a submit-without-touch round-trips to the same empty
    # value — selecting "uptown" by default would silently mutate
    # unconfigured state into "uptown" on the next save.
    active_dir = _value_for(state, "JASPER_SUBWAY_DEFAULT_DIRECTION").lower()
    if active_dir not in ("uptown", "downtown"):
        active_dir = "both"

    badge = _badge_html(bool(active_stop))
    rows_html = "".join(
        _pick_row_html(
            "radio", "nyc_subway_stop", s.stop_id, name=s.display_name,
            metas=(f"{s.distance_mi:.2f}&nbsp;mi",), checked=s.stop_id == active_stop,
        )
        for s in stops
    )
    if active_stop and active_stop not in {s.stop_id for s in stops}:
        station = stations_by_id().get(active_stop)
        rows_html += _pick_row_html(
            "radio", "nyc_subway_stop", active_stop,
            name=station.name if station else active_stop, metas=("saved",), checked=True,
        )
    dir_options = [
        ("uptown", "Uptown (Manhattan-bound at most stations)"),
        ("downtown", "Downtown (Coney/Brooklyn-bound at most stations)"),
        ("both", "Both directions"),
    ]
    dir_html = "".join(
        f'<option value="{html.escape(v)}"'
        + (' selected' if v == active_dir else '')
        + f'>{html.escape(label)}</option>'
        for v, label in dir_options
    )
    return f"""
<section class="info-card provider-card">
  <div class="provider-card__head">
    <h2 class="provider-card__title">{html.escape(provider.label)}</h2>
    {badge}
  </div>
  <p class="provider-card__blurb">Pick the station closest to home. &ldquo;Next train&rdquo; questions return every line that stops here, including trains rerouted from other lines during service changes.</p>
  {rows_html}

  <div class="field">
    <label for="nyc_subway_direction">Default direction</label>
    <select id="nyc_subway_direction" name="nyc_subway_direction" form="save-form">
      {dir_html}
    </select>
    <p class="form-hint">Used when the voice query doesn't name a direction. Pick &ldquo;Both&rdquo; if you want every train in either direction by default; the voice tool still honors a specific direction on request.</p>
  </div>
</section>"""


def _bus_card_html(
    provider: TransitProvider, state: dict[str, str], coords: Coords,
) -> str:
    key_source = _bus_key_source(state)

    if key_source == "none":
        # Locked state: ONLY a register link + key input. Everything
        # else is intentionally hidden — there's nothing useful for
        # the user to do until they have a key.
        register_url = provider.credentials[0].help_url
        return f"""
<section class="info-card provider-card">
  <div class="provider-card__head">
    <h2 class="provider-card__title">{html.escape(provider.label)}</h2>
    <span class="badge badge--warn">needs an API key</span>
  </div>
  <div class="locked-card">
    <p>🔑 <strong>MTA BusTime needs a free API key</strong></p>
    <p>The endpoint that finds nearby bus stops requires a key. It's free, no payment info — but takes about 30 minutes to approve after you request one.</p>
    <p>
      <a class="btn btn--primary" href="{html.escape(register_url)}" target="_blank" rel="noopener">Get a free API key ↗</a>
    </p>
  </div>
  <div class="field">
    <label for="nyc_bus_key">{html.escape(provider.credentials[0].label)}</label>
    <input id="nyc_bus_key" name="nyc_bus_key" type="password"
           form="save-form"
           autocomplete="off" autocapitalize="off"
           autocorrect="off" spellcheck="false"
           placeholder="{html.escape(provider.credentials[0].placeholder)}">
    <p class="form-hint">Paste your key here, then save. We'll validate it against MTA, then show nearby stops on the next page.</p>
  </div>
</section>"""

    # A key in either the wizard state or the process environment unlocks
    # the card; the `env` source adds a yellow banner explaining
    # where the value lives.
    credentials = {"JASPER_MTA_BUSTIME_KEY": _value_for(state, "JASPER_MTA_BUSTIME_KEY")}
    error: str | None = None
    stops: list[Stop] = []
    try:
        stops = provider.find_stops_near(*coords, credentials=credentials, count=8)
    except TransitError as e:
        error = str(e)
    except Exception as e:  # noqa: BLE001
        # An httpx error repr carries the full URL with ?key=<BusTime key>;
        # scrub before it reaches the log OR the html.escape()-d error
        # banner served on the household LAN.
        safe = redact_secrets(repr(e))
        logger.warning("bus stops fetch raised: %s", safe)
        error = f"unexpected error: {safe}"

    # SIRI-probe each candidate stop in parallel to enumerate the
    # routes ACTUALLY dispatching there. OBA's static `routes` field
    # lags real-world dispatch (the B70-at-7 Av/42 St case); SIRI is
    # ground truth. Fan out across stops to keep the render under the
    # nginx read timeout.
    siri_routes_by_stop: dict[str, tuple[str, ...]] = {}
    if stops and hasattr(provider, "enumerate_live_routes"):
        def _probe(stop_id: str) -> tuple[str, tuple[str, ...]]:
            try:
                return stop_id, provider.enumerate_live_routes(
                    stop_id, credentials=credentials,
                )
            except Exception as e:  # noqa: BLE001
                logger.info("SIRI probe failed: %s", redact_secrets(repr(e)))
                return stop_id, ()
        with ThreadPoolExecutor(max_workers=len(stops)) as pool:
            for sid, routes in pool.map(_probe, [s.stop_id for s in stops]):
                siri_routes_by_stop[sid] = routes

    # Keyed by bare id: a saved stop may lack the MTA_ prefix a fetched one has.
    saved_picks = {
        sid.removeprefix("MTA_"): (sid, label)
        for sid, label in parse_bus_stops(_value_for(state, "JASPER_BUS_STOPS"))
    }

    badge = _badge_html(bool(saved_picks))

    error_html = ""
    if error:
        error_html = (
            f'<div class="banner banner--danger" role="status">Couldn\'t fetch '
            f'bus stops: {html.escape(error)}. Your saved configuration is '
            f'unchanged; try again later or use the Advanced section to enter a '
            f'stop ID manually.</div>'
        )
    elif not stops:
        error_html = (
            '<div class="banner banner--info" role="status">No bus stops within '
            '~1&nbsp;km of your coordinates.</div>'
        )

    external_notice_html = ""
    if key_source == "env":
        external_notice_html = (
            '<div class="banner banner--info" role="status">'
            'Detected an MTA BusTime API key in '
            f'<code>{html.escape(BASE_ENV_PATH)}</code> (set outside the wizard). '
            'The daemon is using it already; a key you save here replaces it.</div>'
        )

    # Masked-key readout — same shape as voice_setup.py shows for OAuth
    # secrets. Sourced from `_value_for` so it works whether the key
    # lives in state or in env. Empty string → render nothing.
    saved_key = _value_for(state, "JASPER_MTA_BUSTIME_KEY")
    masked = mask_secret(saved_key.strip())
    key_source_label = {
        "state": TRANSIT_ENV_PATH,
        "env": f"{BASE_ENV_PATH} (external)",
    }.get(key_source, "")
    masked_key_html = (
        f'<p class="saved-key">Saved key: '
        f'<code>{html.escape(masked)}</code> '
        f'({html.escape(key_source_label)})</p>'
        if masked else ""
    )

    # Cluster stops by their MTA `name` field — both eastbound and
    # westbound at one intersection share that string. Inside each
    # cluster, list each direction separately so the user can pick
    # one, the other, or both. Preserve outer ordering (closest-first)
    # by using a dict (insertion-ordered) keyed on name.
    clusters: dict[str, list[Stop]] = {}
    for s in stops:
        key = s.name or s.display_name
        clusters.setdefault(key, []).append(s)

    rows_html = ""
    if clusters:
        cluster_html: list[str] = []
        for name, group in clusters.items():
            # Routes shown for the cluster header are the union of
            # SIRI-enumerated routes across its stops, or the OBA
            # `lines` fallback when SIRI was silent.
            cluster_routes_set: set[str] = set()
            for s in group:
                live = siri_routes_by_stop.get(s.stop_id, ())
                cluster_routes_set.update(live or s.lines)
            cluster_routes = sorted(cluster_routes_set)

            heading_routes = (
                f'<span class="meta">{html.escape("/".join(cluster_routes))}</span>'
                if cluster_routes else ""
            )
            heading = f"""
<div class="cluster-heading">
  <strong>{html.escape(name)}</strong>
  {heading_routes}
</div>"""

            direction_rows: list[str] = []
            for s in group:
                # Per-stop routes (SIRI ∪ OBA). When SIRI returned
                # nothing for this stop, fall through to whatever
                # OBA said (better than blank for off-peak stops).
                live = siri_routes_by_stop.get(s.stop_id, ())
                routes_here = live or s.lines
                dir_label = s.direction_hint or "—"
                metas = [f"{s.distance_mi:.2f}&nbsp;mi"]
                if routes_here:
                    metas.insert(0, html.escape("/".join(routes_here)))
                direction_rows.append(_pick_row_html(
                    "checkbox", BUS_PICK + s.stop_id, f"{name} {dir_label}",
                    name=dir_label, metas=metas, nested=True,
                    checked=s.stop_id.removeprefix("MTA_") in saved_picks,
                ))
            cluster_html.append(
                heading + "\n" + "\n".join(direction_rows),
            )
        rows_html = "\n".join(cluster_html)

    fetched = {s.stop_id.removeprefix("MTA_") for s in stops}
    rows_html += _saved_rows_html(
        BUS_PICK, [pick for bare, pick in saved_picks.items() if bare not in fetched],
    )

    return f"""
<section class="info-card provider-card">
  <div class="provider-card__head">
    <h2 class="provider-card__title">{html.escape(provider.label)}</h2>
    {badge}
  </div>
  <p class="provider-card__blurb">Pick every bus stop near home you want included in &ldquo;next bus&rdquo; answers. Both directions at an intersection? Check both — the voice answer names each stop so you'll hear which is which.</p>
  {external_notice_html}
  {error_html}
  {rows_html}

  <details class="replace-key">
    <summary>Replace API key</summary>
    {masked_key_html}
    <div class="field">
      <label for="nyc_bus_key">{html.escape(provider.credentials[0].label)}</label>
      <input id="nyc_bus_key" name="nyc_bus_key" type="password"
             form="save-form"
             autocomplete="off" autocapitalize="off"
             autocorrect="off" spellcheck="false"
             placeholder="paste a new key to replace, or leave blank to keep">
    </div>
  </details>
</section>"""


def _citibike_card_html(
    provider: TransitProvider, state: dict[str, str], coords: Coords,
) -> str:
    """Citi Bike picker card.

    Keyless (GBFS is public), so unlike the bus card there's no
    locked state — once we have coords, render the household-wide
    e-bike-only toggle on top and the nearest stations underneath.
    Each station row shows a live snapshot (classic / ebikes / docks)
    so the user can pick informed; the voice tool re-fetches at
    every query so the snapshot is informational only."""
    error: str | None = None
    stops: list[Stop] = []
    try:
        stops = provider.find_stops_near(*coords, count=10)
    except TransitError as e:
        error = str(e)
    except Exception as e:  # noqa: BLE001
        # Citi Bike is keyless (no live secret), but mirror the bus path's
        # scrub discipline so an error repr with any URL is masked
        # consistently in the log and the LAN-served error banner.
        safe = redact_secrets(repr(e))
        logger.warning("citibike stops fetch raised: %s", safe)
        error = f"unexpected error: {safe}"

    saved_picks = citibike.parse_saved_stations(_value_for(state, "JASPER_CITIBIKE_STATIONS"))
    saved_ids = {sid for sid, _ in saved_picks}
    ebike_only = parse_bool_value(
        _value_for(state, "JASPER_CITIBIKE_EBIKE_ONLY", ""),
    ) is True

    badge = _badge_html(bool(saved_picks))

    error_html = ""
    if error:
        error_html = (
            f'<div class="banner banner--danger" role="status">Couldn\'t fetch '
            f'Citi Bike stations: {html.escape(error)}. Your saved configuration '
            f'is unchanged; try again in a minute.</div>'
        )
    elif not stops:
        error_html = (
            '<div class="banner banner--info" role="status">No Citi Bike '
            'stations within range of your coordinates.</div>'
        )

    # Household-wide toggle. Sits above the picker because it changes the
    # meaning of the picker's rendered counts (you might want to ignore
    # stations with no e-bikes when this is on, even if they have plenty of
    # classic bikes). This is a native form control submitted with save-form,
    # so it can't use toggle_html() (which omits name/form); it reuses the
    # canonical `.toggle` CSS contract directly with the attributes the POST
    # needs. The label sits beside it in a `.toggle-row`.
    checked_attr = " checked" if ebike_only else ""
    ebike_checkbox_html = f"""
<div class="toggle-row">
  <span class="toggle-row__text">
    <span class="name">Only mention e-bikes in voice answers</span>
    <span class="meta">classic-bike counts are hidden when on</span>
  </span>
  <label class="toggle">
    <input type="checkbox" name="citibike_ebike_only" form="save-form"{checked_attr}>
    <span class="track"></span>
  </label>
</div>"""

    # The provider packs the live snapshot ("4 classic, 3 e-bikes, 25 docks")
    # into `lines` as a single string.
    rows_html = "".join(
        _pick_row_html(
            "checkbox", CITIBIKE_PICK + s.stop_id, s.display_name, name=s.display_name,
            metas=(" · ".join([f"{s.distance_mi:.2f}&nbsp;mi", *map(html.escape, s.lines)]),),
            checked=s.stop_id in saved_ids,
        )
        for s in stops
    )
    fetched = {s.stop_id for s in stops}
    rows_html += _saved_rows_html(
        CITIBIKE_PICK, [pick for pick in saved_picks if pick[0] not in fetched],
    )

    # citibike_card tells _apply_save the card was drawn. Out of coverage it
    # is not, and an absent station then means "leave alone", not "unchecked".
    return f"""
<section class="info-card provider-card">
  <div class="provider-card__head">
    <h2 class="provider-card__title">{html.escape(provider.label)}</h2>
    {badge}
  </div>
  <p class="provider-card__blurb">Pick every Citi Bike station near home you want in answers. The voice answer splits e-bikes from classic bikes and reports open docks. Snapshot counts below are live at page load; the voice tool re-fetches every time you ask, so they go stale within ~30 seconds.</p>
  {error_html}

  <p class="eyebrow">Household-wide preference</p>
  {ebike_checkbox_html}

  <p class="eyebrow stations-heading">Stations near you</p>
  {rows_html}

  <input type="hidden" name="citibike_card" value="1" form="save-form">
</section>"""


def _travel_routes_card_html(
    state: dict[str, str],
    routes_state: dict[str, str],
) -> str:
    badge = _badge_html(bool(_routes_key_value(routes_state)))
    current_mode = _value_for(
        state,
        TRAVEL_DEFAULT_MODE_ENV,
        google_routes.DEFAULT_TRAVEL_MODE,
    )
    mode = google_routes.normalize_travel_mode(current_mode)
    if mode not in google_routes.TRAVEL_MODE_TO_API:
        mode = google_routes.DEFAULT_TRAVEL_MODE
    options = [
        ("transit", "Transit"),
        ("drive", "Drive"),
        ("walk", "Walk"),
        ("bicycle", "Bicycle"),
    ]
    options_html = "".join(
        f'<option value="{html.escape(value)}"'
        + (" selected" if value == mode else "")
        + f'>{html.escape(label)}</option>'
        for value, label in options
    )
    key_source = _routes_key_source(routes_state)
    saved_key = _routes_key_value(routes_state)
    masked = mask_secret(saved_key)
    source_label = {
        "state": GOOGLE_ROUTES_ENV_PATH,
    }.get(key_source, "")
    saved_key_html = (
        f'<p class="saved-key">Saved key: '
        f'<code>{html.escape(masked)}</code> '
        f'({html.escape(source_label)})</p>'
        if masked else ""
    )
    key_input_html = """
<div class="field">
  <label for="google_routes_key">Google Routes API key</label>
  <input id="google_routes_key" name="google_routes_key" type="password"
         form="save-form"
         autocomplete="off" autocapitalize="off"
         autocorrect="off" spellcheck="false"
         placeholder="AIzaSy…">
  <p class="form-hint">Restrict this key to the Google Routes API. Saving does not call Google; the voice tool validates it on use.</p>
</div>"""
    if saved_key:
        key_input_html = f"""
<details class="replace-key">
  <summary>Replace API key</summary>
  {saved_key_html}
  <div class="field">
    <label for="google_routes_key">Google Routes API key</label>
    <input id="google_routes_key" name="google_routes_key" type="password"
           form="save-form"
           autocomplete="off" autocapitalize="off"
           autocorrect="off" spellcheck="false"
           placeholder="paste a new key to replace, or leave blank to keep">
    <p class="form-hint">The full key is never shown again after save.</p>
  </div>
  <label class="stop-row">
    <input type="checkbox" name="google_routes_clear_key" form="save-form" value="1">
    <span class="name">Clear saved Google Routes key</span>
  </label>
</details>"""
    return f"""
<section class="info-card provider-card">
  <div class="provider-card__head">
    <h2 class="provider-card__title">Travel time</h2>
    {badge}
  </div>
  <p class="provider-card__blurb">Use the saved location above as the starting point for &ldquo;how long to get to…&rdquo; and &ldquo;how can I get to…&rdquo; voice questions.</p>

  <div class="field">
    <label for="travel_default_mode">Default travel mode</label>
    <select id="travel_default_mode" name="travel_default_mode" form="save-form">
      {options_html}
    </select>
    <p class="form-hint">Voice instructions still override this, for example &ldquo;drive to&rdquo;, &ldquo;walk to&rdquo;, or &ldquo;take transit to&rdquo;.</p>
  </div>

  {key_input_html}
</section>"""


def _no_coverage_html() -> str:
    return """
<section class="no-coverage">
  <p><strong>No transit support for your area yet.</strong></p>
  <p>
    JTS bundles NYC subway and bus today. If you'd like another city or system
    (Berlin BVG, London TfL, Citi Bike, …), open an issue on
    <a href="https://github.com/jaspercurry/JTS/issues" target="_blank" rel="noopener">GitHub</a>.
    Adding one is a single new module under <code>jasper/transit/providers/</code> —
    see <code>nyc_subway.py</code> for the shape.
  </p>
  <p>Voice still works for everything else — you can skip transit setup entirely.</p>
</section>"""


def _advanced_section_html(state: dict[str, str], covered: frozenset[str] = frozenset()) -> str:
    """Manual stop IDs, behind a `<details>`.

    Each saved stop is in the form once: as a row of its provider's card, or,
    where no picker is drawn, prefilled here.
    """
    bus_picker = "nyc_bus" in covered and _bus_key_source(state) != "none"
    sub_stop = "" if "nyc_subway" in covered else _value_for(state, "JASPER_SUBWAY_STATION_ID")
    bus_stops_raw = "" if bus_picker else _value_for(state, "JASPER_BUS_STOPS")
    return f"""
<details class="disclosure advanced-stops">
  <summary>Advanced — enter stop IDs manually</summary>
  <div class="disclosure__body">
    <p class="form-hint">Useful if your stop didn't show up in the nearest list.</p>
    <div class="field">
      <label for="adv_sub_stop">Subway station ID</label>
      <input id="adv_sub_stop" name="nyc_subway_stop_manual" type="text"
             form="save-form"
             placeholder="B12"
             value="{html.escape(sub_stop)}">
      <p class="form-hint">Replaces the picked station. GTFS Stop ID (e.g. <code>B12</code> for 9 Av on the D). Look up at
        <a href="https://data.ny.gov/Transportation/MTA-Subway-Stations/39hk-dx4f" target="_blank" rel="noopener">data.ny.gov</a>.
      </p>
    </div>

    <div class="field">
      <label for="adv_bus_stops">{"Add bus stops" if bus_picker else "Bus stops"}</label>
      <input id="adv_bus_stops" name="nyc_bus_stops_manual" type="text"
             form="save-form"
             placeholder="MTA_100001|7 Av/42 St eastbound,MTA_100002|7 Av/42 St westbound"
             value="{html.escape(bus_stops_raw)}">
      <p class="form-hint">Comma-separated list. Each entry is <code>id</code> or <code>id|label</code>. Accepts either <code>MTA_100001</code> or just <code>100001</code>. Find IDs on the BusTime bus-stop sign or at <a href="https://bustime.mta.info/" target="_blank" rel="noopener">bustime.mta.info</a>.</p>
    </div>
  </div>
</details>"""


def index_html(
    state: dict[str, str],
    csrf_token: str = "",
    *,
    home: location_state.SavedLocation | None,
    routes_state: dict[str, str] | None = None,
    status_msg: str = "",
    back_href: str = "/assistant/",
) -> bytes:
    routes_state = routes_state or {}

    if home is None:
        body = f"""
<p class="form-hint">Configure travel and transit settings for the speaker.</p>
{_home_section_html(home)}"""
        return wrap_transit_page(
            "Transit", body, status_msg=status_msg, back_href=back_href,
        )

    coords = (home.lat, home.lon)
    providers_covering = covering(*coords)
    if not providers_covering:
        save_form = f"""
<form method="post" action="save" id="save-form">
  {csrf_field_html(csrf_token) if csrf_token else ''}
  <p class="eyebrow">Travel options</p>
  {_travel_routes_card_html(state, routes_state)}

  <div class="save-row">
    <button type="submit" class="btn btn--primary">Save and restart voice</button>
    <span class="form-hint">Voice picks up the new settings in about 5 seconds.</span>
  </div>
</form>"""
        body = f"""
<p class="form-hint">Configure travel and transit settings.</p>
{_home_section_html(home)}
{save_form}
{_no_coverage_html()}
{_advanced_section_html(state)}"""
        return wrap_transit_page(
            "Transit", body, status_msg=status_msg, back_href=back_href,
        )

    # Per-provider card dispatch. Discovery (bbox + find_stops_near
    # + validate_credentials) is data-driven from the REGISTRY, but
    # each provider's wizard card is bespoke enough — subway has a
    # direction radio, bus has the locked-until-keyed state, and Citi Bike
    # has a dock-capacity readout — that branching
    # here is honest. New providers add a branch; the unknown-id
    # fallback below keeps the page rendering while the contributor
    # wires up theirs. See jasper/transit/registry.py for the full
    # contribution checklist.
    cards: list[str] = [_travel_routes_card_html(state, routes_state)]
    for p in providers_covering:
        if p.id == "nyc_subway":
            cards.append(_subway_card_html(p, state, coords))
        elif p.id == "nyc_bus":
            cards.append(_bus_card_html(p, state, coords))
        elif p.id == "citibike":
            cards.append(_citibike_card_html(p, state, coords))
        else:
            cards.append(f"""
<section class="info-card provider-card">
  <div class="provider-card__head">
    <h2 class="provider-card__title">{html.escape(p.label)}</h2>
    <span class="badge badge--idle">no UI yet</span>
  </div>
  <p class="provider-card__blurb">This provider is in the registry but doesn't have a wizard card yet. Add one to <code>jasper/web/transit_page.py</code>.</p>
</section>""")

    save_form = f"""
<form method="post" action="save" id="save-form">
  {csrf_field_html(csrf_token) if csrf_token else ''}
  <p class="eyebrow">Travel and transit options</p>
  {''.join(cards)}

  <div class="save-row">
    <button type="submit" class="btn btn--primary">Save and restart voice</button>
    <span class="form-hint">Voice picks up the new settings in about 5 seconds.</span>
  </div>
</form>"""

    # The Clear form's destructive confirm rides in data-confirm, wired by
    # the shared confirm-forms.js module — canonical pages carry no inline
    # dialog helper.
    body = f"""
<p class="form-hint">Configure travel-time directions plus NYC subway and bus settings.</p>

{_home_section_html(home)}

{save_form}

{_advanced_section_html(state, frozenset(p.id for p in providers_covering))}

<form method="post" action="clear" id="clear-form" class="clear-form"
      data-confirm="Clear all saved transit settings? Subway and bus tools will stop responding until reconfigured."
      data-confirm-danger="1">
  {csrf_field_html(csrf_token) if csrf_token else ''}
  <button type="submit" class="btn btn--danger">Clear all transit settings</button>
</form>"""
    return wrap_transit_page(
        "Transit", body, status_msg=status_msg, back_href=back_href,
    )
