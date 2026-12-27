# JTS web IA — where a page lives and what it reuses

[design-language.md](design-language.md) owns the craft layer; this file owns
navigation, the page shell, the submit model, and what you must reuse.

## 1. One parent, one path

Every page has exactly one parent, and its URL is the path through the menu. An
area whose children would crowd the landing page gets a hub page built from its
settings-group markup; one purpose means a leaf row. `jasper/web/nav.py` is the
site map: its rows render the landing groups and, for the rows under a hub
path, the `/sound/` and `/assistant/` hub pages (`render_hub`) — static HTML
written at install time by `jasper.web.landing`, served from disk by an
exact-match nginx block. A row may instead hang under a daemon-served page,
which renders the link to it itself — that is why `hub_paths()` is the
landing rows that are parents, not every parent. `/sound/*` is the only
measurement namespace — the `/correction/*` aliases are deleted.

## 2. One name, four places, and a way back

The row label, the `<title>`, the `.app-header__title`, and the manifest entry
say the **same words**, and the back link targets the manifest parent. If they
disagree the row label wins — it is what the user tapped. Name the surface,
never the daemon or the module. No "— JTS speaker" suffix.

`canonical_page(title, body, back_href=…)` from `jasper/web/chrome.py` owns the
shell: header, `<main>`, banner, page script. A client-rendered page leaves out
`back_href` and renders the same `.app-header`. A deep-linked
page passes `?return_to=`, which the target resolves via `return_to_href()`
(same module).

## 3. Reuse before you write

Grep before adding a class or a helper. A second implementation is a defect.

| Concept | Owner |
|---|---|
| page shell, header, banner, toggle, JSON island | `jasper/web/chrome.py` |
| what a route returns: a dict (JSON), `Flash` (303 and banner), or `raise Refused` (error JSON, danger banner, or the form again with `render=`) | `jasper/web/_common.py` |
| a settings write and its "could not save" answer (`saving`, `save_env_edit`) | `jasper/web/_common.py` |
| route dispatch, 404-before-guard ordering, POST CSRF chokepoint placement (`dispatch_get`/`dispatch_post`) | `jasper/web/_common.py` |
| wizard handler base: access log (query string dropped), GET/POST hand-over to dispatch, JSON body cap (`WizardHandler`; one subclass per page) | `jasper/web/_common.py` |
| button, info-card, badge, segmented, field, form-actions, copy row, numbered steps, spinner, dialog | `deploy/assets/app.css` |
| CSRF fetch, stale-session reload, lost answer or refusal (`isLostAnswer`), polling with hidden-tab backoff (`startPolling`), confirm / alert, element building, a new draw that keeps the focus and the open sections (`redraw`), no input during a save (`holdInput`), escaping, page header (client-rendered), confirm before submit + busy submit button, copy to clipboard, badge/action-button/titled-card/live-pill primitives, one poll-driven section | `deploy/assets/shared/js/`: `http.js`, `dialog.js`, `dom.js`, `escape.js`, `chrome.js` (`appHeader`), `confirm-forms.js` (`data-confirm`, `data-busy-label`), `copy.js` (`data-copy`), `ui.js` (`badge`, `actionButton`, `titledCard`, `livePill`, `renderSection`) |
| capability gating (`[data-requires]`) + live `status-*` sublabels | `deploy/assets/shared/js/settings-status.js` (`initSettingsStatus`) |

Page CSS is a static sheet under `deploy/assets/<page>/` passed as
`page_css_href=`, never an inline `<style>`, and never re-declares an
`app.css` selector. Page behaviour is one ES module, never an inline
`<script>`. Build DOM with `dom.js`, not `innerHTML`; hide with `hidden`, not
`display:none` or a `.hidden` class; no inline `style=`.

## 4. Two submit models. Pick one per page; never mix silently

- **Form → POST → 303 → flash → `canonical_banner`**, for pages that are a
  form. If a route returns `Flash(…)` the page **must** render it; a rejected
  POST re-renders with the user's values (`Refused(…, render=…)`), never a bare
  flash.
- **fetch + JSON + in-place update**, for live surfaces. The click disables its
  control and says what is happening, re-enabling on failure with what to do
  next. Anything that polls backs off when `document.hidden`.

## 5. False-positive filter — on top of design-language.md §12

- A dense settings page is not a confusing one. Density is the brief.
- The landing page's structure, hero, and typography are ratified
  (design-language.md §2); its copy, row labels, and grouping change with the
  IA, on that section's owner-approval path.
- A row a user cannot find, a page with no way back, or a save with no
  acknowledgement is a finding; a grouping you'd have made differently is not.

## 6. Add a page

1. Write `jasper/web/<page>_setup.py`: one `WizardHandler` subclass and a
   `_make_handler()` that returns it. The conventions are at the top of
   `jasper/web/_common.py`. Its routes are paths without the public prefix; a
   handler that serves more than one page reads `handler.mount`.
2. Add one row to `PAGES` in `jasper/web/__main__.py`: the public path, the
   factory and the capability the page needs. That row alone makes the page
   reachable under `/assistant/` and `/sound/`.
3. Add its row to `jasper/web/nav.py`, with the same capability.
4. Only a page outside those two areas, or one that needs its own timeout or log
   rule, gets a block in `deploy/nginx/jts-routes-common.conf`.

There is no port to choose, no unit to change and no server to build. See
ADR-0520.
