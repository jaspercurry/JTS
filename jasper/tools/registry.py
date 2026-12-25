# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Voice-tool registry and per-provider schema serializers.

Per-tool rules live in the model-facing description (ADR-0155); engineer-only
notes go in ``#`` comments. The ``untrusted_output`` and ``consequential`` risk
flags are manifest metadata, not prompt text and not a permission boundary:
a tool that returns third-party text fences it and arms the taint window.
See ADR-0157 and ADR-0338.
"""
from __future__ import annotations

import asyncio
import inspect
import logging
import time as _time
import types
import typing
from dataclasses import dataclass, field, replace
from typing import Any, Awaitable, Callable, Iterable, Protocol

from jasper.platform.log_event import log_event

logger = logging.getLogger("jasper.tools")


_PY_TO_JSON = {
    str: "string",
    int: "integer",
    float: "number",
    bool: "boolean",
}


# Seconds, including queue wait. Allows HTTP calls and parsing to share
# the Pi's event loop with wake inference, audio and the provider socket.
# Slower backends override this through @tool(timeout=...).
DEFAULT_TOOL_TIMEOUT_SEC = 12.0
_DISPATCH_OBSERVER_TIMEOUT_SEC = 0.1


# Bump when a manifest field is added/removed/renamed.
MANIFEST_SCHEMA_VERSION = 2


@dataclass(frozen=True)
class ToolDefinition:
    """`providers` is None when the tool works across every voice provider. A
    frozenset of provider names hides the tool from every other provider."""
    name: str
    description: str
    parameters: dict[str, Any]
    providers: frozenset[str] | None = None
    # Queue and execution wait budget, in seconds.
    timeout: float = DEFAULT_TOOL_TIMEOUT_SEC
    # Content-bearing tools opt out, so journald keeps timing/shape diagnostics
    # without message bodies.
    log_payload: bool = True
    # Tools whose args carry close-to-verbatim user requests opt out.
    log_args: bool = True
    # A SHORTER model-facing text than `description`; None sends the full one.
    llm_description: str | None = None
    # User-edited override from /var/lib/jasper/tool_prompt_overrides.json.
    user_description_override: str | None = None
    # Catalog facet for /assistant/tools/; never sent to the model.
    labels: tuple[str, ...] = ()
    # DECLARATIVE prompt-injection risk metadata, not a permission boundary
    # (ADR-0338): the fencing, taint window and confirmation are wired inside
    # the tools, not read from these flags.
    #   untrusted_output: the RESULT can contain attacker-controllable text.
    #   consequential: the tool performs a real-world / irreversible ACTION.
    untrusted_output: bool = False
    consequential: bool = False

    def default_model_facing_description(self) -> str:
        return self.llm_description if self.llm_description is not None else self.description

    def model_facing_description(self) -> str:
        """User override first, then the code default."""
        if self.user_description_override is not None:
            return self.user_description_override
        return self.default_model_facing_description()

    def prompt_customized(self) -> bool:
        return self.user_description_override is not None

    def to_manifest_entry(self) -> dict[str, Any]:
        """`description` is the MODEL-FACING text."""
        return {
            "schema_version": MANIFEST_SCHEMA_VERSION,
            "name": self.name,
            "description": self.model_facing_description(),
            "input_schema": self.parameters,
            "compatibility": {
                "providers": sorted(self.providers) if self.providers else None,
            },
            "labels": list(self.labels),
            "timeout": self.timeout,
            "risk_flags": {
                "untrusted_output": self.untrusted_output,
                "consequential": self.consequential,
            },
        }


class ToolExecutor(Protocol):
    """Dispatch owns timeout/logging/error shaping; an executor only runs its
    implementation."""

    async def execute(self, args: dict[str, Any]) -> Any:
        ...


@dataclass(frozen=True)
class PythonExecutor:

    fn: Callable[..., Any]

    async def execute(self, args: dict[str, Any]) -> Any:
        out = self.fn(**args)
        if asyncio.iscoroutine(out):
            return await out
        return out


@dataclass(frozen=True)
class Tool:
    """`definition` is the provider-neutral schema/metadata, `executor` the
    runtime implementation; the properties read through to them."""
    definition: ToolDefinition
    executor: ToolExecutor

    @property
    def name(self) -> str:
        return self.definition.name

    @property
    def description(self) -> str:
        return self.definition.description

    @property
    def fn(self) -> Callable[..., Any]:
        fn = getattr(self.executor, "fn", None)
        if fn is None:
            raise AttributeError("tool executor has no Python function")
        return fn

    @property
    def parameters(self) -> dict[str, Any]:
        return self.definition.parameters

    @property
    def providers(self) -> frozenset[str] | None:
        return self.definition.providers

    @property
    def timeout(self) -> float:
        return self.definition.timeout

    @property
    def log_payload(self) -> bool:
        return self.definition.log_payload

    @property
    def log_args(self) -> bool:
        return self.definition.log_args

    @property
    def llm_description(self) -> str | None:
        return self.definition.llm_description

    @property
    def user_description_override(self) -> str | None:
        return self.definition.user_description_override

    @property
    def labels(self) -> tuple[str, ...]:
        return self.definition.labels

    @property
    def untrusted_output(self) -> bool:
        return self.definition.untrusted_output

    @property
    def consequential(self) -> bool:
        return self.definition.consequential

    def default_model_facing_description(self) -> str:
        return self.definition.default_model_facing_description()

    def model_facing_description(self) -> str:
        return self.definition.model_facing_description()

    def prompt_customized(self) -> bool:
        return self.definition.prompt_customized()

    def to_manifest_entry(self) -> dict[str, Any]:
        return self.definition.to_manifest_entry()


@dataclass(frozen=True)
class PackOutcome:
    """One pack's registration, so that a silently-missing tool family shows
    WITHOUT grepping the journal.

    `status` is one of:
      - "registered": `build` returned. `tool_count` 0 is legitimate: a factory
        that self-gates on a None dep builds successfully but empty.
      - "skipped": the pack's `gate` returned False (timer with no scheduler,
        calendar/gmail with no linked account). Not a fault.
      - "failed": `gate`, `build` or registration RAISED; `error` carries the
        exception repr. `check_tool_packs` fails on this.

    Surfaced as /state.voice.tool_packs."""
    name: str
    status: str  # "registered" | "skipped" | "failed"
    tool_count: int = 0
    error: str | None = None


@dataclass
class ToolRegistry:
    tools: dict[str, Tool] = field(default_factory=dict)
    _execution_lock: asyncio.Lock = field(default_factory=asyncio.Lock, init=False, repr=False, compare=False)
    _execution_task: asyncio.Task | None = field(default=None, init=False, repr=False, compare=False)
    # Tool name -> CapabilityPack.name, set by jasper.tools.packs.register_packs.
    # Catalog metadata only; serializers and dispatch never read it.
    tool_packs: dict[str, str] = field(default_factory=dict)
    # Set by register_packs; empty for registries built tool-by-tool.
    pack_outcomes: list[PackOutcome] = field(default_factory=list)
    # A dispatch keeps the same event-bound observer through completion.
    dispatch_observer: Callable[[], Callable[[str, str], Awaitable[None]]] | None = field(
        default=None,
        repr=False,
        compare=False,
    )

    async def _execute(self, tool: Tool, args: dict[str, Any]) -> Any:
        async with asyncio.timeout(tool.timeout):
            await self._execution_lock.acquire()
            task = asyncio.create_task(tool.executor.execute(args), name=f"tool-{tool.name}")
            self._execution_task = task
            task.add_done_callback(self._execution_done)
            # Cancellation of an executor awaiting to_thread cannot stop its real work.
            # Retain its slot through completion, including after a timeout or turn close.
            return await asyncio.shield(task)

    def _execution_done(self, task: asyncio.Task) -> None:
        self._execution_task = None
        self._execution_lock.release()
        if not task.cancelled():
            task.exception()

    def register_tool(self, tool: Tool) -> Tool:
        self.tools[tool.name] = tool
        self.tool_packs.pop(tool.name, None)
        return tool

    def register(
        self,
        fn: Callable[..., Any] | Tool,
        *,
        name: str | None = None,
        providers: Iterable[str] | None = None,
    ) -> Tool:
        """Register a decorated callable or explicit Tool. `providers` overrides
        the allowlist that the callable or Tool set."""
        if isinstance(fn, Tool):
            tool = fn
            if name is not None:
                tool = replace(tool, definition=replace(tool.definition, name=name))
        else:
            tool = build_tool(fn, name=name)
        if providers is not None:
            tool = replace(
                tool,
                definition=replace(
                    tool.definition,
                    providers=frozenset(providers),
                ),
            )
        return self.register_tool(tool)

    def get(self, name: str) -> Tool | None:
        return self.tools.get(name)

    def set_dispatch_observer(
        self,
        observer: Callable[[], Callable[[str, str], Awaitable[None]]] | None,
    ) -> None:
        """Bind one observer per dispatch to keep both stages on its original turn."""
        self.dispatch_observer = observer

    def _visible_to(self, provider: str) -> list[Tool]:
        return [
            t for t in self.tools.values()
            if t.providers is None or provider in t.providers
        ]

    def function_declarations(
        self, *, provider: str = "gemini",
    ) -> list[dict[str, Any]]:
        """Gemini-shaped function declarations, filtered to tools visible to
        `provider`."""
        return [
            {
                "name": t.name,
                "description": t.model_facing_description(),
                "parameters": t.parameters,
            }
            for t in self._visible_to(provider)
        ]

    def openai_tools(
        self, *, provider: str = "openai",
    ) -> list[dict[str, Any]]:
        """OpenAI Realtime tool schema (flat shape), also the xAI Grok Voice
        Agent's. Chat Completions differs: it nests under ``function: {...}``."""
        return [
            {
                "type": "function",
                "name": t.name,
                "description": t.model_facing_description(),
                "parameters": t.parameters,
            }
            for t in self._visible_to(provider)
        ]

    def apply_prompt_overrides(self, overrides: dict[str, str]) -> None:
        """Unknown names are ignored, so a stale override file stays
        fail-soft."""
        for name, prompt in overrides.items():
            tool = self.tools.get(name)
            if tool is not None and prompt.strip():
                self.tools[name] = replace(
                    tool,
                    definition=replace(
                        tool.definition,
                        user_description_override=prompt,
                    ),
                )


