# ADR-0460: The agent reaches tuning through one CLI and one Agent Skill

- **Date:** 2026-12-09
- **Status:** Accepted. Supersedes [ADR-0204](0204-per-tool-contracts-live-in-the-tool-the-operator-surface-is-tiered.md)
  §3 and §4. Supersedes (partial) [ADR-0393](0393-a-tools-catalog-row-is-the-source-of-its-help-and-its-menu-line.md)
  §4 (the menu's home) and §6 (the discovery verb), and
  [ADR-0387](0387-the-tuning-clis-answer-through-one-envelope.md) §1 (three CLIs become one).

## Context

A general AI agent tunes the speaker over SSH. JTS has no agent loop. At `9c290493b` the agent's
surface was 8 programs with 48 verbs, and four documents in a fixed reading order. A fixed script
(`scripts/tuning-token-count.py`) counts what a fresh agent must read before its first checked
document: 42,155 tokens, of which the four documents are 28,096. No id accepted a prefix, so the
agent copied 64-character fingerprints by hand. 333 of 374 refusal codes named a web page as the
next step, which an agent on SSH cannot use.

ADR-0204 §4 refused Skill packaging and said to revisit it "only with this program's own evidence".
The evidence is the 2026-12-09 research report (`docs/audits/2026-12-09-tuning-toolbox-research.md`)
and the count above. The owner decided on 2026-12-09: one CLI plus one Agent Skill. The plan is
[#6400](https://github.com/jaspercurry/JTS/issues/6400).

## Decision

1. **One program.** `jts-tune` is the only tuning program an agent calls. Every tuning job is one
   of its verbs: `status`, `plan`, `measure`, `wait`, `facts`, `view`, `schema`, `fit`, `check`,
   `save`, `apply`, `note`, `docs`, `setup`. A new job gets a new verb only when no verb can own
   it. An old program name or verb name gets no alias.
2. **No MCP server and no agent loop.** A server can be added later over the same functions, for
   an agent that has no shell.
3. **Small answers.** Every verb answers JSON on stdout through the one envelope
   (`jasper/cli/_refusal.envelope`, ADR-0387 §2-§5), in compact serialization. The default answer
   is the short one and aims below 2,000 tokens. `--detail` gives the long one. No answer is above
   25,000 tokens: a longer body goes to a file, and the answer names the file, its size and its
   hash.
4. **A next call.** Every answer carries `next`: a short list of `{call, why}`. A call in `next`
   runs as printed.
5. **Ids by unique prefix.** A verb accepts any unique start of an id. An ambiguous start is
   refused, and the refusal lists the matches. Code stores and compares full ids.
6. **A refusal names a number and a call.** A refusal answers
   `{status, reason, failed: {value, limit, unit}, next}`. `failed` is present when a number
   decided it. `next` names a call, never a web page.
7. **One Agent Skill holds the know-how.** It lives in `jasper/skills/jts-tuning/`: `SKILL.md`
   (under 200 lines) and reference pages. It is in the `jasper/` tree, so it reaches the speaker
   with the code and always matches the code's version. `jts-tune docs [name]` prints the same
   files for an agent with no skill support.
8. **The Skill holds judgment only.** What code can compute or check is a tool answer, not a
   paragraph. The tool page and the bounds page of the Skill are generated from the catalog rows
   and the contracts (ADR-0393 §1-§3 and §5 hold) and are pinned by the regeneration test.
9. **The reading order is deleted.** The four documents, `READING_ORDER` and the
   `reading_order` field of `status` go. The copied prompt names the speaker and one call.
10. **State is on the speaker.** `status` works out where things stand from the records. Nothing
    that must last lives in the agent's context or in daemon memory.

## Consequences

An agent learns one program and loads one page before it works. The token count to the first
checked document is the instrument for this decision; it is counted by the fixed script, with no
paid session. The campaign stays the evaluation (ADR-0192); the script is not an eval harness.

The decision lands in slices (#6400). Until the last slice merges, some verbs of the old programs
live inside `jts-tune` under their old verb names, and the four documents still exist.

Cost: every behaviour change to a verb must update the Skill page that teaches it. The Skill is
one more surface to review.

Rejected:

- A thin MCP server now: only an agent with no shell needs it, and both would call the same
  functions, so it can wait.
- Several programs behind one menu: the agent still learns 48 verbs and three answer shapes.
- One document per tool: the drift surface that ADR-0204 already refused.
