# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Pin the audited panic-freedom of the Rust audio daemons' runtime paths."""
from __future__ import annotations

import re
from pathlib import Path
from typing import NamedTuple

import pytest

REPO = Path(__file__).resolve().parents[1]

RUNTIME_CRATES = (
    "jasper-fanin",
    "jasper-outputd",
    "jasper-daemon",
    "jasper-tts-protocol",
    "jasper-ring",
    "jasper-pcm",
    "jasper-resampler",
    "jasper-env",
)

_ASSERT_FAMILY_PAT = re.compile(r"\b(?:debug_)?assert(?:_eq|_ne)?!\(")
# No marker clears these, whatever else is on the line (#2251).
_BARE_PANIC_PAT = re.compile(
    r"\.unwrap\(\)|panic!|unreachable!|todo!|unimplemented!"
)
_PANIC_PAT = re.compile(
    _BARE_PANIC_PAT.pattern + r"|\.expect\(|" + _ASSERT_FAMILY_PAT.pattern
)
_MARKER_PAT = re.compile(r"(?<!/)//(?![/!])\s*PANIC-AUDITED:\s*\S")
_STRING_PAT = re.compile(r'"(?:[^"\\]|\\.)*"')
_RAW_STRING_START_PAT = re.compile(
    r'(?<![A-Za-z0-9_])(?:br|cr|r)(?P<hashes>#{0,255})"'
)
# Never a lifetime (#2274): both open with ``'``, but only a char literal closes after
# one char or escape. ``\u{..}`` is matched whole because it has braces of its own.
_CHAR_PAT = re.compile(r"'(?:\\u\{[0-9a-fA-F_]+\}|\\.|[^'\\])'")


def _strip_literals(line: str) -> str:
    """Braces, ``//`` and quotes inside a literal must not confuse the brace count."""
    chars_stripped = _CHAR_PAT.sub(
        lambda match: "'" + " " * (len(match.group()) - 2) + "'", line
    )
    return _STRING_PAT.sub(
        lambda match: '"' + " " * (len(match.group()) - 2) + '"',
        chars_stripped,
    )


def _split_comment(line: str) -> tuple[str, str]:
    """Literals are blanked first, so a ``//`` inside a string reads as code."""
    stripped = _strip_literals(line)
    idx = stripped.find("//")
    if idx < 0:
        return stripped, ""
    return stripped[:idx], line[idx:]


class _SourceLine(NamedTuple):
    """A ``//`` inside a raw string or a ``/* */`` block leaves ``comment`` empty."""

    code: str
    comment: str


def _strip_source_lines(lines: list[str]) -> list[_SourceLine]:
    """Raw strings and block comments can span lines."""
    result: list[_SourceLine] = []
    raw_close: str | None = None
    block_comment_depth = 0
    for line in lines:
        code = ""
        comment = ""
        cursor = 0
        while cursor < len(line):
            if raw_close is not None:
                close_at = line.find(raw_close, cursor)
                if close_at < 0:
                    code += " " * (len(line) - cursor)
                    cursor = len(line)
                    continue
                after_close = close_at + len(raw_close)
                code += " " * (after_close - cursor)
                cursor = after_close
                raw_close = None
                continue

            if block_comment_depth:
                nested_at = line.find("/*", cursor)
                close_at = line.find("*/", cursor)
                if nested_at >= 0 and (
                    close_at < 0 or nested_at < close_at
                ):
                    after_marker = nested_at + 2
                    block_comment_depth += 1
                elif close_at >= 0:
                    after_marker = close_at + 2
                    block_comment_depth -= 1
                else:
                    after_marker = len(line)
                code += " " * (after_marker - cursor)
                cursor = after_marker
                continue

            segment = line[cursor:]
            stripped, comment_here = _split_comment(segment)
            start = _RAW_STRING_START_PAT.search(stripped)
            block_start = stripped.find("/*")
            if block_start >= 0 and (
                start is None or block_start < start.start()
            ):
                code += stripped[:block_start] + "  "
                cursor += block_start + 2
                block_comment_depth = 1
                continue
            if start is None:
                code += stripped
                comment = comment_here
                break
            code += stripped[: start.start()]
            raw_close = '"' + start.group("hashes")
            raw_start_end = cursor + start.end()
            close_at = line.find(raw_close, raw_start_end)
            if close_at < 0:
                code += " " * (len(line) - cursor - start.start())
                cursor = len(line)
                continue
            after_close = close_at + len(raw_close)
            code += " " * (after_close - cursor - start.start())
            cursor = after_close
            raw_close = None
        result.append(_SourceLine(code, comment))
    return result


def _cfg_test_spans(lines: list[str]) -> list[tuple[int, int]]:
    """0-based inclusive line spans of ``#[cfg(test)]`` items."""
    source = _strip_source_lines(lines)
    spans: list[tuple[int, int]] = []
    i = 0
    while i < len(lines):
        if "#[cfg(test)]" not in source[i].code:
            i += 1
            continue
        depth = 0
        opened = False
        j = i
        while j < len(lines):
            code = source[j].code
            depth += code.count("{") - code.count("}")
            if "{" in code:
                opened = True
            if opened and depth <= 0:
                break
            if not opened and j > i and ";" in code:
                # `#[cfg(test)] use ...;` — single braceless item.
                break
            j += 1
        spans.append((i, j))
        i = j + 1
    return spans