def tool(
    name: str | None = None,
    *,
    providers: Iterable[str] | None = None,
    timeout: float | None = None,
    llm_description: str | None = None,
    labels: Iterable[str] | None = None,
    log_payload: bool = True,
    log_args: bool = True,
    untrusted_output: bool = False,
    consequential: bool = False,
) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
    """Tag a function for `ToolRegistry.register()`.

    `timeout` bounds queue and execution wait in the shared registry, in
    seconds. See `ToolDefinition` for the rest."""

    def decorator(fn: Callable[..., Any]) -> Callable[..., Any]:
        fn.__jasper_tool_name__ = name or fn.__name__  # type: ignore[attr-defined]
        if providers is not None:
            fn.__jasper_tool_providers__ = frozenset(providers)  # type: ignore[attr-defined]
        if timeout is not None:
            fn.__jasper_tool_timeout__ = timeout  # type: ignore[attr-defined]
        if llm_description is not None:
            fn.__jasper_tool_llm_description__ = llm_description  # type: ignore[attr-defined]
        if labels:
            fn.__jasper_tool_labels__ = tuple(labels)  # type: ignore[attr-defined]
        fn.__jasper_tool_log_payload__ = log_payload  # type: ignore[attr-defined]
        fn.__jasper_tool_log_args__ = log_args  # type: ignore[attr-defined]
        fn.__jasper_tool_untrusted_output__ = untrusted_output  # type: ignore[attr-defined]
        fn.__jasper_tool_consequential__ = consequential  # type: ignore[attr-defined]
        return fn

    return decorator


