# Audit archive

A report in this directory is a frozen snapshot: findings pinned to the
audited SHA and the re-verification date, never edited to reflect later
work. A report that is not the current baseline and that no ADR or live document
cites leaves the tree; its row then links to the commit that still holds it
(ADR-0528). The ledger of open findings lives in GitHub issues labelled `audit`
plus one `audit-<date>` label per run, tracked on that run's tracking
issue. Evidence trails (per-agent reports, tarballs, diffs) go on the
tracking issue, or a release asset pinned to the audited SHA (ADR-0284) —
never committed to this directory.

A report may carry at most one dated landing note as its final appendix,
written once when the audit's lane closes and never refreshed. It is not a
status field: it names PRs and measured figures at one date, and points at
the tracking issue for anything current.

| date | audited SHA | scope | report | tracking issue | evidence | status |
|---|---|---|---|---|---|---|
| 2026-08-25 | `9fcda9ee5` | whole-repo deep audit, ~79 subagents | [2026-08-25-deep-audit.md](2026-08-25-deep-audit.md) | — | — | superseded |
| 2026-09-05 | `2d571e6b8` | whole-repo quality review, ~65 subagents | [2026-09-05-codebase-quality-review.md](https://github.com/jaspercurry/JTS/blob/29041389e15c2fe327d1d72e4d68ee522013f502/docs/audits/2026-09-05-codebase-quality-review.md) | #4786–#4812 (15 individual rows + 12 theme umbrellas) | `docs/codebase-quality-review-2026-09-05/`, deleted in a follow-up PR | superseded |
| 2026-09-05 (voice) | `8777cff19` | voice loop (wake→turn→TTS) audit | ledger deleted in #4784 | #4777–#4783 (its open rows) | not committed | superseded |
| 2026-09-09 | `53a883808` | whole-repo deep audit, 114 agents | [2026-09-09-deep-audit.md](https://github.com/jaspercurry/JTS/blob/29041389e15c2fe327d1d72e4d68ee522013f502/docs/audits/2026-09-09-deep-audit.md) | #4775 | release tag [`audit-evidence-2026-09-09`](https://github.com/jaspercurry/JTS/releases/tag/audit-evidence-2026-09-09) | superseded |
| 2026-09-11 | `c364bce19` | tech-debt paydown lane — 165 open issues across the 3 prior audits re-verified, then executed across 5 waves | [2026-09-11-tech-debt-lane.md](https://github.com/jaspercurry/JTS/blob/29041389e15c2fe327d1d72e4d68ee522013f502/docs/audits/2026-09-11-tech-debt-lane.md) | `#4939` | `https://github.com/jaspercurry/JTS/releases/tag/tech-debt-lane-evidence-2026-09-11` | landing report |
| 2026-09-18 | `63914527e` | speaker-measurement path review (refusals, program × layout matrix, SoC/SSOT), 3 agents | [2026-09-18-measurement-path-review.md](https://github.com/jaspercurry/JTS/blob/29041389e15c2fe327d1d72e4d68ee522013f502/docs/audits/2026-09-18-measurement-path-review.md) | #5384 | per-agent reports on #5384 | scoped review |
| 2026-09-21 (jts3) | `88551523d` | smoke test of the speaker setup pages on jts3, from a reset to a saved base; browser only, no measurement | [2026-09-21-jts3-commissioning-smoke.md](https://github.com/jaspercurry/JTS/blob/29041389e15c2fe327d1d72e4d68ee522013f502/docs/audits/2026-09-21-jts3-commissioning-smoke.md) | — | not committed | findings fixed in the 2026-09-22 (jts3) run |
| 2026-09-22 | `3ebdd1b7f` | codebase-health refresh — 5 read-only Codex investigators (root+docs, platform god files, duplicates + local imports, reconciler/deploy family, cartography); fixes built and merged the same night | [2026-09-22-codebase-health-refresh.md](https://github.com/jaspercurry/JTS/blob/29041389e15c2fe327d1d72e4d68ee522013f502/docs/audits/2026-09-22-codebase-health-refresh.md) | #5521 | investigator reports + ledger as comments on #5521 | superseded |
| 2026-09-22 (jts3) | `c3140f0ea` | the simplified speaker setup flow, checked on jts3; the original tune restored | [2026-09-22-jts3-speaker-setup-cleanup.md](https://github.com/jaspercurry/JTS/blob/29041389e15c2fe327d1d72e4d68ee522013f502/docs/audits/2026-09-22-jts3-speaker-setup-cleanup.md) | #5470 (installer finding) | not committed | landing report |
| 2026-09-22 (toolbox) | `7111e55d0` | agent toolbox and tuning-structure review ("REW for agents") — 6 read-only Claude reviewers (REW research, toolbox, refusals, tuning structure, tuning duplication/dead code/prose, platform); fixes built and merged the same night and next day (56 PRs) | [2026-09-22-toolbox-and-structure-review.md](https://github.com/jaspercurry/JTS/blob/29041389e15c2fe327d1d72e4d68ee522013f502/docs/audits/2026-09-22-toolbox-and-structure-review.md) | #5658 | reviewer reports as comments on #5658 | scoped review (tuning) |
| 2026-09-23 | `bdba966e4` | platform cleanup review — 6 Claude + 3 Codex read-only investigators outside the tuning zone; fixes built and merged the same night in 7 batch PRs | [2026-09-23-platform-cleanup-review.md](https://github.com/jaspercurry/JTS/blob/29041389e15c2fe327d1d72e4d68ee522013f502/docs/audits/2026-09-23-platform-cleanup-review.md) | #5642 | investigator reports + second-vendor reviews as comments on #5642 | scoped review (platform) |
| 2026-10-02 | `2290b8924` | cleanup and ownership review — 6 read-only investigators with conductor verification | [2026-10-02-cleanup-review.md](https://github.com/jaspercurry/JTS/blob/29041389e15c2fe327d1d72e4d68ee522013f502/docs/audits/2026-10-02-cleanup-review.md) | [#6159](https://github.com/jaspercurry/JTS/issues/6159) | — | scoped review (cleanup) |
| 2026-10-02 (measurement) | `084638bc7` | measurement program audit — sweeps, probe bursts and hold time per tuning program on jts3 (#6113 runs 2–3), 12 findings; read-only | [2026-10-02-measurement-program.md](2026-10-02-measurement-program.md) | [#6227](https://github.com/jaspercurry/JTS/issues/6227) | per-round counts as a comment on #6227 | scoped review (tuning) |
| 2026-12-08 | `8e7cc62d8` | whole-repo cleanup review — 19 read-only investigators (mic and AEC, voice, six measurement lanes plus outside research, audio path, hardware and sources, control, web, CLI and doctor, Rust and C, deploy and CI, tests, docs and release, scripted cartography) with conductor verification | [2026-12-08-cleanup-review.md](2026-12-08-cleanup-review.md) | not yet filed | per-lane reports, to be attached to the tracking issue | superseded |
| 2026-12-09 | `d5431f0e2` | tuning toolbox research — how to organise the speaker-tuning tools for an AI agent (what is code and what is the model's job, the tool surface, the skill, a staged path); read-only: eight readers (four on code, four on the web) with conductor verification; no code changed, no sound played, nothing measured | [2026-12-09-tuning-toolbox-research.md](2026-12-09-tuning-toolbox-research.md) | — | — | research report (owner decisions of 2026-12-09 recorded in it) |
| 2026-12-14 | `bce4f4942` | cardioid research — how to set up an active front-and-back cardioid speaker with three channels per side from typed geometry (acoustic path around the cabinet, pattern factor, band, all-pass twins, what a microphone can and cannot read); read-only: six readers (three on code, three on the web) and three numeric models by the conductor; no code changed, no sound played, nothing measured | [2026-12-14-cardioid-from-the-cabinet-research.md](2026-12-14-cardioid-from-the-cabinet-research.md) | #6464 | model script `scripts/cabinet-model/box-path.py`; notes on #6464 | research report (decision: ADR-0479) |
| 2026-12-14 (architecture) | `a315eac91` | architecture review and cleanup plan — boundaries, one owner per fact, package hierarchy, the audio pipeline, the doctor as a diagnosis input, one resiliency protocol; read-only: eleven lanes (ten on code, one on the web), two claim checkers and one plan red-team, with conductor verification; no code changed, no test run, no sound played | [2026-12-14-architecture-review.md](2026-12-14-architecture-review.md) | #6485 | per-lane reports in the comments of #6485 | scoped review (architecture); plan |
| 2026-12-25 | `2e47a58c5` | whole-codebase review and cleanup plan — flows, features, structure, sound, self-repair, resource use, dead and double code, comments, tests; read-only: eighteen readers, each followed by a second agent that tried to refute the findings | [2026-12-25-whole-codebase-review.md](2026-12-25-whole-codebase-review.md) | [#6674](https://github.com/jaspercurry/JTS/issues/6674) | per-area reports on the tracking issue | current baseline |

## How to run the next one

1. Run [docs/DEEP-AUDIT-PLAYBOOK.md](../DEEP-AUDIT-PLAYBOOK.md) (`/deep-audit`).
2. Land one report file in this directory, named `<date>-deep-audit.md` or
   `<date>-<scope>-review.md`.
3. File one GitHub issue per surviving finding, labelled `audit` and
   `audit-<date>`. Do not add a status column to the report itself.
4. Attach the run's evidence tarball to the tracking issue, not to git.
5. Add a row to the table above and retire the prior baseline's status to
   `superseded`. Delete that report if nothing cites it (ADR-0528).
