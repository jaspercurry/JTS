# ADR-0463: The Skill is the tuning agent's reading order; `jts-tune docs` is its door on the speaker

- **Date:** 2026-12-10
- **Status:** Accepted
- **Supersedes:** ADR-0204 §3 (the tiered operator documents and their reading order; ADR-0460 superseded it in part)
- **Amends:** ADR-0460 §8 (the Skill's tool page and bounds page are not generated: `--help` and `schema` own them)

## Context

ADR-0204 gave the tuning agent four operator documents (playbook, runbook, methodology, doctrine) and a reading order. Measured with `scripts/tuning-token-count.py` (issue #6400): before this change a fresh agent read about 31,858 tokens from a fresh start to its first checked document, and most of that was the four documents.

The documents mix three things:

- judgment (how to read a spread, when a dip is a null, what to ask the person);
- recipes that code can compute;
- command syntax, which `--help` and `schema` already own. The copy in prose went stale each time a verb changed.

ADR-0460 decided that the agent reaches tuning through one CLI and one Agent Skill.

## Decision

1. **The know-how lives in one Agent Skill folder**, `jasper/skills/jts-tuning/`. `SKILL.md` has under 200 lines: the roles, the loop, the hard limits, the verbs in one table, the order of stages, how to work with the person, when to stop. One reference file per topic is read on demand.
2. **In: judgment. Out: anything code can check or compute.** If code can compute it, it is a tool answer and not a paragraph. The Skill names verbs by purpose. Flags live in `jts-tune <verb> --help`. The document's rules and limits live in `jts-tune schema`. The Skill holds no generated copy of either.
3. **One source, two doors.** The folder ships inside the `jasper` package, so the text on a speaker always matches the code on it. An agent that supports skills loads the folder. Any other agent reads the same files with `jts-tune docs` (the list) and `jts-tune docs <name>` (one file). `docs <name>` prints the file as it is: a document is not an answer, so it is not wrapped in JSON.
4. **The copied prompt is about ten lines**: the speaker, one call (`jts-tune docs skill`), then `jts-tune status`. It lists no document paths.
5. **There is no reading order.** `status` lists no documents.

## Consequences

- The token count to the first checked document falls to about 7,618 tokens.
- The four operator documents, their install lines and the tool-menu generator are deleted in a following change. That change edits an install lib, so it needs the owner's go.
- One test pins that the Skill's verb table names exactly the verbs that the parser has. A new verb adds its row.
- Cut from the 2026-12-09 design sketch: the generated `tools.md` and `document.md`. `--help` and `schema` are their owners. A generated copy needs a generator, a CI pin and a new generation in every verb change, and it is a second place to read the same fact.