def _is_gated(line: _SourceLine) -> bool:
    return bool(_PANIC_PAT.search(line.code))


def _is_audited(source: list[_SourceLine], n: int) -> bool:
    """A marker covers its own line or, alone on a line, the line directly below."""
    if _MARKER_PAT.search(source[n].comment):
        return True
    above = source[n - 1] if n else None
    if above is None or above.code.strip():
        return False
    return bool(_MARKER_PAT.search(above.comment))


def _marker_is_orphaned(source: list[_SourceLine], n: int) -> bool:
    """The mirror of ``_is_audited``."""
    if _is_gated(source[n]):
        return False
    if source[n].code.strip():
        return True
    below = source[n + 1] if n + 1 < len(source) else None
    return below is None or not _is_gated(below)


def _scan_source(rel: str, lines: list[str]) -> list[str]:
    """Unaudited constructs and orphaned markers, as ``file:line: source``."""
    violations: list[str] = []
    source = _strip_source_lines(lines)
    spans = _cfg_test_spans(lines)

    def in_test(n: int) -> bool:
        return any(a <= n <= b for a, b in spans)

    for n, raw in enumerate(lines):
        # A #[test] fn outside a #[cfg(test)] span would scan as runtime code.
        if "#[test]" in source[n].code and not in_test(n):
            violations.append(
                f"{rel}:{n + 1}: #[test] outside a #[cfg(test)] "
                "module — move it inside one (or teach this "
                "scanner about the new shape)"
            )
            continue
        if in_test(n):
            continue
        if _is_gated(source[n]) and (
            _BARE_PANIC_PAT.search(source[n].code)
            or not _is_audited(source, n)
        ):
            violations.append(f"{rel}:{n + 1}: {raw.strip()}")
        elif _MARKER_PAT.search(source[n].comment) and _marker_is_orphaned(
            source, n
        ):
            violations.append(f"{rel}:{n + 1}: orphaned {raw.strip()}")
    return violations


def _runtime_violations(rust_root: Path = REPO / "rust") -> list[str]:
    violations: list[str] = []
    for crate in RUNTIME_CRATES:
        # rglob: modules can live below src/ (jasper-fanin/src/mixer/direct_capture.rs).
        for path in sorted((rust_root / crate / "src").rglob("*.rs")):
            violations.extend(
                _scan_source(
                    str(path.relative_to(rust_root)),
                    path.read_text().splitlines(),
                )
            )
    return violations


def test_bare_panic_pattern_covers_all_five_constructs() -> None:
    """The tree holds no unreachable!/todo!/unimplemented!, so the tree test would
    stay green if the pattern lost one (#2251)."""
    for construct in (
        ".unwrap()",
        'panic!("boom")',
        "unreachable!()",
        'todo!("x")',
        "unimplemented!()",
        'unreachable!("x={}", x)',
    ):
        assert _BARE_PANIC_PAT.search(construct), construct

    # The raw pattern matches a mention in a comment or a string.
    comment_line = "/// see `unreachable!` for why this arm exists"
    string_line = 'log::warn!("todo!() called at {}", site);'
    assert _BARE_PANIC_PAT.search(comment_line)
    assert _BARE_PANIC_PAT.search(string_line)

    assert not _BARE_PANIC_PAT.search(_split_comment(comment_line)[0])
    assert not _BARE_PANIC_PAT.search(_split_comment(string_line)[0])


# Each is one line of a #[cfg(test)] module body (#2274). `'}'` ended the module early,
# so test code scanned as runtime; `'{'` held it open, so the runtime code below went
# unchecked; lifetime quotes paired off against each other ate the `{` between
# `&'a str>` and `' '`; a char literal with a double quote opened a phantom string.
_SPAN_FIXTURE_LINES = {
    "closing-brace-char": "    const CLOSE: char = '}';",
    "opening-brace-char": "    const OPEN: char = '{';",
    "lifetimes-and-char": (
        "    fn words<'a>(s: &'a str) -> Vec<&'a str> "
        "{ s.split(' ').collect() }"
    ),
    "double-quote-char": "    const Q: char = '\"'; const C: &str = \"}\";",
}

_SPAN_FIXTURE_TAIL = """\

    #[test]
    fn uses_the_construct() {
        let v: Option<u32> = Some(1);
        assert_eq!(v.unwrap(), 1);
    }
}

pub fn boom(x: Option<u32>) -> u32 {
    x.unwrap()
}
"""


@pytest.mark.parametrize("fixture", sorted(_SPAN_FIXTURE_LINES))
def test_quote_constructs_do_not_move_the_cfg_test_span(
    fixture: str,
) -> None:
    lines = (
        "#[cfg(test)]\nmod tests {\n"
        + _SPAN_FIXTURE_LINES[fixture]
        + "\n"
        + _SPAN_FIXTURE_TAIL
    ).splitlines()
    runtime_unwrap = lines.index("    x.unwrap()") + 1

    violations = _scan_source("fixture/src/lib.rs", lines)

    assert [int(v.split(":")[1]) for v in violations] == [runtime_unwrap]


