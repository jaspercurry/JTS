# ADR-0465: A tuning call's base is the applied tune, else the declared tune

- **Date:** 2026-12-10
- **Status:** Accepted

Part of the tuning toolbox rebuild (issue #6400).

## Context

Every tuning document is composed on a base tune, and every run plays one. Four pieces of code decided what
"the base" is, and they did not agree:

- a run: the applied tune; when nothing is applied, the declared tune (the tune that the speaker's declaration
  and design give), which the run banks;
- a document (`fit`, `check`, `save`): a tune named with `--base`; else the applied tune only;
- `apply --reset`: the applied tune only;
- `status`: its own display of the two.

On a new speaker nothing is applied. The first round measures on the declared tune. The first `fit` then refused
("there is no applied candidate"), and its next call was `status`: a loop. A full-range speaker is never asked to
save a tune on the web page, so it always hit this. An active speaker hit it unless the person pressed "Save to
speaker" before the first round. When the person saved after the first round, every round read as stale, though
the sound had not changed.

A fresh agent on a test rig found this. The first session of a new speaker had a dead end.

## Decision

1. **One rule.** The base of a tuning call is: the tune named with `--base`; else the applied tune; else the
   declared tune.
2. **One owner.** One function gives that answer. Runs, documents, `apply --reset` and `status` read it.
3. **`status` says which.** The base in `status` carries its source: `applied` or `declared`.
4. **The same tune is the same base.** A round that was measured on the declared tune stays current when that
   same tune is then saved or applied. A round goes stale when the tune under it changed, not when a record
   appeared.

## Why

- The run already used this rule. A document about a round must be composed on the tune that the round measured.
- The person's walk: plug in the microphone, measure, fit, check, apply. No step on a web page stands between
  a first round and a first tune.
- One owner per concern.

## Consequences

- From the first round on, `fit`, `check`, `save` and `apply` have a base. The person saves nothing on the web
  page first.
- "There is no applied candidate" stops being a refusal of `fit`, `check` and `save`. A document call refuses for
  its base only when no declared tune can be made (for example an active speaker with no ready design); that
  refusal names the person's step.
- The web page's "Save to speaker" stays. It is no longer a condition of the CLI.
- The hard limits do not move. `apply` goes through the same graph doors as before.
- Rounds banked before this change keep their old stale marks; there is no migration (no backward support).
