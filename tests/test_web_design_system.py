# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import re
from pathlib import Path

import pytest

from jasper.web import chrome

ROOT = Path(__file__).resolve().parents[1]
APP_CSS = ROOT / "deploy" / "assets" / "app.css"
LANDING_HTML = ROOT / "deploy" / "index.html"


def _without_css_comments(text: str) -> str:
    return re.sub(r"/\*.*?\*/", "", text, flags=re.S)


def _focus_ring_css_sources() -> list[Path]:
    paths = [
        APP_CSS,
        LANDING_HTML,
        ROOT / "jasper" / "web" / "_common.py",
    ]
    paths.extend(sorted((ROOT / "deploy" / "assets").rglob("*.css")))
    paths.extend(sorted((ROOT / "deploy").glob("*.html")))
    # The page modules hold markup, so an inline <style> can appear there.
    paths.extend(sorted((ROOT / "jasper" / "web").glob("*.py")))
    return list(dict.fromkeys(paths))


def test_app_css_exists():
    assert APP_CSS.is_file(), f"missing shared stylesheet {APP_CSS}"


# app.css owns these. A scoped rule such as `.wake-page .btn { … }` is allowed.
# `.setting-row` is not here, because sound-profile/sound.css has an unrelated block
# of that name.
OWNED_BARE_SELECTORS = (
    ".toggle", ".disclosure", ".badge",
    ".form-actions", ".status-line", ".wizard-steps",
    ".settings-list", ".group-title", ".row-icon", ".chevron",
)


def test_page_css_does_not_redeclare_owned_selectors():
    offenders = []
    for path in _focus_ring_css_sources():
        if path == APP_CSS:
            continue
        css = _without_css_comments(path.read_text())
        for selector in OWNED_BARE_SELECTORS:
            if re.search(rf"(?m)^\s*{re.escape(selector)}(?![\w-])", css):
                offenders.append(f"{path.relative_to(ROOT)} ({selector})")
    assert not offenders, (
        "canonical styling belongs only in deploy/assets/app.css: "
        + ", ".join(offenders)
    )


def test_web_css_does_not_reintroduce_focus_ring_selectors():
    offenders: list[str] = []
    for path in _focus_ring_css_sources():
        text = _without_css_comments(path.read_text())
        for selector in (":focus-visible", ":focus-within"):
            if selector in text:
                offenders.append(f"{path.relative_to(ROOT)} contains {selector}")

    assert not offenders, (
        "jts.local pages should not render focus rings; use selected/active "
        "component state instead:\n" + "\n".join(offenders)
    )


def test_web_css_only_uses_outline_to_suppress_focus_chrome():
    offenders: list[str] = []
    for path in _focus_ring_css_sources():
        text = _without_css_comments(path.read_text())
        for match in re.finditer(r"\boutline\s*:\s*([^;{}]+);", text):
            value = match.group(1).strip().lower()
            if value != "none":
                offenders.append(
                    f"{path.relative_to(ROOT)} has outline: {match.group(1).strip()}"
                )

    assert not offenders, (
        "CSS outline is reserved for suppressing browser focus chrome:\n"
        + "\n".join(offenders)
    )


def test_asset_version_is_url_safe_and_failsoft():
    # Without a readable build.txt there is still a valid token.
    version = chrome._asset_version()
    assert version
    assert re.fullmatch(r"[\w.-]+", version), version


def test_canonical_page_observes_manifest_replacement_in_warm_process(
    monkeypatch, tmp_path,
):
    """A page process that starts in the middle of a deploy must not keep the old URL."""
    manifest = tmp_path / "build.txt"
    manifest.write_text("JASPER_GIT_SHA=old123\n")
    monkeypatch.setattr(chrome, "BUILD_MANIFEST_FILE", manifest)

    first = chrome.canonical_page(
        "Status", "", page_css_href="/assets/system-status/system.css",
    ).decode()
    assert '/assets/app.css?v=old123' in first
    assert '/assets/system-status/system.css?v=old123' in first

    replacement = tmp_path / "build.next"
    replacement.write_text("JASPER_GIT_SHA=new456\n")
    replacement.replace(manifest)

    second = chrome.canonical_page(
        "Status", "", page_css_href="/assets/system-status/system.css",
    ).decode()
    assert '/assets/app.css?v=new456' in second
    assert '/assets/system-status/system.css?v=new456' in second


# The tests below pin docs/design-language.md. Change a rule there and here together.

# A mix that starts with a text colour makes a new text tier. A STATUS tone mixed with
# --text for legibility is allowed.
_PAGE_TEXT_TIER = re.compile(
    r"(?<![-\w])color:\s*color-mix\(\s*in\s+\w+\s*,\s*"
    r"var\(\s*--(?:foreground|muted-foreground|text|muted)\s*\)"
    r"([^;]*)\)"
)


def test_pages_do_not_invent_their_own_text_tiers():
    """docs/design-language.md §4: a page must not weaken a text colour. The token layer
    has --muted-faint for that."""
    ledgered = {"deploy/assets/sound-profile/sound.css"}
    offenders: list[str] = []
    for path in _focus_ring_css_sources():
        if path == APP_CSS:
            continue
        rel = str(path.relative_to(ROOT))
        if rel in ledgered:
            continue
        for match in _PAGE_TEXT_TIER.finditer(_without_css_comments(path.read_text())):
            offenders.append(f"{rel}: {match.group(0)[:72]}")

    assert not offenders, (
        "text colours come from the three-tier ramp (--text / --muted / "
        "--muted-faint), not a page-local color-mix "
        "(docs/design-language.md §4):\n" + "\n".join(offenders)
    )


