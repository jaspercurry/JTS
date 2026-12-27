# Contributing to JTS

JTS is a personal smart-speaker project that runs on a Raspberry Pi.
It's open-sourced so others can fork it, learn from it, or contribute
back. This guide is the on-ramp for **first-time contributors** —
humans or AI coding agents.

If you're extending the codebase rather than just reading it, the
authoritative operational guide is [AGENTS.md](../AGENTS.md) (Claude
users: same content via [CLAUDE.md](../CLAUDE.md)). That file covers
file-ownership rules, the deploy path, the wizards, and the
hardware-specific footguns. This file is just "how do I land my
first PR."

## Quick start (laptop, no hardware required)

Recommended path is [uv](https://docs.astral.sh/uv/) — it reads
`requires-python` from `pyproject.toml` and refuses to build a venv
below the 3.13 floor. `--python 3.13` picks the interpreter that CI and
the Pi run, because uv also accepts a newer one. (Plain `python -m venv`
silently accepts whatever python you invoked it with, which on macOS
defaults to Apple's 3.9 — produces a broken venv that fails with
confusing errors deep in `jasper/peering/`.)

```sh
git clone https://github.com/jaspercurry/JTS.git
cd JTS
uv sync --python 3.13 --extra full
scripts/test-fast
```

`uv.lock` is the canonical lockfile for contributor development
environments. The `--extra full` flag pulls in the
runtime packages the hardware-free suite imports (`numpy`, `httpx`,
`scipy`, `spotipy`, …) alongside the default `dev` group (test and lint
tools; see `pyproject.toml`). A bare `uv sync`
installs only the `dev` group, so pytest would fail collection with
missing-module errors. (uv has no `default-extras` setting to fold the
extra into a bare sync, so the flag is explicit; a regression test pins
it.) `scripts/test-fast` is the normal local iteration lane; see [Tests](#tests).

Optional local fast checks are available through pre-commit:

```sh
uv run --with pre-commit pre-commit install
uv run --with pre-commit pre-commit run --all-files
```

The hooks mirror the low-noise CI gates contributors most often trip:
Ruff for Python and `node --check` for the static wizard modules. The Ruff
hook runs `.venv/bin/ruff`, so a linked worktree needs its own synced `.venv`.

If you'd rather not install a new tool, stock pip + venv works too —
just make sure your python is 3.13 — the deployed and CI-tested
interpreter:

```sh
python3.13 -m venv --upgrade-deps .venv   # NOT `python3 -m venv` on macOS — Apple's default is 3.9
source .venv/bin/activate
pip install -e '.[full]' --group dev   # --group needs pip 25.1+
scripts/test-fast
```

That runs the fast local lane without a Pi, mic, or speaker. The audio
I/O, network calls, and systemd surfaces are mocked in the default suite.
Before publishing substantial work, run `scripts/test-merge` — see
[Tests](#tests) below for what it runs.

CI on Ubuntu replays the committed lock with
`uv sync --locked --extra full --group dev --group openwakeword-onnx`.
Without a cache it installs `libasound2-dev` first, because `pyalsaaudio` is
built from source.
The `openwakeword-onnx` group lock-covers the ONNX-only openWakeWord helper packages
(`requests`, `tqdm`). After the exact sync, CI installs
only `openwakeword==0.6.0` itself with `--no-deps`, mirroring the Pi
installer's ONNX-only setup.

The settings pages run without a speaker: start
`.venv/bin/python -m jasper.web --port 18772` and open
`http://127.0.0.1:18772/sound/eq/` (`PAGES` in `jasper/web/__main__.py` lists
the other paths). The landing page, the `/sound/` and `/assistant/` hubs and the
measurement pages are not on this server, so links to them give a 404. The parts
that `jasper-control` feeds (volume, microphone, system data) stay empty there.

Hardware-only work (audio playback, the AEC bridge) is covered by
[docs/quickstart.md](../docs/quickstart.md), which walks
from blank SD card to working speaker, and [docs/bringup.md](../docs/bringup.md)
(optional setup and troubleshooting).

## How to land a PR

1. **Branch from main**: `git checkout -b your-name/short-description`
2. **Write the change + tests** that run without hardware. A scenario under
   `tests/voice_eval/regression/` must name a new voice tool (a test checks
   that). Running the scenario is optional: it opens a paid session.
3. **Run the local test lane**: `scripts/test-fast`. For non-trivial
   work, also run the full Python merge lane: `scripts/test-merge`.
   Use `ruff check .` and `mypy` for explicit Python static-check spot
   runs. For JS or Rust edits, run the matching fast lint gate:
   `scripts/check-js-syntax.sh` or `scripts/check-rust.sh`.
   `pre-commit run --all-files` covers the Python and static-JS checks
   locally.
4. **Push and open a PR** against `main`. Fill in the template.
5. **No direct pushes to main** — even one-line fixes go through PR.

### Branch protection

`main` is protected: the required GitHub Actions check is `ci`. It
**must pass before any PR can merge**, every review conversation
must be resolved, force-pushes and branch deletion are blocked, and the
rule is enforced for admins too — so nobody, including the maintainer, can
merge into a red `main`. Strict/up-to-date branches are off. There is no
required reviewer at the GitHub level: green `ci` plus resolved
conversations is what branch protection enforces mechanically.
[AGENTS.md's review policy](../AGENTS.md) adds a tiered check on top that
GitHub does not enforce: most changes get one `/code-review` pass with
owner triage; a diff touching the non-negotiables also gets
[/adversarial-review](../.claude/commands/adversarial-review.md) and its
blockers fixed before merge
([ADR-0001](../docs/adr/0001-operating-model-reset.md)).

- **CI lanes.** `ci` is an always-reported aggregate that fails closed. It
  covers the lane that `scripts/ci-classify.py` selects: `docs` for a change of
  documents only, otherwise the full farm. That script owns the rule.
- **Adding a test that reads a doc?** `tests/repo/test_ci_classifier.py`'s docs
  guard auto-discovers any test whose source names or globs a `*.md` path and
  fails until it is registered in `DOCS_TEST_FILES`. The guard is a subset
  assertion, so over-registering is safe. A reader that reaches a document
  through a non-literal pattern (for example `path.rglob("*")`) is invisible
  to it and must be added by hand with a note saying why.
- **Emergency override.** Do not leave `main` unprotected. If the `ci` aggregate
  itself is broken, require the inner checks instead, then diagnose:

  ```sh
  gh api -X PUT repos/<owner>/<repo>/branches/main/protection \
    -H "Accept: application/vnd.github+json" --input - <<'JSON'
  {"required_status_checks":{"strict":false,"contexts":["pytest (0)","pytest (1)","pytest (2)","pytest (3)","python policy","shell","js","rust"]},
   "enforce_admins":true,"required_pull_request_reviews":null,
   "restrictions":null,"allow_force_pushes":false,"allow_deletions":false,
   "required_conversation_resolution":true}
  JSON
  ```

## Tests

[docs/testing-tooling.md](../docs/testing-tooling.md) lists the test and
measurement tools by question. Read it before you write one.

- **Where a test goes** — in the folder of `tests/` that has the name of its
  package: `tests/<package>/`, and `tests/active_speaker/<step>/` for the tuning
  engine. `tests/install/` holds the installer and deploy tests, and
  `tests/repo/` the guards of the repository itself. Only shared helpers and
  `conftest.py` stand directly in `tests/`; a `test_*.py` there fails.
- **Fast local lane** (`scripts/test-fast`) — default for humans and AI
  agents while iterating. Runs `ruff`, `lint-imports`, a small set of guards, and
  the tests of each changed file: for a module, the tests that import it, the
  tests that have its name, and the tests in its folder that reach it through a
  helper. A module without a test of its own gets its whole folder. It is a
  selection, not the suite.
- **Python merge lane** (`scripts/test-merge`) — required green before
  merge through the full `ci` lane. No SDK auth or network. Runs the
  `lint-imports` layers contract and then the lenient, baselined `mypy`
  gate (pyproject.toml config) as steps before pytest, then the
  hardware-free suite in parallel (paid `tests/voice_eval` is never collected
  by default). A call with arguments runs pytest alone.
  Full CI's `pytest` job runs this lane in four shards. Each takes one of the
  slowest test files, and then every fourth file in path order.
- **Static checks** — CI's `python policy` job runs `ruff check .`,
  `lint-imports`, `mypy` and `python3 scripts/docs-linkcheck.py` (a dead local
  Markdown link fails) once. `pre-commit` also runs ruff. Existing type debt is
  baselined; a new error fails.
- **Rust gate** — `scripts/check-rust.sh` owns the pinned-toolchain formatting
  and Clippy pass for the whole workspace, on Linux and on macOS; use it before
  you push a Rust edit. The `rust` CI job runs it, then the Rust unit tests,
  which need Linux, when a Rust surface changes and on every `main` push.
- **Static JavaScript gate** (`scripts/check-js-syntax.sh`) — CI runs
  `node --check` plus the JS harnesses listed in the `js` job.
- **Shell gate** (`bash -n` plus `shellcheck --severity=warning`) — CI checks
  every shell file under `deploy/` and `scripts/`.
- **Voice-eval suite** (`pytest tests/voice_eval/regression/`) —
  opens **paid** real-time LLM sessions, so no CI job runs it. Read
  [`tests/voice_eval/README.md`](../tests/voice_eval/README.md) and AGENTS.md
  non-negotiable 7 first.
- **Hardware tests** — `sudo /opt/jasper/.venv/bin/jasper-doctor --probe` on
  the Pi after a deploy.

## Code style

- Python 3.13 — the deployed interpreter, the `requires-python` floor,
  and the only one CI runs.
- Lint with `ruff check .` and type-check with `mypy`. Do not run a
  tree-wide `ruff format` as drive-by cleanup; formatting the whole tree is a
  separate, deliberate PR.
- Rust code is `rustfmt`-formatted and Clippy-clean at default lint
  levels with `-D warnings`. Do not enable broad Clippy groups
  (`pedantic`, `restriction`) as a drive-by tightening.
- Static browser modules should pass `scripts/check-js-syntax.sh`.
- Match the surrounding style. Don't refactor working code that
  isn't part of your change.
- Web setup pages follow the shared wizard conventions — shared
  CSRF helpers, checkbox-based toggles, and no generated inline JS for
  untrusted device/network metadata.

## Documentation

[docs/README.md](../docs/README.md) is the index. Read the
[README](../README.md) first, then [AGENTS.md](../AGENTS.md), which holds the
working rules for people and AI agents.

## Working on a sensitive subsystem

A few subsystems have explicit design constraints that aren't
obvious from the code alone. If you're proposing changes here,
read the current references and relevant ADRs first.

- **AEC / mic pipeline.** Mic capture feeds machine learning (openWakeWord and
  speech models), never people: optimize for recognition, not naturalness.
- **Voice provider abstraction.** New providers go through the
  `LiveConnection` / `LiveTurn` protocol; don't add
  provider-specific branches outside `jasper/voice/`.
- **The XVF3800 mic chip.** **Never call `SAVE_CONFIGURATION`**
  — documented brick hazard on certain firmware versions.
- **Voice prompting.** `SYSTEM_INSTRUCTION` and tool docstrings
  are sensitive to model-specific RLHF biases.

## Reporting bugs / suggesting features

Use the templates in `.github/ISSUE_TEMPLATE/`. The bug template asks
for hardware, environment, and the relevant `jasper-doctor` output —
"the voice doesn't work" is hard to help with; "wake fires but
session ends with 0 input_tokens" is actionable.

## Code of conduct

This project follows the [Contributor Covenant 2.1](CODE_OF_CONDUCT.md).
Be kind, assume good faith, and remember this is someone's hobby
project that others are trying to build on top of.

## License

Apache 2.0. See [LICENSE](../LICENSE). By contributing you agree your
contributions will be licensed under the same.

First-party JTS source is Apache-2.0. The existing tree was swept with
the two-line SPDX header (`SPDX-FileCopyrightText` + `SPDX-License-Identifier:
Apache-2.0`, in the language's comment style) via `reuse annotate`, so
**new first-party files should carry the same header** to stay
consistent. Do not add JTS SPDX headers to vendored, generated, model,
data, or third-party files: those need an explicit entry in
[LICENSE-third-party.md](../LICENSE-third-party.md) or, if REUSE is enabled
later, a scoped `REUSE.toml` annotation instead. No CI gate enforces the
header — it is a hygiene convention, not a blocking check. The bulk
header commit is listed in
[`.git-blame-ignore-revs`](../.git-blame-ignore-revs) so `git blame` skips
it; enable it locally with
`git config blame.ignoreRevsFile .git-blame-ignore-revs`.

## Where to start

- **First-timer**: read README.md, then pick something from
  [PLAN.md](../PLAN.md). Open an
  issue first to discuss approach before coding.
- **Returning**: scan open PRs and `git log --since="2 weeks ago"`
  for active workstreams, so that two people do not change one subsystem.
