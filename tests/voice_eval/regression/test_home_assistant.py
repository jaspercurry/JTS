# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Home Assistant regression scenario — the `home_assistant` relay tool.
"""
from __future__ import annotations

import pytest

from tests.voice_eval.regression._guards import playback_skip as _ha_action_skip


PASS_K = 3


@pytest.mark.parametrize("trial", range(PASS_K))
async def test_lights_command_routes_to_home_assistant(harness, trial: int) -> None:
    """Asks 'turn on the living room lights' — the model must call
    `home_assistant` with the phrase relayed through, NOT answer
    conversationally and NOT route to a music tool."""
    if not harness.cfg.ha_enabled:
        pytest.skip(
            "voice-eval: Home Assistant not configured "
            "(JASPER_HA_URL + JASPER_HA_TOKEN required) — set them to run "
            "this scenario",
        )
    if _ha_action_skip():
        pytest.skip(
            "voice-eval: JASPER_VOICE_EVAL_SKIP_PLAYBACK=1 set — "
            "skipping Home Assistant scenario (it performs a real "
            "smart-home action)",
        )

    result = await harness.ask("turn on the living room lights")

    # 1. Trajectory — the model must call home_assistant, not deflect.
    call = result.tool_call("home_assistant")
    assert call is not None, (
        f"[trial {trial}] model did not call home_assistant. "
        f"Tool calls observed: "
        f"{[r.name for r in result.tool_call_records] or 'none'}. "
        f"If it answered conversationally ('I can't control lights'), "
        f"the docstring's device-control routing regressed. "
        f"See transcript: {result.transcript_path}"
    )
    if call.error:
        pytest.fail(
            f"[trial {trial}] tool raised: {call.error}. "
            f"See transcript: {result.transcript_path}",
        )

    # 2. Outcome — HA's documented result shape is present. We don't
    # require success=True because the eval HA may legitimately lack a
    # matching 'living room' light entity; an error response with a code
    # is still a valid relay. What we assert is the shape, so a future
    # change to HAResponse.as_tool_result that drops a key is caught.
    res = call.result or {}
    for key in ("spoken_response", "success", "response_type", "error_code"):
        assert key in res, (
            f"[trial {trial}] home_assistant result missing '{key}': "
            f"{res!r}. HAResponse.as_tool_result shape regressed. "
            f"See transcript: {result.transcript_path}"
        )

    # 3. Reality — the model relayed the smart-home intent (the args
    # carry a lights/living-room reference) rather than passing an empty
    # or unrelated query. The HA tool's docstring says to pass the
    # phrase close to verbatim; this catches a regression where the
    # model strips the request down to nothing.
    query = (call.args.get("query") or "").lower()
    assert ("light" in query or "living room" in query), (
        f"[trial {trial}] home_assistant called with query={call.args.get('query')!r}, "
        f"which doesn't carry the lights/living-room intent — the relay "
        f"dropped or rewrote the request. "
        f"See transcript: {result.transcript_path}"
    )

    # The spoken response must not be the "smart-home isn't set up"
    # conversational fallback (which only fires when the tool ISN'T
    # registered). Since the tool WAS called, a setup-redirect in the
    # speech means the model is confused about its own capability.
    result.require_spoken_text()
    spoken = result.spoken_text.lower()
    assert "jts.local/assistant/ha/" not in spoken and "isn't set up" not in spoken, (
        f"[trial {trial}] model spoke a smart-home-setup redirect even "
        f"though it called home_assistant — capability confusion. "
        f"Spoken text: {result.spoken_text!r}. "
        f"See transcript: {result.transcript_path}"
    )
