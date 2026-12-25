# JTS extensibility

This document owns the extension contracts and the configuration decision tree.
The tool-authoring guide at `/assistant/tools/guide/`
([source](../jasper/web/tools_setup.py)) gives contributor instructions.
[ADR-0338](adr/0338-tools-share-one-boundary-and-defer-untrusted-distribution.md)
holds the trust phases: contributors send pull requests that are reviewed, so
there is no sandbox, no permission enforcement and no plugin store.

## 1. The rule: host-mediated indirection

**No extension holds a direct reference to a powerful host object.** It reaches
the audio path, the DAC, secrets, storage and other extensions only through
host-owned indirection: a registry the host walks, the single-writer
reconciler, `dispatch_tool`, or a service handle the host injects.

- A **source** can only feed audio into its own ingress lane of fan-in
  ([ADR-0281](adr/0281-renderer-ingress-is-aloop-lanes-plus-usb-direct-capture.md)).
  It cannot set the output volume, bypass CamillaDSP or reach the DAC.
- A **tool** returns data through dispatch. It does not touch the audio path,
  the secret store or the internals of another tool.
- A **feature** (conversation history is the one example) composes the other
  contracts and owns a page and a store. There is no feature framework: build
  each one concretely.

## 2. The shared pattern

Every contract is built from the same pieces:

- **A pure-data declaration** (a frozen dataclass registry entry) that the host
  reads without running author code.
- **One host owner walks the registry** with little per-entry knowledge.
- **Per-entry fault isolation:** a broken entry is skipped and reported; it
  never stops startup.
- **Wizard-owned `/var/lib/jasper/*.env` or `*.db` config, read fresh,** never
  cached from `os.environ` in a long-lived daemon.
- **Observability is part of the contract:** a `/system/snapshot` field or a
  `@doctor_check` for a health fact (`/state` stays the daemon's own posture,
  ADR-0270), stable `event=` logs, and **no silent failure: an audible cue**
  for anything that blocks a response.
- **Strict validation at the boundary:** a malformed declaration fails fast.
- **Extract an abstraction only on the second real instance.**

## 3. The extension contracts

| Contract | The unit | Why it is its own contract | Owner |
|---|---|---|---|
| **Tools** | a tool, grouped into a pack | the model calls it; it spends the token budget; one dispatcher | [Tools below](#tools) |
| **Sources** | a music or audio source | it enters the real-time fan-in path and the loud-output chain | [`audio-paths.md`](audio-paths.md) |
| **Model providers** | a swappable LLM backend | one narrow interface, the realtime `LiveConnection` | `jasper/voice/catalog.py` |
| **Hardware profiles** | a pure-data profile | its presence is dynamic; one reconciler resolves it on boot and hotplug | the pattern table below |

### Tools

A `CapabilityPack` in [packs.py](../jasper/tools/packs.py) owns build/setup
logic and receives host dependencies. Its ordered build returns decorated
callables or explicit `Tool` objects; gate/build/registration failures are
isolated per pack. Extend the pack registry, not daemon/provider branches.

[ToolDefinition and ToolExecutor](../jasper/tools/registry.py) separate
provider-neutral schema, prompt, visibility, timeout, labels, and risk metadata
from execution. `@tool` builds that same pair with a `PythonExecutor`.
`dispatch_tool` owns timeout, logging/redaction, result/error shaping, and
call/completion observation. Labels do not enter provider prompts; risk flags
are declarations, not a general permission enforcement layer.

Keep full human descriptions; use `llm_description` for shorter model copy.
A household override takes precedence, with the code default retained for
reset. Provider serializers, manifests, and catalog use the effective prompt.

The wizard reads generated catalog JSON and wizard-owned settings, without
importing tool modules. `CatalogPack` is display grouping, distinct from the
runtime pack; singleton groups support standalone tools. Pack and tool disable
sets remain separate. Saves stage changes; Apply restarts voice once.
Authoring examples, setup ownership, failure contracts, and tests live in the
[web guide source](../jasper/web/tools_setup.py); the minimal example is
[tool_pack_starter.py](examples/tool_pack_starter.py).

## 4. The decision tree

**Step 1 — what kind is this?** (ask in order)

1. Can it be a **new data entry in an existing registry**? This is the default.
2. Does it compose existing contracts and own its own page? It is a feature:
   build it concretely.
3. Does the host need new dispatch, lifecycle or policy logic for it? Only then
   is it a new contract, and only when a second instance exists.

**Step 2 — once you know it's a config-bearing subsystem, which ownership
pattern?** Pick by the shape of the thing.

| If the new thing is… | Pattern | Owns + parses config |
|---|---|---|
| read widely by the core / hot path, stable, small | **Central typed `Config`** | [`jasper/voice/config.py`](../jasper/voice/config.py) — one `from_env` parse point. Never per-plugin config here: N plugins would mean N core edits. |
| one more of an open-ended set of self-similar plugins | **Self-contained module + registry** (the transit pattern) | the plugin declares its own `env_keys` and parses them itself in `build_client(env)`; the registry iterates with zero per-plugin knowledge in the daemon. |
| a hardware variant selected at runtime (presence is dynamic) | **Pure-data registry + reconciler** (the wake-model / AEC / DAC pattern) | a pure-data registry *describes* variants; a reconciler is the *single writer* of the resolved env, re-running on boot/hotplug; daemons read, never choose. |
