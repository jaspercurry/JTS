# ADR-0532: The voice gate reads the provider key, not a generated list

- **Date:** 2026-12-26
- **Status:** Accepted; amends ADR-0160

## Context

The installer wrote the provider names of the catalog to
`/var/lib/jasper/voice_provider_ids`. A bash reconciler needed that file. The
reconciler is Python now, and the file was still a condition for voice: a
microphone pass stopped `jasper-voice` and started it again only when the
configured provider was a line in the file. When the installer could not write
the file it deleted it. A speaker with a good provider then stayed deaf after
the next microphone pass, and played no cue. ADR-0293 gives the unset and the
unknown provider to the daemon, which plays `voice_not_set_up` and exits 78.

## Decision

`jasper-aec-reconcile` starts `jasper-voice` when `JASPER_VOICE_PROVIDER` has a
value. It looks in `voice_provider.env`, and in `jasper.env` when the key is not
there, as the unit does. It does not judge the value. `Config.from_env` is the
one place that refuses an unknown provider.

The generated file, its doctor check and its installer step are deleted. This
replaces the last paragraph of the decision in ADR-0160: no list outside the
catalog refuses a provider id.

## Consequences

- With a provider set, no microphone pass leaves voice stopped without a cue.
- With an unknown provider id, each microphone pass that touches voice starts
  the daemon again, so the cue plays once for each of those passes.
- With no provider, a pass still does not start the daemon (ADR-0293).
- Rejected: read the catalog in the reconciler. The import layers put `voice`
  above `aec`, and a second judge of the same value is the fault that this
  record removes.