def build_tool(fn: Callable[..., Any], *, name: str | None = None) -> Tool:
    """The full cleaned docstring becomes `description`.

    The return shape is not validated: a tool returns
    ``{error: <speakable string>}`` on a hard failure by convention."""
    declared = name or getattr(fn, "__jasper_tool_name__", None) or fn.__name__
    desc = (inspect.getdoc(fn) or "").strip() or declared
    params = _params_schema(fn)
    decl_providers = getattr(fn, "__jasper_tool_providers__", None)
    decl_timeout = getattr(fn, "__jasper_tool_timeout__", DEFAULT_TOOL_TIMEOUT_SEC)
    decl_llm_desc = getattr(fn, "__jasper_tool_llm_description__", None)
    decl_labels = getattr(fn, "__jasper_tool_labels__", ())
    decl_log_payload = getattr(fn, "__jasper_tool_log_payload__", True)
    decl_log_args = getattr(fn, "__jasper_tool_log_args__", True)
    decl_untrusted_output = getattr(fn, "__jasper_tool_untrusted_output__", False)
    decl_consequential = getattr(fn, "__jasper_tool_consequential__", False)
    if not asyncio.iscoroutinefunction(fn):
        # `dispatch_tool` runs a non-coroutine fn INLINE on the voice event
        # loop, and the timeout cannot preempt a sync body that never yields,
        # so a slow sync tool stalls wake detection and audio playout.
        log_event(
            logger,
            "tool.sync_fn",
            tool=declared,
            dispatch_timeout_sec=DEFAULT_TOOL_TIMEOUT_SEC,
            level=logging.WARNING,
        )
    definition = ToolDefinition(
        name=declared,
        description=desc,
        parameters=params,
        providers=decl_providers,
        timeout=decl_timeout,
        log_payload=decl_log_payload,
        log_args=decl_log_args,
        llm_description=decl_llm_desc,
        labels=decl_labels,
        untrusted_output=decl_untrusted_output,
        consequential=decl_consequential,
    )
    return Tool(definition=definition, executor=PythonExecutor(fn))


