# Tuning toolbox research: how to organise speaker tuning for an AI agent

| | |
|---|---|
| Date | 2026-12-09 |
| Kind | Research report. No code was changed. No sound was played. Nothing was measured. |
| Commit read | `origin/main` = `d5431f0e2cf2f9ff4d9635ec4a7db8e0a388011f` (fetched 2026-12-08; still the tip when the work ended) |
| Out of date since | `origin/main` = `84957c76c` at 2026-12-09 22:59 UTC, 334 commits later. The cleanup lanes S-05, S-06, S-07, S-08, S-11, S-12 and S-13 are merged (about 14,000 lines deleted in the tuning area). Line counts and some duplicates in section 2 are now out of date. Check a claim at HEAD before you build on it. |
| Question | How should JTS organise the tools that let an AI help a person tune a speaker: linearization, crossover, room correction, bass extension, and later cardioid? Which parts are code, and which parts are the model's? |

**How the work was done.** Eight Opus readers helped: four read code, four read the web. Three more runs fetched pages again to check quotes. I checked each repo claim in this report at the commit above, by path and symbol, unless a mark says otherwise.

**Marks.**

- No mark: I checked it (code at HEAD, or the page fetched a second time).
- `[reader]`: one reader read the source. I did not check it again.
- `[snippet]`: seen in a search result only. Weak.
- `[derived]`: my own math. No source gives it in this form.
- `[inferred]`: a reading of code that no run has proved.

**Paths.** A file with no folder is under `jasper/active_speaker/`. `crossover_v2/…` means `jasper/active_speaker/crossover_v2/…`.

**Words.** "Model" = the AI agent (for example Claude Code). "Person" = the human in the room. "Code" = JTS software. "Hard limit" = one of the closed list in `AGENTS.md` (hearing, hardware, secrets, deploy, paid tests). "Taste rule" = a rule in code that is a judgment call and not a hard limit (for example "no boost above Q 8"). It is not the person's taste in sound; that lives in the preference EQ.

---

## 1. Summary

### The short answer

1. **JTS already does what Anthropic advises.** There is no agent loop in JTS. A general agent uses JTS command-line tools over SSH. Keep this.
2. **"Do not build your own agent" is about the loop.** Anthropic calls the loop the harness. The same sources say what to build in its place: tools, skills, context and checks. That is the JTS job.
3. **The idea is right. The cut is wrong in four places.**
   - Too many tools: 51 verbs in 8 programs.
   - Too much reading: 4 documents, about 28,000 tokens, before the first useful call.
   - Answers too big: `status` is about 8,000 tokens and `packet.json` is about 40,000 tokens. Claude Code cuts a tool answer at 25,000 tokens.
   - The line between code and model is not where the doctrine puts it. Code refuses safe choices on taste rules. The model copies numbers by hand.
4. **The audio method mostly agrees with prior art.** Three things do not: the cardioid seed (A-01), the fixed timing band (A-08) and the filter Q estimate (A-05). All three were known.
5. **One clear lesson from every room-correction product:** code fits the filters; the user sets the goal (target curve, frequency range, boost limit). JTS does it the other way round in the room stage: the model places filters by hand and code holds five taste thresholds.

### The picture in three lines

- **The model is the sound engineer.** It plans, diagnoses, decides and explains.
- **Code is the instruments and the calculator.** It measures, does the math, and stops unsafe things.
- **The person is the hands and ears.**

One more rule: **predict what is linear, measure what is not.** Section 5.1 has the detail.

### Correction after the owner's review (2026-12-09)

The first draft said a target curve was missing from the room stage. That was wrong. JTS already splits the work in two, on purpose:

- **Correction** (linearization, crossover, room): the target is flat.
- **Taste** (bass, warmth, tilt): the preference EQ, a separate layer. Code: `jasper/sound/profile.py` (a stock curve, five simple bands, up to 8 parametric bands). Page: `/sound/eq/`. Doctrine: `docs/measurement-loop-doctrine.md:40`.

A flat correction plus a taste curve gives the same result as one target curve. The split is better: the person can change taste with no new measurement. So this report no longer asks for a target curve in a tuning stage. One gap stays: the tuning agent has no tool that edits the taste layer (`jasper-sound` has two verbs, `reconcile` and `render`).

### Keep

| Keep | Why |
|---|---|
| No agent loop in JTS | It is Anthropic's advice, and it is less code. |
| One document in, one fingerprint out (`judge` → `compose` → `apply`) | One door. Easy to check. Easy to undo. |
| One session door and one apply door | The hard limits sit below them, each in one function. |
| The three roles: person moves the microphone, code measures, model proposes | Matches `docs/measurement-loop-doctrine.md` and all prior art. |
| `--help` as the contract, and the generated tool menu (ADR-0204) | One source of truth. It cannot drift from the code. |
| `judge --preview` (predict before you play) | It is the model's pass/fail check. Anthropic asks for exactly this. |
| Facts with units | Already the habit in the packet. |

### Change

| # | Change | Size |
|---|---|---|
| 1 | One command-line tool with about 12 verbs in place of 51 | Mostly renames and merges |
| 2 | Small answers by default (aim: under 2,000 tokens), more on request | Output shaping |
| 3 | One Agent Skill in place of the 4-document reading order | Re-cut of text that exists. Needs an ADR that replaces ADR-0204 §4. |
| 4 | Policy refusals become advisories with numbers. Refusals stay for three reasons only: shape, hard limit, record integrity. | Deletes code |
| 5 | Code does the arithmetic: trims, delay, ids, re-fits. The model gives a goal ("brief"), code fits to it. | Moves constants into inputs |
| 6 | An error names the agent's next call, not a web page | Text |
| 7 | One record per take, per round, per applied tune | Cleanup lane S-05 already starts it |
| 8 | One delay estimator, one filter-list parser, one trim solver | Merges (S-08, S-09) |

### Recommended structure

```
measure (code + person) → facts (code) → brief (model) → fit (code)
      → check + predict (code) → choose (model + person) → apply (code) → verify (code + person)
```

One package, one CLI, one skill. Hard limits stay where they are now. Section 6 has the tables.

### Two decisions for the owner

**Decision 1. How does the agent reach the tools?**

- **A (my pick): one CLI plus one Agent Skill.** The agent already has a shell. A CLI is what Anthropic's own Claude Code guide names first. The skill carries the know-how.
- B: A, plus a thin MCP server over the same functions. Only needed for agents with no shell (a chat app on a phone).

Pick A now. B can be added later with no rework, because both call the same functions.

**Decided by the owner on 2026-12-09: A.**

**Decision 2. What happens when the model's choice breaks a taste rule (not a hard limit)?**

- **A (my pick): code allows it and reports the numbers** (an advisory).
- B: code refuses, as today.

Pick A. It is what the doctrine says in §5, and what "no nanny" means. No hard limit changes.

**Decided by the owner on 2026-12-09: A.** Code allows the choice and shows the numbers. Refusals stay for shape, hard limit and record integrity.

### Cardioid in five lines

- The pair take already measures the front-to-rear time difference (`jasper/audio_measurement/rear_evidence.py` `arrival_gap_ms`).
- The seed does not use it. It uses the ruler (`jasper/active_speaker/rear_seed.py`).
- A scientific cardioid has **one measured input** (the time `T`) and **one choice** (the pattern ratio `r`).
- All else follows: delay = `r·T`, the band from `T`, the level from the same take, the same filters on both woofers.
- The proof is one take with the cabinet turned 180°, at least 2 m away, in open space. A microphone 0.1 m behind the cabinet cannot show a null. Section 6.8 has the method.

### What only a hardware session can settle

See section 7.2. The main items: `T` on the new cabinet, the pattern proof, how close a software prediction is to a real take, whether small answers and a skill really cut tokens and wrong calls, and four audit findings that need real takes (A-03, A-05, A-07, A-10).

---

## 2. How it is set up today

### 2.1 The pieces

**The agent.** JTS has none. The speaker page gives the person a prompt to copy (`jasper/active_speaker/tuning_handoff.py` `build_tuning_handoff_prompt`). The person pastes it into a general agent. The agent then works over SSH. There is no MCP server, no Agent Skill and no API tool definition for tuning.

**The tools.** Eight programs, 51 verbs `[reader count; I checked the 34 catalog rows]`:

| Program | Verbs | Job |
|---|---|---|
| `jasper-round` | 11: `status`, `list`, `show`, `presets`, `run`, `trial`, `placed`, `stop`, `wait`, `apply`, `reset` | Runs and apply |
| `jasper-crossover-prescriber` | 4: `status`, `contract`, `judge`, `compose` | The document |
| `jasper-round-views` | 22 sub-commands | Analysis views |
| `jasper-audition`, `jasper-declare-geometry`, `jasper-mic-calibration`, `jasper-basic-profile`, `jasper-angle-capture` | 3, 2, 4, 1, 1 | Setup |
| `scripts/cabinet-model/` | 3 laptop scripts | Cabinet model |

Every call needs `sudo /opt/jasper/.venv/bin/<program>`. Answers are JSON on stdout. Exit codes are 0 (ok), 1 (refused), 2 (unreadable), 3 (write failed) (`jasper/cli/_refusal.py`).

**The reading.** Four documents in a fixed order (`jasper/active_speaker/tuning_docs.py` `READING_ORDER`):

| Document | Size |
|---|---|
| `docs/tuning-playbook.md` | 55,709 bytes |
| `docs/tuning-operator-runbook.md` | 33,371 bytes |
| `docs/tuning-methodology.md` (optional) | 16,344 bytes |
| `docs/measurement-loop-doctrine.md` (optional) | 7,815 bytes |
| Total | 113,239 bytes, 1,336 lines, about 28,000 tokens |

**Answer sizes** `[reader, from files of a 2026-10-02 session; the schema has moved since]`: `status` about 32 KB; `contract` about 41 KB; `catalog` about 19 KB; `judge` 4 KB (speaker) to 124 KB (bass); `packet.json` 148 to 183 KB; `index.md` 29 to 48 KB. A realistic session reads 50,000 to 65,000 tokens before its first `judge` `[reader estimate]`.

**The document.** One JSON file: `kind: jts_prescription`, `schema: 1`, `base`, `sections`, `rationale`. Seven sections: `driver`, `blend`, `alignment`, `topology`, `room`, `bass`, `rear_calibration`. A section that is left out keeps the base value. `judge` checks it. `compose` banks it and returns a fingerprint. `jasper-round apply <fingerprint>` loads it.

**The programs** (`jasper/active_speaker/measurement_programs.py:108-147`): `speaker` (sections `driver`, `blend`, `alignment`, `topology`), `rear` (`rear_calibration`), `bass` (`bass`), `room` (`room`). There are 10 presets and 14 layouts in `jasper/active_speaker/measurement_plans.json`.

**State.** Files under `/var/lib/jasper/`. Rounds: `active_speaker/campaigns/<id>/`. Session bundles: `active_speaker/sessions/<id>/`. Applied tune: `active_speaker_baseline_profile.json`. The live run is in daemon memory only (`jasper/web/correction_capture.py`), so a daemon restart loses it.

### 2.2 The map, stage by stage

