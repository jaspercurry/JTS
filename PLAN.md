# JTS roadmap

JTS is a working smart speaker. This file lists only active direction. History
is in Git, issues, pull requests and [decision records](docs/adr/).

## Now

- The first real tuning session on hardware, with the current
  [tuning Skill](jasper/skills/jts-tuning/SKILL.md). The checks that need the
  owner at a speaker are on
  [#6407](https://github.com/jaspercurry/JTS/issues/6407).
- The whole-codebase cleanup of 2026-12-25, tracked on
  [#6674](https://github.com/jaspercurry/JTS/issues/6674).

## Next

- Keep the last active renderer resumable for a bounded time after a pause; the
  transport toggle loses that source today.
- Bass-extension commissioning, after the limiter evidence and hardware gates of
  [ADR-0257](docs/adr/0257-bass-extension-resumes-rebased-on-wired-capture-and-validated-in-room-below-the-ceiling.md).

## Later

- More multiroom behavior, when a household use earns the hardware cost.
- More music sources, when their memory and upkeep fit the Raspberry Pi budget.