def test_multiline_raw_strings_do_not_move_the_cfg_test_span() -> None:
    lines = """\
#[cfg(test)]
mod tests {
    const BODY: &str = r#"
}
"#;
    #[test]
    fn uses_the_construct() {
        Some(1).unwrap();
    }
}

pub fn boom(x: Option<u32>) -> u32 {
    let _text = r##"
    panic!("not code");
    }
"##;
    x.unwrap()
}
""".splitlines()
    runtime_unwrap = lines.index("    x.unwrap()") + 1

    violations = _scan_source("fixture/src/lib.rs", lines)

    assert [int(v.split(":")[1]) for v in violations] == [runtime_unwrap]


def test_raw_string_marker_in_nested_block_comment_hides_no_panic() -> None:
    lines = '''\
/* outer
   /* raw literals start with r#" */
   panic!("commented out");
*/
pub fn boom() { panic!("live"); }
'''.splitlines()
    runtime_panic = lines.index('pub fn boom() { panic!("live"); }') + 1

    violations = _scan_source("fixture/src/lib.rs", lines)

    assert [int(v.split(":")[1]) for v in violations] == [runtime_panic]


# A function body (line 1 is the fn header), and the lines the gate must flag.
_MARKER_FIXTURES: dict[str, tuple[str, list[int]]] = {
    "unmarked-expect": ('    x.expect("minted by this ledger");', [2]),
    "expect-marked-above": (
        "    // PANIC-AUDITED: minted by this ledger\n"
        '    x.expect("minted by this ledger");',
        [],
    ),
    "expect-marked-inline": (
        '    x.expect("m"); // PANIC-AUDITED: minted by this ledger',
        [],
    ),
    "inline-marker-covers-only-its-own-line": (
        '    a.expect("m"); // PANIC-AUDITED: minted by this ledger\n'
        '    b.expect("m");',
        [3],
    ),
    "unmarked-debug-assert": ("    debug_assert!(x.is_some());", [2]),
    "debug-assert-marked": (
        "    // PANIC-AUDITED: fixed period config\n"
        "    debug_assert!(x.is_some());",
        [],
    ),
    "marked-unwrap-is-still-banned": (
        "    // PANIC-AUDITED: an unwrap is not markable\n    x.unwrap();",
        [3],
    ),
    "marker-inside-a-string-is-not-a-marker": (
        '    log("// PANIC-AUDITED: x"); x.expect("m");',
        [2],
    ),
    "marker-inside-a-block-comment-is-not-a-marker": (
        "    /* an aside\n       // PANIC-AUDITED: x */\n"
        '    x.expect("m");',
        [4],
    ),
    "marker-in-a-doc-comment-is-not-a-marker": (
        '    /// PANIC-AUDITED: x\n    x.expect("m");',
        [3],
    ),
    "orphaned-marker": (
        "    // PANIC-AUDITED: the site it audited is gone\n    let y = 1;",
        [2],
    ),
    "orphaned-inline-marker": (
        "    let y = 1; // PANIC-AUDITED: the site it audited is gone",
        [2],
    ),
}


@pytest.mark.parametrize("fixture", sorted(_MARKER_FIXTURES))
def test_the_marker_contract_is_what_clears_a_site(
    tmp_path: Path, fixture: str
) -> None:
    body, flagged = _MARKER_FIXTURES[fixture]
    src = tmp_path / RUNTIME_CRATES[0] / "src"
    src.mkdir(parents=True)
    (src / "lib.rs").write_text(f"pub fn f(x: Option<u32>) {{\n{body}\n}}\n")

    violations = _runtime_violations(tmp_path)

    assert [int(v.split(":")[1]) for v in violations] == flagged, violations


def test_no_unaudited_panics_in_rust_runtime_code() -> None:
    missing = [
        crate
        for crate in RUNTIME_CRATES
        if not (REPO / "rust" / crate / "src").is_dir()
    ]
    assert not missing, (
        "RUNTIME_CRATES names a crate with no rust/<crate>/src, so the gate "
        f"silently scans nothing for it: {missing}"
    )

    violations = _runtime_violations()
    assert not violations, (
        "unwrap()/expect()/panic!/unreachable!/todo!/unimplemented!/"
        "assert!-family in runtime (non-#[cfg(test)]) code of the "
        "production audio daemons, or a marker auditing nothing:\n  "
        + "\n  ".join(violations)
        + "\nReturn a Result (or log-and-degrade) instead. If this is a "
        "genuine invariant, keep the .expect(\"<invariant>\") or the "
        "assert!/assert_eq!/assert_ne!/debug_assert! and put a "
        "// PANIC-AUDITED: <one-clause invariant> marker on that line, or "
        "alone on the line above it. .unwrap()/panic!/unreachable!/todo!/"
        "unimplemented! cannot be marked — rewrite them."
    )