| Stage | Where | Who decides today | Problems |
|---|---|---|---|
| **Capture** | `jasper/active_speaker/run_request.py` (`RunRequest`), `plan_run.py`, `crossover_v2/capture_dispatch.py`, `crossover_v2/admission.py`, `crossover_v2/wired_stimulus.py`, `jasper/audio_measurement/` | **Model:** program, layout or poses, repeats, candidates, level cap. **Person:** microphone, "placed", rig clear. **Code:** all else (3 sweeps per take, target 80 dB SPL at a spot and 74 dB SPL at a seat, retakes). | Two policy numbers can end a run: the retry cap (2 extra tries per pose, `MAX_EXTRA_ATTEMPTS_PER_POSITION`) and the 35 dB alignment-SNR rule. The SNR verdict ignores 24 to 27 dB of gating gain (A-07). The live run does not survive a daemon restart. |
| **Analysis** | `jasper/audio_measurement/program_analysis/`, `jasper/audio_measurement/gating.py`, `jasper/audio_measurement/deconv.py`, `jasper/audio_measurement/calibration.py`; `jasper/active_speaker/round_packet.py`; 22 views in `jasper/cli/round_views/` | **Code.** The model reads. | The packet is about 40,000 tokens. One take is written in about 10 places. Verdict words arrive pre-digested. There is no single confidence field. |
| **Linearization** | `speaker_fit.py`, `linearization_fit.py` (1,948 lines), `linearization_envelope.py`, `jasper/audio_measurement/peq.py`; door `crossover_v2/driver_prescription.py` (1,456 lines) | **Code** proposes a full fit (up to 8 filters). **Model** copies or edits it into `driver`. **Code** refuses at the door. | About 20 taste constants live in the fit (flat target, cut first, a compression-driver stage). The model must copy the whole chain by hand. In the 2026-10-02 session files it copied code's 10 filters unchanged `[reader]`. Q is read at the −3 dB width (A-05). The real fit is about 500 of 1,948 lines. |
| **Crossover** | Person declares it (`design_draft.py`). Model may pin `topology` (`fc_hz`, order). `crossover_v2/topology_prescription.py`, `crossover_v2/corner_admissibility.py`, `crossover_v2/corner_rank.py`, `crossover_v2/forward_model.py` | **Person** declares. **Model** may pin. **Code** forecasts (`judge --preview --vary`) and ranks. | The rank is one taste number (flat RMS). Code gives no directivity or excursion fact for the choice. Only Linkwitz-Riley orders 2, 4, 8 (`profile.py:62` `SUPPORTED_LR_ORDERS`). A corner above the woofer's declared band is refused (policy). |
| **Trims and blend** | `level_trim.py`; `jasper/audio_measurement/program_analysis/dispatch.py` `_build_candidate`; `crossover_v2/intervention.py` `resolve_trims_after_fit`; `crossover_v2/blend_prescription.py` | **Code** solves trims three ways. Composition uses the base tune's trims plus any `pinned_trim_db`. **Model** writes blend filters. | Three trim solvers. The contract text says "the trim is re-solved every round"; with `base: "saved"` I see no path that does it `[inferred; open check 7.2]`. Blend is cut-only with at most 2 filters (policy). Three blend constants are dead. |
| **Timing and polarity** | Six producers (see 2.3). `candidate_parts.py` `resolve_alignment` | **Code** commits, in this order: a document pin, the saved timing, a confident summed-capture fit, else the base. **Model** may pin. | Six methods for one number. The scoring band is fixed at 1.2 to 5 kHz (`crossover_v2/summed_alignment.py:133`, A-08). A pin outside the declared window is refused (policy; a delay cannot harm hardware). `timing_next_action` decides "measure again" by a 3× noise rule. |
| **Room** | `jasper/audio_measurement/room_limits.py`, `jasper/audio_measurement/room_boundary.py`; `crossover_v2/room_views.py`, `crossover_v2/room_prescription.py`, `crossover_v2/room_analysis.py`, `crossover_v2/room_grade.py` | **Code** gives a seat median, spread, features and limits. It proposes **no** filters. **Model** writes every filter (`sides`). **Code** fixes the ceiling (250 to 500 Hz, default 350 Hz) and the target (flat). | The split is upside down: the model places bells by hand, code holds the taste. Boost admission is five thresholds (`admit_boost`). The target is flat by design; taste is a separate layer. Three seats 0.3 m apart act as one point below about 150 Hz (A-03). 400 Hz to the gate floor has no owner (A-04). |
| **Bass extension** | `jasper/active_speaker/bass_fit.py`, `measurement_bass.py`, `crossover_v2/bass_prescription.py`, `jasper/bass_extension/dynamic.py`, `jasper/bass_extension/dynamic_graph.py` | **Code** fits the box (corner, Q) from a take. **Model** writes the Linkwitz transform and the compressor numbers. | Sealed box assumed; nothing declares it (A-10). No excursion or amplifier model on the speaker. The model does the compressor-threshold arithmetic by hand. The fit allows Q up to 3.0 but the door refuses Q above 1.5. No boost size limit at the door. |
| **Cardioid** (frozen) | `rear_seed.py`, `rear_fit.py`, `rear_calibration.py`, `crossover_v2/rear_preview.py`, `rear_compare.py`, `crossover_v2/rear_views.py`, `jasper/audio_measurement/rear_evidence.py` | **Code** seeds from the declared spacing. **Model** writes `rear_calibration` (three chains). | The measured time is never used for the delay (ADR-0325 §5). Filters sit on the rear only (A-01). The null is judged 0.1 m behind the cabinet (A-02). The model computes the pattern ratio by hand. Three rear designers exist. |
| **Apply** | `jasper/web/correction_crossover_v2_apply.py` `apply_candidate` → `dsp_apply.apply_dsp_config` → `CamillaController.set_config_file_path` | **Code.** The person says yes first (the copied prompt asks for it). | In good shape. No undo verb. The applied record holds duplicate copies (lane S-11b). |
| **Verify** | `jasper-round trial`; `crossover_v2/room_grade.py`; `jasper/audio_measurement/timing_verification.py`; the `candidates` view | **Code** gives numbers and some verdict words. **Model** decides. No automatic re-measure after apply (ADR-0444, ADR-0445, ADR-0449). | `regressed` uses a 0.1 dB threshold, far below seat spread. Verdict words stand in for numbers. |
| **Order and state** | `commissioning_coordinator.py` `next_program_action`; `jasper/cli/crossover_prescriber.py` `status_document` | **Code** names the next program. **Model** carries ids between calls. | No one file says where the session is. `status` is about 8,000 tokens. The model copies 64-character ids by hand. |

### 2.3 Where the design is tangled

**(a) Code makes the model's calls.** The doctrine gives these to the model. Code decides them today:

- The fit's target and style: flat, cut first, 8 filters, Q up to 8 (`linearization_fit.py`).
- Which room boosts are allowed: at least 3 positions, dip 3 to 10 dB, width at least 1/6 octave, presence at least 0.7 (`jasper/audio_measurement/room_limits.py` `admit_boost`).
- The room ceiling. The model cannot set it.
- Boost Q above 8 on a driver (`DRIVER_MAX_BOOST_Q`; its own comment says "a POLICY ceiling").
- The best crossover corner (`crossover_v2/corner_rank.py` `rank_corners`: one metric).
- "Measure timing again" (`timing_next_action`) and "which program is next" (`next_program_action`).
- The cardioid pattern: `SUPERCARDIOID_RATIO = 0.6` is a constant in `rear_seed.py`.

**(b) The model does code's work.**

- It copies the fit's filters into a full chain, role by role.
- It copies ids: 12-character round ids, 64-character fingerprints, set ids.
- It works out the compressor threshold, the cardioid pattern ratio, and the level change between a preview and a trial (playbook recipes).
- It turns room features into filters by hand, then tries again with `--vary`.
- It must know which round type each preview needs, and which flags to pass (`--attest-rig-clear`, `--wait --timeout 3600`, `--keep-timing`).
- It reads about 28,000 tokens to learn all this.

**(c) The same job is done more than once.**

| Job | Count | Where |
|---|---|---|
| Driver delay | 6 | GCC-PHAT pairs; flat-sum search; summed-capture fit; saved timing; reverse-null landscape (view only); model pin |
| Driver trim | 3 | `level_trim.py`; `_build_candidate`; `resolve_trims_after_fit` |
| Filter-list parser | 3 | driver, blend, room doors |
| Dip finder | 3 | room persistence; `admit_boost`; `seat_figures._deepest_dip` |
| Rear designer | 3 | `rear_seed.py`; `rear_fit.py`; `scripts/cabinet-model/rear-design.py` |
| "Where am I" | 2 | `jasper-round status`; `jasper-crossover-prescriber status` |
| Program order and role text | 4 | copied prompt; `status.reading_order`; playbook; runbook |
| "+6 dB" boost cap | 4 constants | `ROOM_MAX_FILTER_BOOST_DB`, `ROOM_MAX_TOTAL_BOOST_DB`, `MAX_CHAIN_BOOST_DB`, `MAX_COMPARE_TRIM_DB` |

**(d) The documents do not agree.**

- `docs/tuning-playbook.md:12` says the model "does not direct an active measurement". The doctrine and the runbook say the model chooses the experiments.
- The copied prompt and `status.reading_order` give two different ways in.
- 381 refusal codes exist (`crossover_v2/refusal_copy.py`). 340 of them point to the web page `/sound/speaker/crossover/` as the next step `[reader count]`. An agent on SSH cannot use that.
- `status` reports the path of an `agent_notes.md` file (`round_view_artifacts.py:319`). No document tells the agent to write it.

**(e) Names that mislead.** `crossover_v2/` is the whole tuning engine (89 files, 26,344 lines). `correction_*` in `jasper/web/` is the tuning run host. `baseline_*` is the applied tune. `tournament_*` layouts are one to three poses at the mark. Three things are called "session".

### 2.4 What open cleanup work will change

Open pull requests at the commit read:

- #6330 (lane s11a): deletes dead and old code in `jasper/audio_measurement/`. Line counts here will drop.
- #6329 (lane s11c): drops four uncalled POST routes, the DAC re-pin and the `/sound/bass/` page. The model's surface does not change.

Planned lanes (`.audit/briefs/S-LANE-ORDER.md` in the cleanup worktree) that touch this report:

| Lane | Effect on this report |
|---|---|
| S-05 one take record | Does the first third of section 6.3. |
| S-06 gate | The reflection detector goes. The gate comes from the declared geometry only. |
| S-07 `linearization_fit.py` | Cut to the core fit. Section 6 assumes this. |
| S-08 receipts and parsers | One filter-list parser. |
| S-13 comment history | The 22% prose in the engine goes. |

Not planned, so still open after the cleanup: S-09 (one delay estimator; marked as an owner decision), S-14 (rename and split of `crossover_v2`; plan only), and the method findings A-03, A-04, A-07 to A-10. A-05 was fixed and then reverted on the same day (commit `26855e53a`): reading Q at half gain made the full boost fit overshoot on merged dips. It needs a new design.

---

## 3. What Anthropic's guidance says

### 3.1 What "do not build your own agent" really says

