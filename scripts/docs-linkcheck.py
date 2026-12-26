#!/usr/bin/env python3

# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Check the local links and anchors of every Markdown file in the repository.

External URLs are ignored.
"""

from __future__ import annotations

import html
import re
import sys
import unicodedata
from bisect import bisect_right
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import unquote


ROOT = Path(__file__).resolve().parents[1]
MARKDOWN_SUFFIXES = {".md", ".markdown"}

# Link text wraps across lines at the repo's prose width, so inline matching
# spans newlines but stops at a blank line (paragraph break) and is length
# bounded. The two alternation branches are disjoint on their first character,
# so matching stays linear — no catastrophic backtracking. See issue #2442.
INLINE_LINK_RE = re.compile(r"!?\[(?:[^\]\n]|\n(?!\s*\n)){0,400}\]\(\s*(<[^>]*>|[^)\s]+)")
REF_LINK_RE = re.compile(r"^[ \t]{0,3}\[[^\]\n]+\]:[ \t]*(<[^>]*>|[^\s]+)", re.M)
HTML_LINK_RE = re.compile(r"""(?:href|src)\s*=\s*["']([^"'\n]+)["']""", re.I)
INLINE_CODE_RE = re.compile(r"`+[^`]+`+")
HEADING_RE = re.compile(r"^(#{1,6})\s+(.+?)\s*#*\s*$")
HTML_ANCHOR_RE = re.compile(r"""<(?:a|[^>]+)\s+[^>]*(?:id|name)=["']([^"']+)["']""", re.I)
SCHEME_RE = re.compile(r"^[a-zA-Z][a-zA-Z0-9+.-]*:")


@dataclass(frozen=True)
class Link:
    file: Path
    line: int
    target: str


@dataclass(frozen=True)
class Issue:
    file: Path
    line: int
    target: str
    message: str

    def format(self) -> str:
        rel = self.file.relative_to(ROOT)
        return f"{rel}:{self.line}: {self.message}: {self.target}"


# Directories whose Markdown is third-party or generated, not the repo's own
# docs. Excluded so a populated `.venv` (e.g. site-packages docs like the
# openai SDK's) or node_modules can't inject false link failures.
_EXCLUDED_DIRS = frozenset(
    {
        ".git",
        ".venv",
        "venv",
        "node_modules",
        ".tox",
        "build",
        "dist",
        ".eggs",
        "__pycache__",
        ".mypy_cache",
        ".ruff_cache",
        ".pytest_cache",
    }
)


def all_markdown_files() -> tuple[Path, ...]:
    return tuple(
        sorted(
            path
            for path in ROOT.rglob("*")
            if path.is_file()
            and path.suffix.lower() in MARKDOWN_SUFFIXES
            and _EXCLUDED_DIRS.isdisjoint(path.parts)
        )
    )


def iter_non_fenced_lines(path: Path):
    in_fence = False
    fence_marker = ""
    for line_no, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        stripped = line.lstrip()
        if stripped.startswith("```") or stripped.startswith("~~~"):
            marker = stripped[:3]
            if not in_fence:
                in_fence = True
                fence_marker = marker
            elif marker == fence_marker:
                in_fence = False
                fence_marker = ""
            continue
        if not in_fence:
            yield line_no, line


def scannable_text(path: Path) -> str:
    # Fenced-block lines become blank lines so offsets still map 1:1 to source
    # line numbers and no link text can span a code fence.
    parts: list[str] = []
    previous = 0
    for line_no, line in iter_non_fenced_lines(path):
        parts.extend("" for _ in range(line_no - previous - 1))
        parts.append(line)
        previous = line_no
    # Code spans are blanked character-for-character so offsets still map.
    return INLINE_CODE_RE.sub(lambda m: re.sub(r"[^\n]", " ", m.group(0)), "\n".join(parts))


def collect_links(path: Path) -> tuple[Link, ...]:
    text = scannable_text(path)
    line_starts = [0]
    line_starts.extend(index + 1 for index, char in enumerate(text) if char == "\n")
    links: list[Link] = []
    for regex in (INLINE_LINK_RE, REF_LINK_RE, HTML_LINK_RE):
        for match in regex.finditer(text):
            target = clean_target(match.group(1))
            if target:
                links.append(Link(path, bisect_right(line_starts, match.start()), target))
    links.sort(key=lambda link: link.line)
    return tuple(links)


def clean_target(raw: str) -> str:
    target = raw.strip()
    if target.startswith("<") and target.endswith(">"):
        target = target[1:-1].strip()
    return html.unescape(target)


def is_external_or_special(target: str) -> bool:
    if not target:
        return True
    if target.startswith("<") or target.startswith("{"):
        return True
    if SCHEME_RE.match(target):
        return True
    return target.startswith("//")


def split_target(target: str) -> tuple[str, str]:
    before_hash, sep, after_hash = target.partition("#")
    path = before_hash.split("?", 1)[0]
    fragment = after_hash if sep else ""
    return unquote(path), unquote(fragment)


def strip_line_suffix(path_text: str) -> str:
    # Repo docs sometimes use GitHub-style `path/to/file.py:123` references.
    # Treat the line suffix as metadata after confirming the file exists.
    if re.search(r":\d+$", path_text):
        candidate = re.sub(r":\d+$", "", path_text)
        if candidate:
            return candidate
    return path_text


def resolve_target_file(source: Path, path_text: str) -> Path:
    if not path_text:
        return source
    if path_text.startswith("/"):
        return (ROOT / path_text.lstrip("/")).resolve()
    return (source.parent / path_text).resolve()


def markdown_anchor_slug(text: str) -> str:
    # Approximate GitHub's generated heading IDs closely enough for repo docs:
    # lowercase, strip formatting/punctuation, spaces become hyphens, and
    # repeated spaces remain repeated hyphens.
    text = re.sub(r"<[^>]+>", "", text)
    text = re.sub(r"`([^`]*)`", r"\1", text)
    text = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", text)
    text = html.unescape(text).strip().lower()
    text = unicodedata.normalize("NFKD", text)
    chars: list[str] = []
    for char in text:
        if char.isalnum() or char in {" ", "-", "_"}:
            chars.append(char)
    return "".join(chars).replace(" ", "-").strip("-")


def anchors_for(path: Path) -> set[str]:
    anchors: set[str] = set()
    counts: dict[str, int] = {}
    for _line_no, line in iter_non_fenced_lines(path):
        heading = HEADING_RE.match(line)
        if heading:
            slug = markdown_anchor_slug(heading.group(2))
            if slug:
                count = counts.get(slug, 0)
                counts[slug] = count + 1
                anchors.add(slug if count == 0 else f"{slug}-{count}")
        for match in HTML_ANCHOR_RE.finditer(line):
            anchor = html.unescape(match.group(1))
            anchors.add(anchor)
            anchors.add(anchor.lower())
    return anchors


def check_file(path: Path) -> tuple[Issue, ...]:
    issues: list[Issue] = []
    anchor_cache: dict[Path, set[str]] = {}
    for link in collect_links(path):
        if is_external_or_special(link.target):
            continue
        target_path_text, fragment = split_target(link.target)
        target_path_text = strip_line_suffix(target_path_text)
        target_file = resolve_target_file(path, target_path_text)
        try:
            target_file.relative_to(ROOT.resolve())
        except ValueError:
            issues.append(Issue(path, link.line, link.target, "local link escapes repo"))
            continue
        if not target_file.exists():
            issues.append(Issue(path, link.line, link.target, "local link target missing"))
            continue
        if fragment and (not target_path_text or target_file.suffix.lower() in MARKDOWN_SUFFIXES):
            anchors = anchor_cache.setdefault(target_file, anchors_for(target_file))
            normalized = unquote(fragment).lstrip("#").lower()
            if normalized not in anchors:
                issues.append(Issue(path, link.line, link.target, "markdown anchor missing"))
    return tuple(issues)


def main() -> int:
    try:
        files = all_markdown_files()
        issues = [issue for file in files for issue in check_file(file)]
    except (OSError, UnicodeDecodeError) as exc:
        print(f"docs-linkcheck: {exc}", file=sys.stderr)
        return 2

    if issues:
        print("docs-linkcheck: broken local Markdown links found", file=sys.stderr)
        for issue in issues:
            print(issue.format(), file=sys.stderr)
        return 1

    print(f"docs-linkcheck: checked {len(files)} Markdown file(s)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