# Sizes that a sheet still holds until its own pass corrects them. Only shrink this
# table. The landing page also keeps its sizes under docs/design-language.md §2.
OFF_LADDER_HELD: dict[str, set[str]] = {
    "deploy/index.html": {"0.86rem", "0.88rem", "0.92rem"},
    "deploy/assets/bluetooth/bluetooth.css": {"0.7rem", "0.85rem", "0.95rem"},
    "deploy/assets/correction/crossover.css": {"0.9rem", "1.05rem"},
    "deploy/assets/sound-profile/sound.css": {"10px", "9px"},
    "deploy/assets/spotify/spotify.css": {"17px"},
    "deploy/assets/system-status/system.css": {
        "10px", "15px", "17px", "18px", "20px", "24px",
    },
    "deploy/assets/tools/tools.css": {"24px", "26px"},
    "deploy/assets/transit/transit.css": {
        "0.8125rem", "0.875rem", "0.95rem", "1.05rem",
    },
    "deploy/assets/wake/wake.css": {
        "0.78rem", "0.82rem", "0.83rem", "0.84rem", "0.86rem", "0.88rem",
        "0.93rem", "0.95rem", "0.9rem", "1rem",
    },
    "deploy/assets/weather/weather.css": {"0.85rem"},
    "deploy/assets/wifi/wifi.css": {"18px"},
}
TYPE_LADDER_PX = {"11px", "12px", "13px", "14px", "16px"}


def _off_ladder_sizes(css: str) -> set[str]:
    out: set[str] = set()
    for raw in re.findall(r"font-size:\s*([^;}]+)", css):
        value = raw.strip()
        if value in TYPE_LADDER_PX:
            continue
        if value.startswith("var(") or value.startswith("calc("):
            continue
        if re.search(r"(?<![a-z])\d*\.?\d+em\b", value):
            continue
        out.add(value)
    return out


@pytest.mark.parametrize(
    "path", _focus_ring_css_sources(), ids=lambda p: str(p.relative_to(ROOT))
)
def test_page_type_stays_on_the_ladder(path: Path):
    """See docs/design-language.md §3."""
    rel = str(path.relative_to(ROOT))
    found = _off_ladder_sizes(_without_css_comments(path.read_text()))
    held = OFF_LADDER_HELD.get(rel, set())
    assert found == held, (
        f"{rel} type must sit on the 11/12/13/14/16px ladder "
        f"(docs/design-language.md §3). New off-ladder: {sorted(found - held)}. "
        f"Corrected — delete from OFF_LADDER_HELD: {sorted(held - found)}"
    )


def test_off_ladder_held_table_has_no_dead_keys():
    """No test reads a key that matches no source, so a dead entry would stay in the
    table for good."""
    sources = {str(p.relative_to(ROOT)) for p in _focus_ring_css_sources()}
    assert set(OFF_LADDER_HELD) <= sources


def test_type_ladder_guard_actually_catches_a_new_off_ladder_value():
    """A test for "em" must not let "rem" pass."""
    assert _off_ladder_sizes("a { font-size: 0.95rem; }") == {"0.95rem"}
    assert _off_ladder_sizes("a { font-size: 15px; }") == {"15px"}
    # These are allowed.
    assert _off_ladder_sizes("a { font-size: 0.95em; }") == set()
    assert _off_ladder_sizes("a { font-size: 14px; }") == set()
    # OFF_LADDER_HELD holds a size for one sheet, never for the whole tree.
    assert _off_ladder_sizes("a { font-size: 0.92rem; }") == {"0.92rem"}


# Guards a recurrence: the /balance/ and /sync/ page shells (both deleted) had no
# .app-header. A page is a module that calls canonical_page() itself; a router or a
# helper has no shell.
_PAGE_SHELL_MODULES = tuple(
    p for p in (
        sorted((ROOT / "jasper" / "web").glob("*_setup.py"))
        + sorted((ROOT / "jasper" / "web").glob("*_flow.py"))
        + sorted((ROOT / "jasper" / "web").glob("*_page.py"))
    )
    if "canonical_page(" in p.read_text()
)


def _renders_app_header(path: Path) -> bool:
    text = path.read_text()
    # canonical_page(back_href=...) draws the header.
    if "back_href=" in text:
        return True
    # The JS modules of a client-rendered page draw it.
    for slug in re.findall(r"/assets/([\w-]+)/js/", text):
        js_dir = ROOT / "deploy" / "assets" / slug / "js"
        if not js_dir.is_dir():
            continue
        for js_file in js_dir.rglob("*.js"):
            js_text = js_file.read_text()
            if "app-header" in js_text or "appHeader(" in js_text:
                return True
    return False


@pytest.mark.parametrize(
    "path", _PAGE_SHELL_MODULES, ids=lambda p: p.name,
)
def test_page_shell_renders_app_header(path):
    assert _renders_app_header(path), (
        f"{path.name} renders a page shell with no .app-header "
        "(docs/UX-AUDIT-2026-09-03.md §5.2)"
    )