The claim comes from a talk, "Don't Build Agents, Build Skills Instead", and from posts in 2026. Read with care, it says:

- Do not build a new agent **loop** for each field. A general agent is good enough.
- Put your effort into what the loop needs from you: **skills** (know-how), **tools** (access), **context** (the right facts at the right time) and **checks**.
- Anthropic keeps one exception: "For agents that require full customization, this approach makes sense."

JTS wants "software that empowers an AI to help people tune their speakers". That is the recommended side of the line.

### 3.2 The guidance, topic by topic

| Topic | What it says | Source |
|---|---|---|
| Skills, not agents | General agents need field know-how as skills, not a new agent per field. Anthropic says it stopped building special agents and built skills. The four layers: "the loop reasons, the runtime executes, MCP connects, and skills guide." | [Talk](https://www.ai.engineer/talks/CEvIs9y1uog-agent-skills) `[reader]`; [Building agents with Skills](https://claude.com/blog/building-agents-with-skills-equipping-agents-for-specialized-work) (2026-01-22) |
| The loop is overhead | "For most organizations, maintaining a harness is overhead that doesn't differentiate their product." Put the work into "context management and domain expertise". | [Building with Claude Managed Agents](https://claude.com/blog/building-with-claude-managed-agents) (2026-06-10) |
| Loop parts go stale | "every component in a harness encodes an assumption about what the model can't do on its own". When a new model lands, strip the parts that no longer help. | [Harness design for long-running apps](https://www.anthropic.com/engineering/harness-design-long-running-apps) (2026-03-24); [Scaling Managed Agents](https://www.anthropic.com/engineering/managed-agents) (2026-04-08) |
| Lean on the model | Three patterns: use what the model knows; ask what you can stop doing; set boundaries with care. | [Harnessing Claude's intelligence](https://claude.com/blog/harnessing-claudes-intelligence) (2026-04-02) |
| Simple first | "we recommend finding the simplest solution possible, and only increasing complexity when needed." A workflow is a fixed code path. An agent directs its own steps. | [Building effective agents](https://www.anthropic.com/engineering/building-effective-agents) (2024-12-19) |
| Tools: how many | "More tools don't always lead to better outcomes." Join small tools into task-level tools. If an engineer cannot say which tool fits, the agent cannot. | [Writing effective tools](https://www.anthropic.com/engineering/writing-tools-for-agents) (2025-09-11); [Context engineering](https://www.anthropic.com/engineering/effective-context-engineering-for-ai-agents) (2025-09-29) |
| Tools: what an answer holds | "return only high signal information". Use names a person can read, not raw ids. Offer a `response_format` (concise or detailed). Claude Code limits a tool answer to 25,000 tokens. An error must say how to fix the call, not give a code or a traceback. | [Writing effective tools](https://www.anthropic.com/engineering/writing-tools-for-agents) |
| Skills: the form | A skill is a folder: `SKILL.md`, extra files, scripts. It loads in three steps: name, then body, then files at need. "Keep the SKILL.md body under 500 lines". "Keep references one level deep". It is an open format. | [Agent Skills post](https://www.anthropic.com/engineering/equipping-agents-for-the-real-world-with-agent-skills) (2025-10-16) `[reader]`; [Skill best practices](https://platform.claude.com/docs/en/agents-and-tools/agent-skills/best-practices); [agentskills.io](https://agentskills.io) |
| Skills: how much freedom | Match freedom to risk. Low freedom (an exact script) where a step is fragile. High freedom (plain guidance) where many ways are valid. Scripts must handle errors, not pass them to the model. | [Skill best practices](https://platform.claude.com/docs/en/agents-and-tools/agent-skills/best-practices) |
| Skill or MCP | "If you're explaining how to do something, that's a skill. If you need Claude to access something, that's MCP." | [Skills and MCP servers](https://claude.com/blog/extending-claude-capabilities-with-skills-mcp-servers) (2025-12-19) |
| CLI or MCP | "If that system has a CLI, that's usually the easiest way in." "For systems without a CLI, there's MCP." | [Claude Code best practices](https://code.claude.com/docs/en/best-practices.md) |
| Context | Find "the smallest possible set of high-signal tokens". Load at need, by light ids such as file paths. "bloated tool sets" are a common failure. | [Context engineering](https://www.anthropic.com/engineering/effective-context-engineering-for-ai-agents) |
| Big data stays out | Process big results in code, not in the context. Example: "from 150,000 tokens to 2,000 tokens". | [Code execution with MCP](https://www.anthropic.com/engineering/code-execution-with-mcp) (2025-11-04) |
| Many tools | A tool-search layer pays off above about 10 tools `[reader]`. Give "1-5 examples per tool". | [Advanced tool use](https://www.anthropic.com/engineering/advanced-tool-use) (2025-11-24) |
| State | Keep state in files and logs, outside the context. Keep the always-loaded part small. A progress file lets a fresh context go on. "Because the session log sits outside the harness, nothing in the harness needs to survive a crash." | [Components of agent memory](https://www.anthropic.com/engineering/components-of-agent-memory) (2026-11-06); [Long-running agents](https://www.anthropic.com/engineering/effective-harnesses-for-long-running-agents) (2025-11-26); [Scaling Managed Agents](https://www.anthropic.com/engineering/managed-agents) |
| Limits | "Actions that require a security boundary are natural candidates for dedicated tools." Hard-to-undo actions "can be gated by user confirmation". "If something has to happen every time, make it a hook, a deny rule, or a managed setting." | [Harnessing Claude's intelligence](https://claude.com/blog/harnessing-claudes-intelligence); [Claude Code best practices](https://code.claude.com/docs/en/best-practices.md) |
| Checks | "Give Claude something it can run that comes back pass or fail." The loop is: gather context, act, verify. | [Claude Code best practices](https://code.claude.com/docs/en/best-practices.md); [Agent SDK post](https://claude.com/blog/building-agents-with-the-claude-agent-sdk) (2025-09-29) `[reader]` |
| Agent SDK | The same loop and tools as Claude Code, as a library, with a headless mode. Use it to put the agent inside a product. | [Agent SDK overview](https://code.claude.com/docs/en/agent-sdk/overview.md) `[reader]` |

### 3.3 What it means for JTS

**CLI, MCP, skill, or a mix?** A mix of two: a **CLI** for access and a **skill** for know-how.

- The agent has a shell and SSH. JTS has a CLI. Anthropic names the CLI first.
- An MCP server would hold the same functions. It only helps an agent with no shell. Add it when that agent exists.
- The four tuning documents are "explaining how to do something". By Anthropic's own rule that is a skill.

**How many tools, and at what level?** About 12, each one a step a tuning engineer would name: "what is the state", "measure", "read the facts", "fit", "check", "apply". Not 51, and not one per view. Twelve also stays under the size where a tool-search layer is needed.

**What should a tool answer hold?**

- The facts for the next choice, with units and spread. Nothing else by default.
- A `--detail` switch for more.
- Short ids that a person can read. Code keeps the long ones.
- A size limit. Today `packet.json` (about 40,000 tokens) and a bass `judge` (124 KB) are over Claude Code's 25,000-token limit.
- On refusal: the reason, the number that failed, and the next call to make.

**Where does state live?** On the speaker, in files. Not in the model's context and not in a prompt. `status` builds "where am I" from the records each time. A short notes file lets a new session go on where the last one stopped.

**How does a general agent drive a session with no JTS loop?**

- The agent's own loop does it: read state, act, check.
- `status` gives a short `next` list. These are hints with reasons, not orders.
- `wait` is a tool. The person joins by a link, moves the microphone, and listens.
- The hard limits are inside the speaker's code, below every door. They do not rely on the agent's settings, because the agent is not the safety system.
- `apply` is one tool of its own. The skill tells the model to get the person's yes first. A tune can be undone, so a prompt-level yes is enough.

**"Loop parts go stale" is the nanny rule.** Each guard that is not a hard limit encodes a guess that the model will choose badly. `AGENTS.md` already says a new guard needs an end date. Anthropic says the same about its own loop.

### 3.4 Where the guidance has moved

- 2024: "start with LLM APIs directly". 2025 to 2026: use the ready loop; put the work into skills and context.
- 2025: MCP first `[reader's reading of the sources]`. Now: CLI first where one exists, skills for know-how, MCP for access with no shell.
- Early: many small tools. Then: few task-level tools. Now: a shell, a file system and code, with dedicated tools for gated actions.
- Context limits are looser with 1,000,000-token windows, but the advice to load at need stays.

I did not read the multi-agent research post or the MCP specification site.

### 3.5 The earlier JTS decision

JTS studied this on 2026-08-31 and wrote ADR-0204 (`docs/adr/0204-per-tool-contracts-live-in-the-tool-the-operator-surface-is-tiered.md`). It decided:

1. Per-tool contracts live in `--help`. **Still right.**
2. The tool menu is generated and pinned by CI. **Still right.**
3. Tool output is data, never authority. **Still right.**
4. "No Claude-Code-Skill packaging for the tuning flow", to be looked at again "only with this program's own evidence". **Time to look again.**

What is new since then:

- The program now has its own numbers: about 28,000 tokens of reading, 50,000 to 65,000 tokens before the first `judge`, two ways in that do not agree, and a session where the model copied code's fit unchanged.
- The skill format became an open standard with wide support.
- A skill here adds no machinery. It is the same text, cut into one short entry file and one file per stage, loaded at need.

What is not proved: no side-by-side test of "skill" against "four documents" has been run. Section 7.2 lists that test.

---

## 4. What prior art says about the audio side

### 4.1 Measurement

| Topic | What prior art does | Automatic, or the user's call | How it fails | JTS today |
|---|---|---|---|---|
| Sweep and deconvolution | One long exponential sweep, then deconvolve. Distortion lands apart from the linear response. "Each doubling of the sweep length improves S/N by almost 3 dB." Farina: one long sweep beats the average of many short ones `[reader]`. | Automatic in every tool. The user picks length and level. | Averaging sweeps on two clocks. Pre-ringing from a band-limited inverse. A long sweep heats a tweeter. | 3 sweeps per take (woofer 4 s, tweeter 3 s, summed 6 s). The inverse floor is fixed (A-06, done). JTS repeats short sweeps to get a spread; Farina prefers one long sweep. Both are defensible. |
| USB microphone clock | A USB microphone is its own clock. REW corrects it with an acoustic timing reference. The VituixCAD guide says USB microphones are "not recommended" for timing work `[reader]`. | Automatic once set up. | Lost timing between takes. | Microphone-only (ADR-0200). All drivers sit in one capture, so they share one clock. Same idea as REW's reference. |
| Gating | Cut the response before the first reflection. The lowest valid frequency is about 1 ÷ gate length, and the error is still "about 2 dB" there. A normal room gives 5 to 6 ms: about 200 Hz, true only from about 400 Hz. | Automatic from geometry. The user judges odd cases. | Trust in data near the floor. A window cut inside a reflection. | Gate from the declared geometry. Trusted floor at 2.5 ÷ gate length (`jasper/audio_measurement/gating.py` `TRUSTED_FLOOR_MULTIPLIER`). Stricter than the usual rule. Good. |
| Below the gate floor | Near-field take at the cone (Keele). Add a baffle-step model. Splice to the far-field curve in the overlap, by hand, "especially 300…600 Hz" `[reader]`. | The sum and the model are automatic. The splice point is the user's. | No overlap in a small room. A forgotten baffle step. | A near-field preset exists (`nearfield/each`). There is no splice. 400 Hz to the gate floor has no owner (A-04). |
| Seat averaging | Average power over positions, never complex values. Sonos: a 45 s walk; "we don't use the phase information". Dirac: points at least 30 cm apart. Trinnov: 3 to 5 points. Genelec: 4. Neumann: 7. SoundID: 37 (these five `[reader]`). | The combine is automatic. The user places the microphone. | Points too close act as one point. | Median, in dB, of 3 seats 0.3 m apart (`crossover_v2/room_views.py` `room_median`). At 150 Hz, 0.3 m is 0.13 wavelength: nearly one point (A-03). |
| Microphone level | A calibration file per serial number, tied to 94 dB SPL. Users report sensitivity off by 1 to 2 dB `[snippet]`. | Automatic. | A gain change with no matching sensitivity change. | Calibration per serial number. The sign bug is fixed (A-11). |
| Uncertainty | SNR, headroom, repeat takes, smoothing. Toole asks for about 1/20 octave to see resonances. I found no published "dB per cm of microphone move". | Shown, seldom used. | One take read as truth. | Repeat spread and seat spread exist. No band on a curve, bin by bin. |

Sources: [REW: making measurements](https://www.roomeqwizard.com/help/help_en-GB/html/makingmeasurements.html); [Farina, AES 122](https://angelofarina.it/Public/papers/226-AES122.pdf) `[reader]`; [Audio Precision: measurements in ordinary rooms](https://www.audioprecision.com/blog/loudspeaker-acoustic-measurements-in-ordinary-rooms); [VituixCAD measurement guide](https://kimmosaunisto.net/Software/VituixCAD/VituixCAD_Measurement_ARTA.pdf) `[reader]`; [ProSoundWeb: near and far field](https://www.prosoundweb.com/2019-top-20-20-working-in-tandem-combining-near-and-far-field-measurements/) `[reader]`; [Sonos Trueplay](https://tech-blog.sonos.com/posts/trueplay-spectral-correction/).

### 4.2 Speaker correction and crossover

- **EQ the speaker from gated or anechoic data.** Speaker resonances are minimum phase: a matched cut fixes both level and ringing `[reader]`.
- **Room curves above the transition are not a target.** Toole puts the transition at "200 to 300 Hz" in small rooms. Above it, peaks and dips from reflections are "non-minimum-phase phenomena that are not correctable by minimum-phase equalization". "Equalization cannot repair faulty loudspeaker directivity." ([Toole 2015](https://linkwitzlab.com/Toole-Room%20calibration.pdf))
- **Listeners prefer** a smooth response with full bass and a gentle downward tilt. Thin or bright curves score worst ([Olive 2009](https://seanolive.blogspot.com/2009/11/subjective-and-objective-evaluation-of.html) `[reader]`).
- **Filter width.** The standard biquad formulas measure a peaking filter's bandwidth "between midpoint (dBgain/2) gain frequencies" ([RBJ cookbook](https://www.w3.org/TR/audio-eq-cookbook/)). CamillaDSP uses these formulas `[reader]`. So A-05 is right: read Q at half the gain, not at −3 dB. Vendors do differ on this ([Rane note 167](https://ranecommercial.com/legacy/note167.html) `[reader]`).
- **Crossover target.** The target is the acoustic slope: driver times filter. A fourth-order Linkwitz-Riley pair is in phase and −6 dB each at the corner ([Linkwitz](https://www.linkwitzlab.com/filters.htm) `[reader]`).
- **Driver delay: three ways.** (1) Arrival difference in one capture. (2) Reverse-polarity null: invert one driver, step the delay, keep the deepest notch at the corner. (3) Match the measured sum. Practice: the impulse gives a first guess, then the phase or the sum is checked `[reader, partly snippet]`.
- **Delay pitfalls.** The null repeats each period: pick the one the geometry allows. A low-passed impulse peaks late. A deep null proves a match at one frequency only.
- **Where to put the corner.** The sources I read give no number. It is judgment: tweeter strain against woofer beaming.

JTS agrees on the target (LR4), on gated data, and on the sum as the proof. JTS differs in having six delay producers, a fixed scoring band (A-08) and the −3 dB Q (A-05).

### 4.3 Room correction products

| Product | Code does | The user sets | Built-in limits | Source |
|---|---|---|---|---|
| REW | Sweep, level check, **filter fit to a target** | Target, house curve, match range, max boost (per filter and overall), smoothing | "it is usually best to limit filters to low frequencies (less than 200 Hz or so)". Boost Q is limited so the filter's decay stays near 500 ms. A null "cannot be restored ... by any amount of EQ". | [EQ window](https://www.roomeqwizard.com/help/help_en-GB/html/eqwindow.html); [minimum phase](https://www.roomeqwizard.com/help/help_en-GB/html/minimumphase.html) |
| Dirac Live | Gain and delay, a suggested target, **mixed-phase filters** | Positions and spacing, target points, the range edges ("curtains") | Boost at most 10 dB; narrow nulls never filled `[snippet]` | [Dirac help](https://helpdesk.dirac.com/en/dirac-room-correction/How-many-positions-do-I-need-to-measure-a82) `[reader]` |
| Audyssey | Clustered multi-point, **inverse filter** | Curve mode; in the editor app: upper limit and target | Not published | [Patent US8005228](https://patents.google.com/patent/US8005228) `[reader]` |
| Trinnov | Position, level, delay, **filters to a target** | Mode, max boost (default 6 dB), max cut (default −10 dB), filter range (default 20 to 300 Hz), target, point weights | As set. Changing boost is "for trained professionals" `[reader]`. | [Optimizer manual](https://www.trinnov.com/site/assets/files/1696/opt_refman_05_12_18_pro_sd.pdf) |
| SoundID Reference | 37-point capture, weighted average, **inverse curve** | Target, filter mode, headroom | Not published | [Sound On Sound review](https://www.soundonsound.com/reviews/sonarworks-reference-4-studio-edition) `[reader]` |
| DRC-FIR | A 14-step pipeline, **inverse filter** | Strength preset, target | About 6 dB max gain; dip limiting | [DRC docs](https://drc-fir.sourceforge.net/doc/drc.html) `[reader]` |
| Genelec GLM | Sweep, level, delay, **notches and shelves** | One point or four; manual edits | Mostly cuts. Boosts only for wide dips at 100 to 300 Hz `[snippet]`. | [SOS: GLM 4.2](https://www.soundonsound.com/reviews/genelec-glm-42) `[reader]` |
| Neumann MA 1 | 7 guided sweeps, a room-specific target, **filters** | Target tweak, 10 filters on the stereo sum | Not published | [SOS: KH150](https://www.soundonsound.com/reviews/neumann-kh150) `[reader]` |
| HouseCurve | Sweep check, **filter fit** | Range, max gain, cuts only, filter count, max Q, target | Min Q 0.5. Advice: above 300 Hz fix only wide regions; lower the target, do not boost. | [HouseCurve docs](https://www.housecurve.com/docs/tuning/equalization) `[reader]` |
| Sonos Trueplay | Walk capture, power average, **16 filters fitted** | Nothing | Per model. Amplitude only. | [Sonos tech blog](https://tech-blog.sonos.com/posts/trueplay-spectral-correction/) |
| Multi-Sub Optimizer | **Global search** over sub filters, to about 200 Hz | Filter set, limits, range | As set | [MSO](https://www.andyc.diy-audio-engineering.org/mso/html/index.html) `[reader]` |
| CamillaDSP | Nothing. It is the engine. | All | `volume_limit` | [CamillaDSP](https://github.com/HEnquist/camilladsp) `[reader]` |

**What every product does.** Code plays the sweep, checks the level, joins the positions and **fits the filters**. The user chooses the **target** and places the microphone. No product asks the user to place each filter.

**Rules the vendors treat as physics:**

- Do not fill narrow nulls.
- Prefer cuts. Limit boost by headroom and cone travel.
- Limit Q, more for boosts than for cuts.
- Correct below about 200 to 300 Hz. Above that, only broad trends.
- Average over positions.

**Choices the products expose as taste:** target tilt, bass shelf, upper limit of the correction.

### 4.4 Bass extension

- **Linkwitz transform.** It cancels the box's own corner and Q and sets new ones. Linkwitz's example box has a corner at 55 Hz with Q 1.21; the target is 6 dB down at 19 Hz with Q 0.5. It works "provided the driver has adequate volume displacement capability and power handling" ([Linkwitz](https://www.linkwitzlab.com/filters.htm)). It is for a sealed box.
- **Cone travel.** For the same loudness, travel rises 4 times per octave down (12 dB per octave) `[snippet; standard physics]`.
- **Vented boxes.** Below the port tuning the cone is unloaded. A high-pass below tuning is normal. A sealed-box transform does not fit `[snippet]`.
- **Level-dependent bass.** One published design moves a high-pass corner with level, to hold "approximately equal excursion ... over a useful range of levels" ([Patent US8019088](https://patents.google.com/patent/US8019088) `[reader]`). Smart amplifiers use a driver model to predict travel and limit ahead `[snippet]`.
- **Judgment that stays:** the target corner against travel and amplifier voltage; the limiter threshold; pumping, judged by ear.

JTS has the same shape: a CamillaDSP `LinkwitzTransform`, a compressor on the boost path only, and a −1 dBFS limiter. JTS differs in three ways: it assumes a sealed box and nothing declares the box type (A-10); it has no travel or voltage model; and the box fit from an in-room take scatters (corner 96 to 102 Hz, Q 1.03 to 1.88 between runs at one seat, per the playbook `[reader]`).

### 4.5 Active cardioid

**Theory in three lines** `[derived]`; the numbers are in section 6.8.

- Two sources on one axis. The rear plays the front signal inverted and late.
- The pattern depends on one ratio: `r` = electrical delay ÷ acoustic travel time between the sources. `r = 1` is a cardioid (null straight back). `r = 0.58` is a supercardioid. `r = 0` is a dipole.
- The pair loses output at low frequency: 6 dB per octave. That costs headroom.

**Products.**

| Product | Cardioid band | Fixed at the factory | Set in the room | Source |
|---|---|---|---|---|
| Kii Three | "a cardioid radiation all the way down to around 50Hz" | Level and delay of the side and rear woofers | A boundary control, "Free" to "Corner", 16 steps. At least 8 cm from the wall. No auto calibration `[reader]`. | [Sound On Sound](https://www.soundonsound.com/reviews/kii-audio-three) |
| Dutch & Dutch 8c | Above 100 Hz, by the cabinet itself: rear radiation down "by over 15 dB" | The passive cardioid and the crossovers (LR4 at 1250 Hz) | Place it 10 to 50 cm from the wall. Below 100 Hz the two rear woofers play in phase and use the wall. Then EQ from an in-room measurement. | [8c manual](https://kmraudio.com/cdn/shop/files/8c-manual-English-november-2019.pdf) |
| Genelec W371A | About 60 Hz up `[reader]` | A set of modes | The calibration picks the mode from the room measurement: flat with no notching, continued directivity, or less wall reflection. | [Genelec W371](https://www.genelec.com/w371) |
| d&b cardioid sub array | "a fraction more than an octave" | Phase and level, in an amplifier preset; geometry fixed by the cabinet | Nothing. "minimum rejection of 15 to 20 dB to the rear". At least 60 cm from walls. All other channel settings identical. | [d&b TI 330](https://www.dbaudio.com/assets/products/downloads/ti/dbaudio-technical-information-ti-330-1.4-en.pdf) |
| EAW, Meyer (pro arrays) | Sub band | None, or a preset | The processor computes settings from the spacing; the user trims at a microphone behind `[reader]`. | [EAW](https://eaw.com/directional-subwoofer-arrays-a-practical-approach/) `[reader]` |

**The pattern in the products.** Home products fix the cardioid at the factory, in free space. The room step sets boundary EQ only. No home product asks the user to tune the delay. Pro arrays start from the geometry and trim at a microphone behind.

**Field practice.**

1. Measure each driver alone, same microphone, one clock.
2. Put the microphone where the null must be, in the far field. "near field measurements of a gradient array are not valid, due to proximity effect."
3. "adjust delay, level and the individual EQ for the rear woofer, so that both magnitude and phase response overlay as closely as possible". Then "invert the polarity to the rear woofer".
4. Match the phase slope over the whole band, not one frequency `[reader]`.
5. A filter on one branch goes on the other too.
6. Last, EQ at the listening seat.

Steps 2, 3 and 6 are from [Shirk, "Do-it-yourself cardioid sub"](https://www.prosoundtraining.com/2010/03/10/do-it-yourself-cardioid-sub). Measured results in the field are 12 to 15 dB front to back `[reader]`.

**Where the sources differ:** which microphone position defines the time (front or behind); whether the level ratio is 1 or found by trial; whether the pair is a cardioid over its whole band (Kii, to 50 Hz) or only above a corner (Dutch & Dutch, 100 Hz).

### 4.6 An AI that chooses the filters

I found no established prior art.

- One paper maps text to two tone controls. It uses no measurement ([arXiv 2601.09448](https://arxiv.org/abs/2601.09448) `[reader]`).
- A few hobby MCP servers let an AI drive REW. One has 27 tools and states no limits ([koltyj/REW-mcp](https://github.com/koltyj/REW-mcp) `[reader]`).
- No product and no reviewed paper has an AI choose measured speaker or room filters.

So JTS has no model to copy here. The split must come from the products (4.3) and from first principles (section 5).

### 4.7 Where the audio sources disagree

- **Room phase correction.** Dirac and Trinnov do it by default. Sonos refuses it. A Dirac contact calls it risky away from the measured points `[reader]`.
- **Boosting dips.** Genelec now adds wide boosts at 100 to 300 Hz `[snippet]`. Its older text says why dips are not boosted. HouseCurve says to lower the target.
- **Target.** DRC-FIR defaults to flat. HouseCurve, Sonos and Olive say flat sounds bright or thin `[reader]`.
- **One point or many.** Trinnov wants 3 to 5 points even for one seat. Toole accepts cuts at one seat for room modes. Dirac warns that points too close over-correct `[reader]`.

### 4.8 JTS against prior art

| Topic | Prior art | JTS at HEAD | Verdict |
|---|---|---|---|
| Who fits room filters | Code, in every product | The model, by hand | Change: code fits to the model's brief |
| Room target | The user's choice in nearly every product | Flat in the room layer; taste is a separate layer (`jasper/sound/profile.py`) | Same result. Keep. Give the agent a tool for the taste layer. |
| Room upper limit | The user's choice in most (Trinnov default 300 Hz; REW "less than 200 Hz or so") | Code sets it: 250 to 500 Hz, default 350 Hz | In the family. Make it a choice, with data. |
| Max room boost | Trinnov 6 dB default; DRC about 6 dB; REW user-set | 6 dB per filter and 6 dB total | In the family. Make it a brief input. |
| Filling nulls | Never | Dips over 10 dB refused | Right physics. Should be a fact plus an advisory. |
| Seat combine | Power average | Median of dB | Close. A median resists one odd seat. State which is used. |
| Speaker EQ data | Gated or anechoic | Gated, strict floor | Agrees |
| Crossover target | LR4, acoustic | LR4 | Agrees |
| Driver delay | One estimate plus one check | Six producers | Merge |
| Bass shape | Transform plus limiter | Same | Agrees; add travel and voltage facts |
| Cardioid tuning | Factory, free space, measured | Seed from a ruler, judged at 0.1 m | Change (6.8) |

**The audit findings A-01 to A-11 against prior art.**

| Finding | What prior art says | State at HEAD |
|---|---|---|
| A-01 Seed is not a gradient pair; filters on the rear only | Both branches must carry the same filters (d&b: identical settings). Match magnitude and phase, then invert (Shirk). | Open. Frozen. Confirmed in `rear_seed.py`: the front chain is empty. |
| A-02 Null judged 0.1 m behind | "near field measurements of a gradient array are not valid". At 0.1 m the rear woofer is 12.7 dB louder than the front; a perfect cardioid dips only 2.3 dB there `[derived]`. | Open. Frozen. `measurement_plans.json` `rear_behind`. |
| A-03 Boosts admitted on 3 seats 0.3 m apart | Dirac: at least 30 cm. Trinnov: vary height and distance. Diffuse-field correlation at 0.3 m is about 0.89 at 150 Hz `[reader's arithmetic]`. | Open. `ROOM_BOOST_MIN_POSITIONS = 3`, no spacing term. |
| A-04 400 Hz to the gate floor has no owner | Near-field take plus baffle-step model, spliced at 300 to 600 Hz. | Open. |
| A-05 Q read at −3 dB | The cookbook reads width at half gain. | Open. Fix landed and was reverted the same day. |
| A-06 Inverse floor tilts wide sweeps | Farina: regularise, small inside the band. | **Fixed** (`jasper/audio_measurement/deconv.py` `DEFAULT_EPSILON_RELATIVE = 5e-4`). |
| A-07 SNR verdict ignores gating gain | Sweep gain is about 3 dB per doubling. The gating gain is real but I found no source for the number. | Open. Needs real takes. |
| A-08 Timing band fixed at 1.2 to 5 kHz | The band belongs around the corner. | Open. `crossover_v2/summed_alignment.py:133`. `overlap_band_hz(fc)` already exists in `jasper/audio_measurement/comparison_bands.py`. |
| A-09 Rear score uses a 10 ms window at 160 to 250 Hz | A 10 ms window is valid from about 100 Hz, with about 2 dB error there; JTS's own floor rule (2.5 ÷ gate length) gives 250 Hz. | Open. Frozen. |
| A-10 Bass assumes a sealed box | The transform is a sealed-box tool. Vented needs a different treatment. | Open. |
| A-11 Calibration sign default | — | **Fixed** (`jasper/audio_measurement/calibration.py`: no default). |

---

## 5. The line between code and model

### 5.1 The paradigm in plain words

*Added after the owner's review on 2026-12-09.*

**The goal.** A person who likes audio, but is no expert, plugs a microphone into the speaker. An AI helps them make the speaker sound good, fast, with few microphone moves.

**Three roles.**

| Who | Is | Does |
|---|---|---|
| The model | The sound engineer | Plans, diagnoses, decides, explains |
| Code | The instruments and the calculator | Measures, does the math, stops unsafe things |
| The person | The hands and ears | Moves the microphone, listens, says yes before a change |

**The model's six jobs.**

1. **Plan the session.** Pick the fewest microphone spots that answer the question.
2. **Diagnose.** Does a bump come from the driver, the cabinet, the room, or a bad take? This is the main expert skill.
3. **Decide what to fix and what to leave**, and how much boost to spend.
4. **Review the calculator's filters.** Drop one, change one, or ask for a new fit.
5. **Check the prediction against a real take.** If they differ, find out why.
6. **Talk to the person.** Turn "boomy" into a change. Explain in plain words. Say when to stop.

**What the model does not do.** It does not work out exact filter numbers (Hz, Q, dB) from a table of data. Once the goal is set, that is math with one right answer. In the 2026-10-02 session files the model copied code's 10 filters with no change `[reader]`. The retyping added nothing.

**The model still owns the prescription.** The fit is the model's calculator. The model says what to fix, what to leave, and how hard to push. Code returns the numbers. The model reviews them, edits them if it wants to, and signs the document. A person who uses "match response to target" in REW works the same way.

**Where JTS is today.**

| Stage | State | What is off |
|---|---|---|
| Linearization | Nearly right | Code proposes a fit and the model reviews it. But the model cannot say "fit again and leave that dip". It must retype the chain. |
| Crossover | Nearly right | Code forecasts and the model chooses. The rank gives one winner on one number. |
| Room | The wrong way round | Code proposes no filters. Code holds the rules for which dips may be boosted. The model types each filter. |
| Bass, cardioid | Partly | The model does arithmetic from playbook recipes. |

**Predict what is linear. Measure what is not.**

A filter is plain math on the signal. So:

- After one take of each driver alone at a spot (one clock, with phase), code can compute what any filter set gives at that spot. No new take is needed. This exists: `judge --preview --vary` over a grid (`jasper/cli/crossover_prescriber.py`) and the forward model (`crossover_v2/forward_model.py`). The speaker program previews `driver`, `blend` and `topology`. The room program previews `bass` and `room`. The rear program previews `rear_calibration` (`measurement_programs.py`).
- A real take of a config is needed for three things only:
  1. What changes with loudness: cone travel, amplifier clipping, distortion, the bass limiter.
  2. A spot that has no take yet.
  3. One confirm take of the final config.
- Both halves exist. A run can play several configs at one spot (`run_request.py` `RunRequest.candidates`). Code reports predicted minus measured as facts, with no verdict (`crossover_v2/forward_model.py` `predicted_minus_measured_db`).

The routine at each microphone spot:

```
measure each driver once → try many configs in software
      → play 2 or 3 finalists for real → confirm the winner
```

The model's call at each step: "Can I answer this from the takes I have, or do I need a new take?"

Not proved: how close a prediction is to a real take on the owner's hardware (7.2, item 13).

**Stage by stage.**

| Stage | The model's call | Predict or measure |
|---|---|---|
| Linearization | Which bumps belong to the driver (fix) and which to the cabinet edge or the take (leave). How much boost to spend. | Predict. One confirm take. |
| Crossover | Corner and slope, inside the tweeter's declared limits. Tweeter strain against woofer beaming. | Predict the sum. Measure distortion for 2 or 3 finalists. |
| Bass extension | How low, against how loud | Predict the boost shape. Measure loud, and listen, for the limits. |
| Cardioid | The pattern. What to do at the low edge. | Predict at measured spots. Prove once in open space (6.8). |
| Room | Which peaks are room modes (cut). Which dips are nulls (leave). How high in frequency to go. | Predict. One confirm take. Listen. |
| Taste | Turn the person's words into a change in the preference EQ | Listen |

**The crossover today.** The person declares the corner and the slope at setup (`design_draft.py`). The model may change both in `topology` (`fc_hz`, `order`). The slope is Linkwitz-Riley at 12, 24 or 48 dB per octave. Code refuses a corner below the tweeter's declared floor and a slope below the declared minimum. Linearization then has up to 8 filters per driver (`driver`) and up to 2 cut filters around the corner (`blend`).

**Microphone spots for a full tune** `[proposal; no session has tested it]`.

| Spot | Layout that exists | Serves |
|---|---|---|
| 1 m on axis | `speaker_mark` | Linearization, crossover, timing |
| 15 mm and 30 mm from the woofer cone | `nearfield_woofer` | Bass box corner and Q. The response below the gate floor. |
| The seat: 3 spots | `seat_express` (30 cm apart; see A-03) | Room, bass check, cardioid check |
| Open space, 2 m or more, cabinet turned | None yet | Cardioid proof, once per cabinet design |

One rule keeps the count low: **take everything a spot can give in one visit.** At the seat, one visit takes the base, rear on, rear off and the bass finalists.

**Two ways to use it** `[proposal]`. The tools are the same.

- **Default path.** The person says "make it sound good". The model runs the stages in order with code's defaults. It stops only for a microphone move and for a yes before each apply.
- **Tinker path.** The person asks why, or asks for another trade ("a lower crossover", "more bass depth"). The model changes the brief and shows the cost.

**Taste.** The correction stages aim at flat. Taste lives in the preference EQ (`jasper/sound/profile.py`, page `/sound/eq/`). The model's job there is to turn the person's words into a change. The tuning agent has no tool for that layer today.

### 5.2 The rule

Ask four questions, in this order.

| # | Question | Owner |
|---|---|---|
| 1 | Can it hurt hearing or hardware, or break a record? | **Code.** A hard limit. The list is closed (`AGENTS.md`). |
| 2 | Does it have one right answer, given the data? | **Code** computes it. The model never does this arithmetic. |
| 3 | Does it depend on the goal, on taste, or on weighing doubtful evidence? | **Model.** Code gives the facts, a default, and the cost of each option. |
| 4 | Does it need hands, eyes or ears in the room? | **Person.** |

Three rules follow.

- **A refusal has one of three reasons:** shape (the DSP cannot do it, or the document is malformed), a hard limit, or integrity (the document does not match the evidence it names). All else is an **advisory**: allowed, with the number shown.
- **Code may propose.** A proposal is data. It has no authority. ADR-0204 already says this.
- **The model gives a goal ("brief"). Code fits to it.** A brief is a band, a few limits, and a list of features to fix or to leave. The model may still type explicit filters when it wants to.

Why this rule and not another:

- **Prior art:** in every product, code fits and the user sets the target and the limits (4.3).
- **Anthropic:** exact scripts where a step is fragile; plain guidance where many ways are valid (3.2).
- **The doctrine:** code computes and executes; the model judges; the person handles the room.

Four shapes to avoid:

1. Code that vetoes on taste (a nanny).
2. A model that does arithmetic or copies numbers.
3. A model used as a state machine: it carries ids and remembers the order.
4. A verdict word with no number behind it.

### 5.3 The line, stage by stage

"Today" marks what exists. "New" marks what is missing.

**Capture**

- **Code hands over:** the plan cost (takes, minutes); the level it found (dB SPL at the microphone, fader dB); for each take, kept or not, with the number that decided it (SNR in dB per band, clip, clock drift in ppm); the gate (ms) and the trusted floor (Hz). Today, except that the SNR must count the gating gain (A-07).
- **Model chooses:** which stage to measure; layout or poses; repeats; which tunes to compare; a level cap (0 dB or below); when there is enough data.
- **Person:** places the microphone, says "placed", keeps the room quiet.
- **Hard limits:** the SPL stop (the declared ceiling, at most 85 dB SPL; `crossover_v2/wired_stimulus.py`); the driver cap in dBFS (`program_admission.py`); fader at most 0 dB; `volume_limit` 0.0.
- **Stays as an execution bound:** the retry cap. It is not a taste rule. It should end the pose, and end the run only when the first level check fails.

**Linearization**

- **Code hands over:** the gated curve per driver with its trusted band; repeat spread (dB) per band; position spread; H2 and H3; a default fit; the effect and the headroom cost of each filter; the predicted result with a spread. Today, except the cost per filter and the predicted result on a `speaker/mark` round (new).
- **Model's brief:** band; max boost (dB); cuts only or not; features to leave alone; how many filters. The target stays flat.
- **Hard limits:** no boost on the tweeter below its declared protection floor; per-driver trim at most 0 dB; the total charge inside the program headroom (40 dB, `camilla_yaml/ledger.py`); a filter the DSP can realise.
- **Becomes an advisory:** boost Q above 8; a boost outside the declared band on the woofer side; fewer than 3 sweeps (say "no spread", still propose).

**Crossover**

- **Code hands over:** a forecast for each corner and order: flatness of the sum (dB RMS), predicted reverse-null depth (dB), woofer beaming onset (Hz, from the cone diameter; today in the contract), tweeter H2 and H3 near the corner at the test level, headroom change. New: all of these in one table, not one rank.
- **Model chooses:** corner (Hz), order, which trade to make.
- **Person:** declares the drivers' limits once.
- **Hard limits:** corner at or above the tweeter's declared floor; slope at or above the declared minimum.
- **Becomes an advisory:** a corner above the woofer's declared band.

**Level trims**

- **Code** solves and commits them, and shows the value and the spread. One solver. **Model** may override. **Hard limit:** at most 0 dB.

**Timing and polarity**

- **Code hands over:** one delay (µs) with its repeat spread; polarity with its margin (dB); predicted sum against measured sum. Code commits by default when the margin is larger than the spread (today's rule in `_select_summed_alignment_pair`, `jasper/audio_measurement/program_analysis/response.py`; keep it).
- **Model chooses:** to override, or to ask for a new take.
- **Hard limits:** none. A delay cannot harm hardware.
- **Becomes an advisory:** a delay outside the declared window.

**Room**

- **Code hands over:** the seat curve; spread between seats per band; a list of peaks and dips (Hz, dB, width, how many seats show each); a "likely null" tag on deep or narrow dips; the wall prior (c/(4d), in Hz; today); decay time per band (today in a view, not in the room facts); the frequency above which the seats stop agreeing (new). Then code **fits** the filters to the brief and predicts the result at each seat (new).
- **Model's brief:** ceiling (Hz); max boost; cuts only or not; features to skip; filter count. The target stays flat; taste goes to the taste layer.
- **Hard limits:** headroom; a filter the DSP can realise.
- **Becomes an advisory:** the five boost thresholds; Q 1 to 8; 8 filters; 6 dB per filter and 6 dB total; the 250 to 500 Hz ceiling window.

**Bass extension**

- **Code hands over:** the box corner and Q with the fit error and its source (near-field or in-room); the declared box type (new); the boost curve for a target; a headroom table: at each volume step, the peak level on the woofer channel and where the compressor starts (new); the compressor threshold, computed from the limiter and the caps (new: today the model works it out from a playbook recipe); a cone-travel figure if the driver data is declared (new).
- **Model's brief:** target corner (Hz) and Q; how much loudness to trade for depth.
- **Person:** listens for pumping on loud music.
- **Hard limits:** driver caps during measurement; the −1 dBFS limiter; `volume_limit`; the graph proof (`prove_desired_graph`).
- **Becomes an advisory:** the Q window 0.3 to 1.5; detector at most 200 Hz; attack and release windows.

**Cardioid** (frozen now; this is the target)

- **Code hands over:** the time `T` (ms) with its spread (µs) and its ratio to the ruler value; the rear-to-front level per third octave; polarity; for each pattern ratio `r`: delay, band edges, on-axis loss, headroom cost, and the front-to-back figure the spread allows. Then code builds the chains from `r` (new).
- **Model's brief:** `r`; at the low edge, boost or hand over to both woofers in phase; headroom to spend.
- **Person:** turns the cabinet for the open-space proof; listens.
- **Hard limits:** driver caps; headroom.
- **Becomes an advisory:** the +6 dB filter cap, Q limits and 16-filter cap; "geometry not declared" (today it refuses the pair take, which needs no geometry to measure).

**Apply, verify, order**

- **Apply:** code only. The model names the tune. The person says yes.
- **Verify:** code gives before and after with spread, and one fact per band: "moved more than the noise: yes or no". The model keeps, undoes or goes again. The person listens.
- **Order:** code gives hints with reasons ("room is stale: the speaker layer changed"). The model decides.

### 5.4 What "a fact with a unit and an uncertainty" looks like

A sketch of one small answer. The shape is a proposal; the numbers are made up.

```json
{
  "stage": "speaker", "topic": "timing", "round": "r7",
  "delay_us": {"value": 212, "spread": 9, "n": 3, "band_hz": [800, 3200]},
  "polarity": {"value": "inverted", "margin_db": 7.4, "spread_db": 0.6},
  "sum_check": {"predicted_vs_measured_rms_db": 0.5, "repeat_spread_db": 0.4},
  "default": {"commit": true, "why": "margin_db is larger than spread_db"},
  "next": [{"call": "jts-tune check --use default", "why": "timing is inside the noise"}]
}
```

About 150 tokens. It replaces a slice of a 40,000-token packet.

---

## 6. How to organise it

### 6.1 Packages

One package with one job per part. The names are proposals. The rename is lane S-14 in the cleanup plan, and it must travel with the cuts, never alone.

| Package | One job | Comes from |
|---|---|---|
| `jasper/tuning/measure/` | Play, record and check a take. Calls the SPL stop and the driver-cap check. | `jasper/audio_measurement/` (sweep, inverse, gate, calibration, capture); `plan_run.py`; `run_request.py`; `crossover_v2/capture_dispatch.py`, `crossover_v2/admission.py`, `crossover_v2/wired_stimulus.py`; `measurement_plans.json` |
| `jasper/tuning/analyse/` | Turn takes into facts with units and spread. Pure functions. No policy. | `jasper/audio_measurement/program_analysis/`; `jasper/audio_measurement/rear_evidence.py`; `crossover_v2/room_views.py` (median, spread, features); `crossover_v2/harmonic_evidence.py`; the math in `jasper/cli/round_views/` |
| `jasper/tuning/fit/` | Fit filters and values to a brief. Proposals only. | the core of `linearization_fit.py`; `jasper/audio_measurement/peq.py`; one trim solver; one delay estimator; `bass_fit.py`; a new seed from `T` |
| `jasper/tuning/document/` | The one document: schema, check, predict, bank. | `crossover_v2/prescription_document.py`; `crossover_v2/prescription_contract.py`; the seven doors, cut down to shape, hard limit and integrity; `crossover_v2/forward_model.py`; `candidate_parts.py`; `candidate_bank.py` |
| `jasper/tuning/apply/` | Load a banked tune. Record it. Reset. Undo. | `jasper/web/correction_crossover_v2_apply.py`; `baseline_apply.py`; `baseline_profile.py` |
| `jasper/tuning/records/` | Three record types and their ids. | `run_manifest.py`; `round_bank.py`; `round_packet.py`; `crossover_v2/record_store.py`; `crossover_v2/round_inputs.py` |
| `jasper/tuning/session/` | The live run on the speaker: run host, position gate, leases. | `jasper/web/correction_capture.py`; `jasper/web/correction_run_host.py`; the hold protocol |
| `jasper/tuning/cli/` | One thin CLI. JSON out. | `jasper/cli/round.py`; `crossover_prescriber.py`; `round_views/` |
| `skills/jts-tuning/` | What the model reads. | The four documents, re-cut |

**The hard limits do not move.** They stay in `jasper/audio_control/camilla.py`, `jasper/dsp_control/camilla_config_contract.py`, `crossover_v2/wired_stimulus.py`, `excitation_safety_plan.py` and `driver_protection.py`. No new guard is proposed in this report.

### 6.2 The tool surface

One program: `jts-tune`. JSON on stdout. The exit codes stay as they are. Every verb takes `--detail` for the long answer. Every answer has a short `next` list.

| # | Tool | Job | Main inputs | A short answer holds | Replaces |
|---|---|---|---|---|---|
| 1 | `status` | Where am I? | none | Speaker facts (drivers, caps, geometry, microphone); applied layers; last round per stage, with age and "stale"; the live run; `next` hints with reasons | `jasper-round status` and `list`; `jasper-crossover-prescriber status` |
| 2 | `plan` | What would a run cost? | `--stage`; layout or poses; `--repeats`; `--tunes`; `--level-db` | Poses, takes, minutes, what the person must do, which facts the run gives. Plays no sound. | `presets`; `run --dry-run` |
| 3 | `measure` | Start a run. Returns at once. | Same as `plan` | A run id and a link for the person | `run`; `trial` |
| 4 | `wait` | Wait for the run or for the person | run id; `--timeout-s`; `--placed`; `--stop` | State; takes kept or lost, with the reason; the round id when banked | `wait`; `placed`; `stop`; `status --run` |
| 5 | `facts` | Read a round, one stage at a time | round id; `--stage` | Measured facts with units and spread; code's default; the limits | `show`; `packet.json`; `index.md`; most views |
| 6 | `view` | One deep look | round id; a view name (about 10); options | Numbers, and the path of a plot | 22 `jasper-round-views` verbs |
| 7 | `schema` | The rules of the document | `--stage` | The schema, the hard limits, the advisory thresholds, one example | `contract` |
| 8 | `fit` | Code fits to the model's brief | round id; `--stage`; the brief | A document section; the predicted result; the cost | The fixed fit in `speaker_fit.py`; the ruler seed in `rear_seed.py`; placing room filters by hand |
| 9 | `check` | Check and predict a document. Saves nothing. | A document; `--vary` for a grid | Refusals (shape, hard limit, integrity); advisories with numbers; headroom charge; predicted change with spread | `judge`; `judge --preview`; `--vary`; `rank_corners` |
| 10 | `save` | Bank a document as a tune | A document | A tune id; the difference from the applied tune; the stored prediction | `compose` |
| 11 | `apply` | Load a tune | tune id; or `--reset [stage]`; or `--undo` | What changed; the proof; how to undo | `apply`; `reset` |
| 12 | `note` | Keep a session log on the speaker | text | The file path | New. `agent_notes.md` is read today and never written. |
| | `setup …` | Rare setup with the person | `geometry`, `mic`, `audition` | | The three setup programs |

Rules for every tool:

- **Ids.** Accept any unique start of an id, like `git` does. Code keeps the 64 characters.
- **Size.** A short answer aims at under 2,000 tokens. No answer is over 25,000 tokens.
- **Refusal.** `{status, reason, the number that failed, next: [{call, why}]}`. No web link.
- **Help.** `jts-tune <verb> --help` stays the contract. The skill's tool page is generated from it and pinned by CI, as today.

### 6.3 Data records

Three records. Everything else is a view of them.

| Record | File | Holds | Replaces |
|---|---|---|---|
| **Take** | `positions/<take_id>.json`, plus the WAV and the impulse file as hashed side files | Identity (take, run, try, pose, tune, graph fingerprint); what played (fader dB, stimulus dBFS, calibration id); integrity (SPL block, frame count); analysis (curves with trusted band, SNR, drift, distortion); code's verdict with its numbers | The `summed/` side file; the take copies in `info.json`, `packet.json`, `position_cycle.json` and the frequency view. Lane S-05 does most of this. |
| **Round** | One file per banked round | The request; the level found; the sets of take ids and which take was kept; the end state and reason; the applied layers at that time (by hash); the computed facts, proposals and limits | `run_manifest.json`, `plan.json`, `provenance.json`, `packet.json`, `info.json`, `state.json` and six snapshot files. `index.md` stays only as a rendering. |
| **Applied tune** | `/var/lib/jasper/active_speaker_baseline_profile.json` (exists) | Status; time; tune fingerprint; the document and its reasons; the graph path and hash; the apply proof; **the fingerprint applied before it** (new, for undo) | The `candidate` block in `active_speaker_crossover_v2_state.json`; the copy of the profile in each round |

A fourth, small file: the session notes (`note`). Plain text, append only.

### 6.4 Session state

No stored state machine. `status` works the state out from the records.

**Per stage** (speaker, room, bass, cardioid):

```
never measured → measured → tune saved → applied → (checked)
                                   ↑ stale, when a lower layer changed
```

**The live run:** `idle`, `waiting for the person`, `playing`, `banking`, `ended (reason)`.

Who holds what:

| Holder | Holds |
|---|---|
| The speaker (files) | All records, the applied tune, the notes |
| The speaker (daemon memory) | Only the run in flight. Today a restart loses it; a pointer on disk would let `status` say "an unfinished run exists" (new, small). |
| The model's context | Nothing that must last |
| The copied prompt | The speaker's name and address, and one line: run `status` |

### 6.5 The skill

```
skills/jts-tuning/
  SKILL.md              under 200 lines: the roles, the loop, the hard limits,
                        the 12 tools in one table, the order of stages,
                        how to work with the person, when to stop
  reference/
    measurement.md      what makes a take valid; gate floor; spread; where the person puts the microphone
    speaker.md          linearization, crossover, trims, timing
    room.md
    bass.md
    cardioid.md
    tools.md            GENERATED from --help (pinned by CI)
    document.md         GENERATED from the schema, with examples
```

- **One source, two doors.** The folder lives in the repo and is installed on the speaker with the code, so the text always matches the code version. An agent that supports skills loads the folder. Any other agent reads the same files with `jts-tune docs <name>`.
- **The copied prompt shrinks** from a reading list to about 10 lines.
- **What goes into `SKILL.md` and what does not.** In: judgment ("how to read a spread", "when a dip is a null", "what to ask the person"). Out: anything code can check or compute. If code can compute it, it is a tool answer, not a paragraph.
- **This replaces** `tuning_docs.py` `READING_ORDER` and most of the playbook's recipes (the compressor threshold, the pattern ratio, the preview-to-trial correction). Those recipes become code.
- **It needs** an ADR that replaces ADR-0204 §4.

### 6.6 What maps, merges, goes and is missing

**Maps (keep, maybe move):** the session door; the apply door; the candidate bank and its exact-readback check; `crossover_v2/forward_model.py`; the contract generator; `scripts/generate-tuning-tool-menu.py`; `jasper/audio_measurement/gating.py`; `jasper/audio_measurement/deconv.py`; `jasper/audio_measurement/calibration.py`; `jasper/audio_measurement/rear_evidence.py`; the SPL stop; every hard-limit function.

**Merges:**

| From | To |
|---|---|
| 51 verbs in 8 programs | 12 verbs in 1 program |
| 22 views | about 10, behind `view`; the common ones fold into `facts` |
| 6 delay producers | 1: the summed-capture fit over `overlap_band_hz(fc)`, with GCC-PHAT as the first guess only (owner decision S-09) |
| 3 trim solvers | 1, committed by code |
| 3 filter-list parsers | 1 (lane S-08) |
| 3 dip finders | 1 |
| 2 status commands | 1 |
| 4 documents | 1 skill |
| Packet plus nested evidence packet | 1 round record |

**Goes:**

- Policy refusals in the doors. They become advisories.
- The web links in refusals on the CLI path.
- `rank_corners` as one winner. Keep the metrics.
- `timing_next_action` and `next_program_action` as authorities. They become hints in `status.next`.
- Fixed taste constants in the fit. They become the defaults of the brief.
- The three dead blend constants (`BLEND_MAX_FILTER_CUT_DB`, `BLEND_FILTER_Q`, `BLEND_MIN_CUT_DB` in `crossover_v2/blend_correction.py`: no production reader).
- Later, with the cardioid work: `SUPERCARDIOID_RATIO`, the ruler seed, and `rear_behind` as the proof of the null.

**Missing:**

1. `fit` to a brief, for the room stage first.
2. A tool for the agent to propose a change to the taste layer (`jasper/sound/profile.py`). The layer exists; the tuning tools do not reach it.
3. A predicted result with a spread, for every stage, per seat for room.
4. The compressor threshold and the headroom table for bass.
5. `apply --undo`.
6. A next-call hint in every refusal.
7. Session notes.
8. A seed from the measured `T`; a turned-cabinet layout.
9. A pointer on disk for the run in flight.
10. A declared box type (sealed or vented).

### 6.7 The staged path

Build in the owner's order. Each stage has a gate ("must be true before") and an end ("done when").

| Stage | Must be true before | Done when | In the way |
|---|---|---|---|
| **0. The surface** | Nothing | A fresh agent reaches its first `check` with no hand-copied id, on a small token budget (measure it; today 50,000 to 65,000) | ADR-0204 §4 (needs a new ADR). Decisions 1 and 2 are made. |
| **1. Linearization** | Microphone calibration registered. Geometry declared (it sets the gate). Driver caps and tweeter floor declared. At least 3 sweeps, for a spread. | The residual is inside the repeat spread over the trusted band. The headroom cost is known. | A-05 (Q), A-07 (SNR), A-04 (400 Hz to the floor), lane S-07 |
| **2. Crossover** | Both drivers linear through the overlap band. One take that holds each driver and the sum on one clock. The trusted floor is below the overlap band. | The measured sum equals the predicted sum inside the repeat spread. The reverse-null depth is reported (JTS calls 15 dB usable and 20 dB robust: `delay_sweep.py`). | A-08; six delay producers (S-09); the trim check in 7.2 |
| **3. Room** | The speaker layer is applied and not stale. The seat takes are truly apart (A-03). The ceiling is chosen from data. | The seat-average peaks are cut. The predicted residual is under the seat spread (`under_seat_spread` exists). The person likes it. | A-03; no fit; no target |
| **4. Bass extension** | Box type declared. A near-field woofer take for the corner and Q. The limiter and cap facts are in a table. | The target corner is reached at the chosen loudness. The limiter is quiet at normal level. The person hears no pumping. | A-10; no travel or voltage facts |
| **5. Cardioid** | Front and rear woofers matched in level and response through the band. `T` measured with a spread. The open-space proof done once for this cabinet. A headroom budget. The owner lifts the freeze. An ADR replaces ADR-0325 §5 and ADR-0425. | Open space: front-to-back at the chosen figure (10 to 15 dB per third octave is realistic) at 2 m or more. At the wall: the wall notch at the seat is shallower with the rear on. | A-01, A-02, A-09 |

**Build order is not layer order.** When all stages exist, the room layer is tuned last, because bass and cardioid both change what the room does. Field practice agrees: pattern first, seat EQ last. `status` already has a "stale because a lower layer changed" reason (`next_program_action`, `upstream_changed`). Note also that today the bass boost is added to the seat curve before room boosts are judged (`crossover_v2/prescription_document.py:212`), so the order already matters in code.

### 6.8 A cardioid method from the measured time

This is a design sketch. The cardioid code is frozen; nothing here was built or run. All formulas are `[derived]` from a two-point-source model. A real cabinet adds diffraction, so every number needs a take.

**The three quantities.**

| Symbol | Meaning | Where it comes from |
|---|---|---|
| `T` | The time by which the rear woofer's sound is late at a far microphone on the front axis | **Measured** by the pair take (`rear_evidence.arrival_gap_ms`). The ruler value is spacing ÷ 343 m/s. |
| `g` | Rear level relative to front, far field | **Measured** by the same take (`pair_band_levels`), corrected for distance |
| `r` | Pattern ratio = electrical delay ÷ `T` | **Chosen** by the model with the person |

The rear woofer plays the front signal, inverted, at level `g`, late by `r·T`.

**What `r` buys** (example: spacing 0.33 m, so `T` = 0.962 ms):

| `r` | Pattern | Null at | Level sent straight back | Pair equals one woofer at | Top of the useful band | On-axis at 50 Hz, against one woofer |
|---|---|---|---|---|---|---|
| 1.0 | Cardioid | 180° | None (ideal) | 87 Hz | 260 Hz | −4.5 dB |
| 0.6 | Near supercardioid (the seed today) | 127° | −12 dB | 108 Hz | 325 Hz | −6.4 dB |
| 0.33 | Hypercardioid | 110° | −6 dB | 130 Hz | 390 Hz | −8.0 dB |
| 0 | Dipole | 90° | 0 dB | 173 Hz | 520 Hz | −10.4 dB |

Formulas: null where cos θ = −`r`. On-axis level against one woofer = 2·sin(π·f·(1+`r`)·`T`). Equal to one woofer at 1/(6·(1+`r`)·`T`). Peak (+6 dB) at 1/(2·(1+`r`)·`T`). Level straight back, low frequency: (1−`r`)/(1+`r`).

Two things follow.

- **For "cut the wall bounce", `r` = 1 is the natural start.** The bounce that returns to the seat is the sound sent straight back. `r` = 1 sends none. `r` = 0.6 sends −12 dB, which leaves a ripple of about +1.9 and −2.5 dB at the seat in place of a deep notch. `r` = 1 also gives 1.9 dB more low output than `r` = 0.6.
- **`r` below 1 buys a higher top edge** (325 Hz against 260 Hz) and less total sound into the room (a higher directivity index). It is a real trade, so it is a choice, not a constant.

**How exact must it be?** The depth of the null against one woofer alone:

| Null depth | Level error alone | Timing error alone, at 150 Hz |
|---|---|---|
| 10 dB | 2.4 dB | 337 µs |
| 15 dB | 1.4 dB | 189 µs |
| 20 dB | 0.8 dB | 106 µs |
| 25 dB | 0.5 dB | 60 µs |

One sample at 48 kHz is 20.8 µs. So the spread of `T` (the take reports `repeat_spread_us`) says which row can be promised before any pair sound is played.

**The method.**

1. **Measure `T`.** Use the pair take that exists (`rear/pair`: front alone, rear alone, both, one clock). Microphone on the front axis at 1 m or more. Do it away from walls: ADR-0325 records two answers near a wall on the old cabinet (about the cone spacing, and about 0.55 m by way of the wall). Use two estimators and ask that they agree: the arrival gap (exists), and the slope of the phase of rear ÷ front over the band (owed since ADR-0325). Report `T`, its spread in µs, and `T` ÷ ruler value.
2. **Measure `g`.** Per third octave, from the same take. Correct for distance: at 1 m the rear woofer is 0.33 m farther, which reads 2.5 dB low.
3. **Choose `r`.** The model reads the table above, built from the measured `T`.
4. **Code builds the chains.** Delay = `r·T`. Top edge at or below 1/(2·(1+`r`)·`T`). Low edge at 1/(6·(1+`r`)·`T`). Below the low edge the brief picks one of two: keep the pair and boost (the cost is in the table), or hand over to both woofers in phase (the Dutch & Dutch way, 4.5). **Every band filter on the rear gets its all-pass twin on the front**, so the two woofers stay in step. This is the fix for A-01.
5. **Predict before playing.** On-axis curve, headroom cost, and the front-to-back figure the spreads allow. The superposition preview (`crossover_v2/rear_preview.py`) already does the sum.
6. **Prove it once per cabinet, in open space.** Turn the cabinet 180°. Microphone at 2 m or more. Cabinet 1 m or more from every wall, or outdoors. Take front alone, rear alone, both. From the turned take, the ideal rear filter for a null straight back is −F₁₈₀ ÷ R₁₈₀. Compare it with −`g`, late by `T`. If they agree inside the spread, the front take alone is enough from then on.
7. **At the wall, do not tune the pattern again.** Check at the seat: rear on against rear muted (`rear_compare.py` exists). The wall notch must get shallower. Then tune the room.
8. **Never judge the null 0.1 m behind the cabinet.** There the rear woofer is 12.7 dB louder than the front. A perfect cardioid shows a 2.3 dB dip there. Even at 2 m behind, the level bias is 1.3 dB, which limits a proof to about 17 dB unless code corrects for distance.

**What exists, what is new.**

| Exists | New | Goes |
|---|---|---|
| The pair take; `arrival_gap_ms`; `rear_polarity`; `pair_band_levels`; `gradient_residual_db`; the superposition preview; the on/off compare | A seed built from `T`; the all-pass twin on the front; the phase-slope estimator; the distance correction; a turned-cabinet layout; `r` as a brief input | `SUPERCARDIOID_RATIO`; the ruler seed; `rear_behind` as proof; the 10 ms rear score (A-09) |

**Limits of this sketch.**

- Gating cannot resolve 80 to 300 Hz in a room (the gate floor is too high). The proof needs open space.
- Two woofers that differ near resonance will differ in phase. Then `g` is a curve, not a number, and the rear needs a small EQ. Field practice says the same (4.5).
- A time measured in front equals the time needed behind only for a symmetric cabinet. Step 6 tests that.

---

## 7. Open questions

### 7.1 For the owner

Two needed a decision. The owner decided both on 2026-12-09.

1. **Tool surface:** one CLI plus one skill. No MCP server now.
2. **Taste rules:** advisories. Code allows the choice and shows the numbers.

Five more have a default. I state it so the work is not blocked.

| # | Question | Default |
|---|---|---|
| 3 | Which single delay estimator? (S-09 waits for this.) | The summed-capture fit over `overlap_band_hz(fc)`; GCC-PHAT as first guess only |
| 4 | May the model set the room ceiling? | Yes, inside the hard limits |
| 5 | Cardioid start pattern: `r` = 1 or 0.6? | Test `r` = 1 first; let the open-space take decide |
| 6 | Where does the skill live? | In the repo; installed on the speaker; printed by the CLI |
| 7 | Does every call keep `sudo` and the venv path? | One `jts-tune` on the path. This touches `deploy/install.sh`, so it needs the strict review tier. |

### 7.2 What only a hardware session can settle

| # | Question | The take that answers it |
|---|---|---|
| 1 | What is `T` on the new cabinet, and how tight? | A pair take at 1 m, away from walls. Read the gap, the spread, and the ratio to the ruler value. |
| 2 | Does the time in front equal the time behind? | The same take with the cabinet turned 180°, at 2 m or more |
| 3 | What front-to-back figure does the pair reach, at `r` = 1 and at 0.6? | Open-space takes at 0° and 180°, per third octave |
| 4 | Does the cardioid make the wall notch shallower at the seat? | Rear on against rear muted, at the seat, at the wall |
| 5 | Does half-gain Q fit better without overshoot on merged dips? (A-05) | Replay on banked takes first; then one live round |
| 6 | How much quieter can takes be once the SNR counts the gating gain? (A-07) | One round at two levels |
| 7 | Does a boost admitted on 3 seats 0.3 m apart hold at seats 1 m apart? (A-03) | One seat round with wide spacing |
| 8 | Where is this room's transition? | Seat spread against frequency, from the same round |
| 9 | Box corner and Q: near-field against in-room; is there pumping at high volume? (A-10) | A near-field woofer take; then loud music with the person listening |
| 10 | Does one delay estimator agree with the reverse-null landscape on the new tweeter? | One speaker round with a delay sweep |
| 11 | Are trims re-solved when the base is the saved tune? | One live round: compare `resolved_trim_db` in the packet with the composed graph |
| 12 | Does a skill plus small answers beat the four documents? | Two sessions on the same task. Count tokens to the first `check`, wrong calls and minutes. ADR-0192 says the campaign is the evaluation. |
| 13 | How close is a software prediction to a real take of the same config at the same spot? (5.1) | One speaker round with 2 or 3 configs. Read `predicted_minus_measured_db` per band, against the repeat spread. |

### 7.3 What I could not verify

- **Answer sizes and token counts** come from files of a 2026-10-02 session, on an older schema. I did not run the tools.
- **Counts by one reader:** 51 verbs; 340 of 381 refusal codes pointing to the web page.
- **Run durations** in the readers' notes are estimates from constants. No run was timed.
- **Web claims marked `[reader]`** were read by one reader only. **`[snippet]`** claims are weak.
- **The cardioid math** is a two-point model. A reader's table for "level matched at a near microphone" did not match my own numbers; I used my own (section 6.8, step 8).
- **Pages that would not load** and were not guessed: the CTA-2034 standard text; several Genelec and Sonarworks support pages; the Audioholics interview with Dirac; the REW alignment-tool help page; two magazine reviews of the Kii Three and the Dutch & Dutch 8c.

### 7.4 Small things found on the way (not fixed; this was research only)

- `jasper/audio_measurement/gating.py:144` says the trusted floor "bounds one verdict". It also sets the low edge of the speaker fit band (`fit_floor_hz` in `speaker_fit.py` and `linearization_envelope.py:340`). The comment is out of date.
- `jasper/audio_measurement/sweep.py:9` cites "JAES 61(7)" for the synchronized sweep. One search result gives JAES 63(10), 2015 `[snippet]`. Worth a check.
- The bass box fit allows Q up to 3.0 (`bass_fit.py`); the bass door refuses Q above 1.5 (`jasper/bass_extension/dynamic.py` `LINKWITZ_Q_MAX`). A valid fit can be a document the door refuses.
- `docs/tuning-playbook.md:12` ("does not direct an active measurement") and the doctrine do not agree on the model's role.
- The contract text for `pinned_trim_db` ("the trim is re-solved every round") may be stale (7.2, item 11).