def _redacted_mapping_preview(values: dict[str, Any]) -> str:
    preview = repr(values)
    keys = ",".join(sorted(str(k) for k in values))
    return f"<redacted keys={keys or '-'} len={len(preview)}>"


def _args_preview(tool: Tool, args: dict[str, Any]) -> str:
    if not tool.log_args:
        return _redacted_mapping_preview(args)
    return repr(args)


def _payload_preview(tool: Tool, payload: dict[str, Any]) -> str:
    preview = repr(payload)
    if not tool.log_payload:
        return f"<redacted len={len(preview)}>"
    if len(preview) > 240:
        preview = preview[:237] + "..."
    return preview


def _params_schema(fn: Callable[..., Any]) -> dict[str, Any]:
    sig = inspect.signature(fn)
    hints = typing.get_type_hints(fn)
    properties: dict[str, Any] = {}
    required: list[str] = []
    for pname, param in sig.parameters.items():
        if pname in {"self", "cls"}:
            continue
        annotation = hints.get(pname, str)
        properties[pname] = _annotation_to_schema(annotation)
        if param.default is inspect.Parameter.empty:
            required.append(pname)
    schema: dict[str, Any] = {"type": "object", "properties": properties}
    if required:
        schema["required"] = required
    return schema


def _annotation_to_schema(annotation: Any) -> dict[str, Any]:
    origin = typing.get_origin(annotation)
    # `typing.Union` matches Optional[X] / Union[...]; `types.UnionType` matches
    # `X | None`, a *separate* origin on Python 3.10-3.13 (the Pi runs 3.13).
    # Without both, an `int | None` param silently degrades to the catch-all
    # {"type": "string"}.
    if origin is typing.Union or origin is types.UnionType:
        args = [a for a in typing.get_args(annotation) if a is not type(None)]
        if len(args) == 1:
            return _annotation_to_schema(args[0])
    if origin is typing.Literal:
        members = typing.get_args(annotation)
        # A mixed-type literal falls back to a bare string schema: the providers
        # can't validate a heterogeneous enum.
        if members and all(isinstance(m, str) for m in members):
            return {"type": "string", "enum": list(members)}
        return {"type": "string"}
    if origin in (list, tuple):
        item_args = typing.get_args(annotation)
        if item_args:
            return {"type": "array", "items": _annotation_to_schema(item_args[0])}
        return {"type": "array"}
    if annotation in _PY_TO_JSON:
        return {"type": _PY_TO_JSON[annotation]}
    if isinstance(annotation, type) and issubclass(annotation, str):
        return {"type": "string"}
    return {"type": "string"}


