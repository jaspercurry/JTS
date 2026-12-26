# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import importlib.util
import re
import subprocess
import sys
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[1]


def load_docs_linkcheck():
    path = ROOT / "scripts" / "docs-linkcheck.py"
    spec = importlib.util.spec_from_file_location("docs_linkcheck", path)
    assert spec is not None
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def test_local_file_and_anchor_pass(tmp_path):
    docs_linkcheck = load_docs_linkcheck()
    docs_linkcheck.ROOT = tmp_path.resolve()
    doc = tmp_path / "doc.md"
    target = tmp_path / "target.md"
    doc.write_text("[Target](target.md#hello-world)\n", encoding="utf-8")
    target.write_text("# Hello, World!\n", encoding="utf-8")

    assert docs_linkcheck.check_file(doc) == ()


def test_all_markdown_files_excludes_vendored_dirs(tmp_path):
    """The check covers the repo's own docs, tracked or new, and not what git ignores: a
    populated venv (the openai SDK's docs), fetched logs, other worktrees."""

    docs_linkcheck = load_docs_linkcheck()
    docs_linkcheck.ROOT = tmp_path.resolve()
    git = ["git", "-C", str(tmp_path)]
    subprocess.run([*git, "init", "-q"], check=True)
    (tmp_path / ".gitignore").write_text(".venv/\nlogs/*\n", encoding="utf-8")
    for name in ("docs/tracked.md", "docs/deleted.md", "docs/new.md", ".venv/pkg/a.md", "logs/run/a.md"):
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("# A\n", encoding="utf-8")
    subprocess.run([*git, "add", "docs/tracked.md", "docs/deleted.md"], check=True)
    (tmp_path / "docs" / "deleted.md").unlink()

    found = [path.relative_to(tmp_path.resolve()) for path in docs_linkcheck.all_markdown_files()]

    assert found == [Path("docs/new.md"), Path("docs/tracked.md")]


def test_missing_local_file_fails(tmp_path):
    docs_linkcheck = load_docs_linkcheck()
    docs_linkcheck.ROOT = tmp_path.resolve()
    doc = tmp_path / "doc.md"
    doc.write_text("[Missing](missing.md)\n", encoding="utf-8")

    issues = docs_linkcheck.check_file(doc)

    assert len(issues) == 1
    assert issues[0].message == "local link target missing"


def test_missing_anchor_fails(tmp_path):
    docs_linkcheck = load_docs_linkcheck()
    docs_linkcheck.ROOT = tmp_path.resolve()
    doc = tmp_path / "doc.md"
    target = tmp_path / "target.md"
    doc.write_text("[Target](target.md#not-here)\n", encoding="utf-8")
    target.write_text("# Different Heading\n", encoding="utf-8")

    issues = docs_linkcheck.check_file(doc)

    assert len(issues) == 1
    assert issues[0].message == "markdown anchor missing"


def test_external_links_are_ignored(tmp_path):
    docs_linkcheck = load_docs_linkcheck()
    docs_linkcheck.ROOT = tmp_path.resolve()
    doc = tmp_path / "doc.md"
    doc.write_text(
        "[External](https://example.com/nope#still-ignored)\n",
        encoding="utf-8",
    )

    assert docs_linkcheck.check_file(doc) == ()


def test_links_inside_code_are_ignored(tmp_path):
    docs_linkcheck = load_docs_linkcheck()
    docs_linkcheck.ROOT = tmp_path.resolve()
    doc = tmp_path / "doc.md"
    doc.write_text(
        "```md\n[Missing](missing.md)\n```\n[External](https://example.com)\n"
        'Call `canonical_header("x",\n  back_href="/sound/pair/")` or `<a href="/sound/pair/">`.\n',
        encoding="utf-8",
    )

    assert docs_linkcheck.check_file(doc) == ()


@pytest.mark.parametrize(
    ("target", "expected"),
    [
        ("target.md#hello-world", ()),
        ("target.md#no-such-anchor", ("markdown anchor missing",)),
        ("missing.md", ("local link target missing",)),
    ],
)
def test_wrapped_link_text_is_checked(tmp_path, target, expected):
    """A link whose text wraps at the prose margin was invisible to the
    scanner, so its target went unvalidated — see issue #2442. The passing
    case is the control."""

    docs_linkcheck = load_docs_linkcheck()
    docs_linkcheck.ROOT = tmp_path.resolve()
    doc = tmp_path / "doc.md"
    doc.write_text(f"Prose before a [wrapped\nlink]({target}) and after.\n", encoding="utf-8")
    (tmp_path / "target.md").write_text("# Hello, World!\n", encoding="utf-8")
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)

    assert tuple(issue.message for issue in docs_linkcheck.check_file(doc)) == expected
    assert docs_linkcheck.main() == (1 if expected else 0)


def test_local_line_suffix_passes(tmp_path):
    docs_linkcheck = load_docs_linkcheck()
    docs_linkcheck.ROOT = tmp_path.resolve()
    doc = tmp_path / "doc.md"
    target = tmp_path / "target.py"
    doc.write_text("[Source](target.py:42)\n", encoding="utf-8")
    target.write_text("print('ok')\n", encoding="utf-8")

    assert docs_linkcheck.check_file(doc) == ()


def test_adr_numbers_are_unique() -> None:
    by_number: dict[str, list[str]] = {}
    for path in sorted((ROOT / "docs" / "adr").glob("[0-9][0-9][0-9][0-9]*.md")):
        by_number.setdefault(path.name[:4], []).append(path.name)

    duplicates = {
        number: names
        for number, names in by_number.items()
        if len(names) > 1
    }

    assert duplicates == {}


def test_adr_index_lists_every_adr_and_only_real_files() -> None:
    adr_dir = ROOT / "docs" / "adr"
    adr_filenames = {path.name for path in adr_dir.glob("[0-9][0-9][0-9][0-9]*.md")}

    index_text = (adr_dir / "README.md").read_text(encoding="utf-8")
    linked_filenames = set(re.findall(r"\]\((\d{4}-[^)]+\.md)\)", index_text))

    assert linked_filenames == adr_filenames