async def dispatch_tool(
    registry: ToolRegistry, name: str, args: dict[str, Any],
) -> dict[str, Any]:
    """Run one model-issued tool call; return the JSON-able payload dict the
    model should see back. Every session adapter routes through it, so the
    behaviour cannot drift between providers.

      * unknown tool     -> ``{"error": "unknown tool <name>"}``
      * per-tool timeout -> ``{"error": "<name> timed out"}`` at
                            ``tool.timeout``; execution retains the registry
                            slot until it finishes
      * any other error  -> ``{"error": str(exc)}``
      * dict result      -> passed straight through
      * scalar result    -> wrapped as ``{"value": <result>}``
      * registered call  -> the optional host observer sees ``called`` then
                            ``completed``; its failure never changes the payload
    """
    tool = registry.get(name)
    if tool is None:
        log_event(
            logger,
            "tool.dispatch_unknown",
            name=name,
            args=_redacted_mapping_preview(args),
            level=logging.WARNING,
        )
        return {"error": f"unknown tool {name}"}

    try:
        observer = registry.dispatch_observer() if registry.dispatch_observer else None
    except Exception as exc:  # noqa: BLE001
        logger.warning("tool %s observer binding failed: %s", name, exc)
        observer = None
    await _notify_dispatch_observer(observer, "called", name)
    log_event(logger, "tool.dispatch_start", name=name, args=_args_preview(tool, args))
    t_fn = _time.monotonic()
    try:
        out = await registry._execute(tool, args)
        payload = out if isinstance(out, dict) else {"value": out}
        fn_ms = (_time.monotonic() - t_fn) * 1000
        # Weather/subway responses can be 4-8 KB and flood the journal.
        preview = _payload_preview(tool, payload)
        log_event(logger, "tool.dispatch_done", name=name, fn_ms=round(fn_ms), payload=preview)
    except asyncio.TimeoutError:
        fn_ms = (_time.monotonic() - t_fn) * 1000
        logger.warning("tool %s fn TIMED OUT after %.0fms", name, fn_ms)
        payload = {"error": f"{name} timed out"}
    except Exception as e:  # noqa: BLE001
        fn_ms = (_time.monotonic() - t_fn) * 1000
        logger.warning("tool %s fn RAISED after %.0fms: %s", name, fn_ms, e)
        payload = {"error": str(e)}
    await _notify_dispatch_observer(observer, "completed", name)
    return payload


async def _notify_dispatch_observer(
    observer: Callable[[str, str], Awaitable[None]] | None,
    stage: str,
    name: str,
) -> None:
    """Observer failure does not change the tool result."""
    if observer is None:
        return
    try:
        await asyncio.wait_for(
            observer(stage, name),
            timeout=_DISPATCH_OBSERVER_TIMEOUT_SEC,
        )
    except asyncio.TimeoutError:
        logger.warning(
            "tool %s lifecycle observer timed out at %s",
            name,
            stage,
        )
    except Exception as e:  # noqa: BLE001
        logger.warning(
            "tool %s lifecycle observer failed at %s: %s",
            name, stage, e,
        )
