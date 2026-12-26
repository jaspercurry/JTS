# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import asdict
from functools import partial
from types import SimpleNamespace

import httpcore
import httpx
import pytest

from jasper.tools.home_assistant_client import (
    CONVERSATION_ID_TTL_SEC,
    OUTCOME_AGENT_ERROR,
    OUTCOME_AUTH,
    OUTCOME_INTENT_MISS,
    OUTCOME_NETWORK,
    OUTCOME_NOT_HA,
    OUTCOME_OK,
    OUTCOME_PARSE_ERROR,
    OUTCOME_TIMEOUT,
    HAClient,
    build_ha_client,
    read_ha_env_file,
)
from jasper.voice.prompt import build_system_instruction
from jasper.web import home_assistant_setup

URL = "http://homeassistant.local:8123"


@pytest.mark.parametrize("hostname", ["jts.local", "jts2.local"])
@pytest.mark.parametrize(("option", "page"), [
    ("ha_configured", "assistant/ha/"), ("transit_configured", "assistant/transit/")])
def test_the_prompt_sends_a_person_to_the_setup_page_of_this_speaker(hostname, option, page):
    """Without it the model answered "turn on the lights" with other tools."""
    nudged = build_system_instruction(location="", hostname=hostname, **{option: False})
    assert f"{hostname}/{page}" in nudged
    assert nudged.count(f"/{page}") == nudged.count(f"{hostname}/{page}")
    for options in ({option: True}, {}):
        assert page not in build_system_instruction(location="", hostname=hostname, **options)


class _HomeAssistant:
    """Answers requests in order (the last one repeats) and keeps them."""

    def __init__(self, *answers: httpx.Response | Exception) -> None:
        self.answers = list(answers)
        self.requests: list[httpx.Request] = []
        self.now = 1000.0

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        answer = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
        if isinstance(answer, Exception):
            raise answer
        return httpx.Response(answer.status_code, content=answer.content)

    def client(self, **options) -> HAClient:
        # A transport without a socket: nothing to close.
        http = httpx.AsyncClient(transport=httpx.MockTransport(self))
        return HAClient(url=URL, token="test-token", http=http, clock=lambda: self.now, **options)

    @property
    def bodies(self) -> list[dict]:
        return [json.loads(request.content) for request in self.requests]


def _spoken(speech: str = "Done.", kind: str = "action_done", *, form: str = "plain", **fields) -> httpx.Response:
    """The body of /api/conversation/process (homeassistant/helpers/intent.py)."""
    code = fields.pop("code", None)
    return httpx.Response(200, json={
        "response": {"response_type": kind, "speech": {form: {"speech": speech, "extra_data": None}}, "card": {},
                     "language": "en", "data": {"code": code} if code else fields.pop("data", {})},
        "conversation_id": "conv-A", "continue_conversation": False, **fields})


@pytest.mark.parametrize("url", [f"{URL}/", f"{URL}/api", f"{URL}/api/", URL])
def test_a_pasted_url_becomes_the_base_url(url):
    assert HAClient(url=url, token="t").url == URL


async def test_a_query_is_posted_with_the_token_and_only_the_options_that_are_set():
    ha = _HomeAssistant(_spoken())
    await ha.client().process("  turn on the lights ")
    await ha.client(agent_id=" conversation.openai ", language="es").process("enciende las luces")
    assert [(request.method, str(request.url), request.headers["Authorization"]) for request in ha.requests] == [
        ("POST", f"{URL}/api/conversation/process", "Bearer test-token")] * 2
    assert ha.bodies == [{"text": "turn on the lights", "language": "en"},
                         {"text": "enciende las luces", "language": "es", "agent_id": "conversation.openai"}]


@pytest.mark.parametrize(("answer", "outcome", "speech", "kind", "code"), [
    (_spoken("The lights are on."), OUTCOME_OK, "The lights are on.", "action_done", None),
    (_spoken("72 degrees.", "query_answer", data={"success": []}), OUTCOME_OK, "72 degrees.", "query_answer", None),
    (_spoken("<speak>Done.</speak>", form="ssml"), OUTCOME_OK, "<speak>Done.</speak>", "action_done", None),
    # A miss for the log, but its words are the answer to the person.
    *((_spoken("I know no bedroom xyz.", "error", code=code), OUTCOME_INTENT_MISS, "I know no bedroom xyz.", "error", code)
      for code in ("no_intent_match", "no_valid_targets", "failed_to_handle")),
])
async def test_the_words_of_home_assistant_are_what_the_model_speaks(answer, outcome, speech, kind, code):
    result = await _HomeAssistant(answer).client().process("turn on the lights")
    assert (result.outcome, result.speech, result.success) == (outcome, speech, True)
    assert result.as_tool_result() == {
        "spoken_response": speech, "success": True, "response_type": kind, "error_code": code, "error_detail": ""}


@pytest.mark.parametrize(("answer", "outcome"), [
    # Nothing to say, whatever it did.
    (_spoken(""), OUTCOME_PARSE_ERROR),
    (_spoken("", "error", code="failed_to_handle"), OUTCOME_INTENT_MISS),
    (_spoken("", "error", code="no_intent_match"), OUTCOME_INTENT_MISS),
    (httpx.Response(401), OUTCOME_AUTH),
    (httpx.Response(500), OUTCOME_AGENT_ERROR),
    (httpx.Response(418), OUTCOME_PARSE_ERROR),
    (httpx.Response(200, text="not json {{{"), OUTCOME_PARSE_ERROR),
    (httpx.ConnectError("refused"), OUTCOME_NETWORK),
    (httpx.ReadTimeout("slow"), OUTCOME_TIMEOUT),
])
async def test_a_failure_has_a_reason_that_the_model_can_tell(answer, outcome):
    ha = _HomeAssistant(answer)
    result = await ha.client().process("turn on the lights")
    assert (result.outcome, result.success) == (outcome, False)
    assert result.as_tool_result()["error_detail"]
    # A second try could run a script twice.
    assert len(ha.requests) == 1


async def test_a_failure_of_the_link_has_words_of_its_own():
    spoken = {(await _HomeAssistant(answer).client().process("lights")).speech for answer in (
        httpx.Response(401), httpx.Response(500), httpx.Response(418), httpx.ConnectError("refused"), httpx.ReadTimeout("slow"))}
    assert len(spoken) == 5 and all(spoken)


async def test_an_empty_query_is_never_sent():
    ha = _HomeAssistant(_spoken())
    assert (await ha.client().process("   ")).outcome == OUTCOME_PARSE_ERROR
    assert ha.requests == []


async def test_a_conversation_goes_on_only_while_home_assistant_asks_and_for_a_time():
    ha = _HomeAssistant(_spoken(conversation_id="A", continue_conversation=True),
                        _spoken(conversation_id="B", continue_conversation=True),
                        _spoken(conversation_id="C"),
                        _spoken(conversation_id="D", continue_conversation=True), _spoken())
    client = ha.client()
    assert client.conversation_id is None
    held = []
    for pause in (0.0, 10.0, 10.0, 1.0, CONVERSATION_ID_TTL_SEC + 1.0):
        ha.now += pause
        await client.process("go on")
        held.append(client.conversation_id)
    assert held == ["A", "B", None, "D", None]
    # The id that came back last is the one that counts.
    assert [body.get("conversation_id") for body in ha.bodies] == [None, "A", "B", None, None]

    ha.answers = [_spoken(conversation_id="E", continue_conversation=True)]
    await client.process("ask")
    ha.now += CONVERSATION_ID_TTL_SEC - 1.0
    assert client.conversation_id == "E"
    ha.now += 2.0
    assert client.conversation_id is None


@pytest.mark.parametrize("token", ["ha-secret-marker\ninvalid", "ha-secret-marker\u2603"])
@pytest.mark.parametrize("operation", ["probe_health", "process", "config", "list_agents", "verify", "ready"])
def test_malformed_token_absent_from_logs_and_responses(token, operation, monkeypatch, caplog):
    transport = httpx.AsyncHTTPTransport()
    transport._pool = httpcore.AsyncConnectionPool(network_backend=httpcore.AsyncMockBackend([]))
    monkeypatch.setattr(httpx, "AsyncClient", partial(httpx.AsyncClient, transport=transport))

    async def request():
        client = HAClient(url=URL, token=token)
        try:
            if operation == "process":
                return asdict(await client.process("turn on the lights"))
            result = await getattr(client, operation)()
            return asdict(result) if operation == "probe_health" else result
        finally:
            await client.aclose()

    with caplog.at_level(logging.DEBUG, logger="jasper"):
        if operation in ("verify", "ready"):
            result = getattr(home_assistant_setup, f"{operation}_sync")(URL, token)
            assert result["ok"] is False
        else:
            result = asyncio.run(request())
            if operation in ("probe_health", "process"):
                assert result["outcome"] == OUTCOME_NETWORK
            else:
                assert result == ([] if operation == "list_agents" else None)

    assert caplog.records
    for record in caplog.records:
        assert "ha-secret-marker" not in repr(vars(record))
        assert record.exc_info is None
    assert "ha-secret-marker" not in json.dumps(result)


@pytest.mark.parametrize(("answer", "outcome", "status"), [
    (httpx.Response(200, json={"message": "API running."}), OUTCOME_OK, 200),
    (httpx.Response(401), OUTCOME_AUTH, 401),
    (httpx.Response(403), OUTCOME_AUTH, 403),
    (httpx.Response(503), OUTCOME_AGENT_ERROR, 503),
    (httpx.Response(404), OUTCOME_NOT_HA, 404),
    (httpx.Response(200, json={"message": "Something else"}), OUTCOME_NOT_HA, 200),
    (httpx.Response(200, json=["not", "a", "dict"]), OUTCOME_PARSE_ERROR, 200),
    (httpx.Response(200, text="<html>not json</html>"), OUTCOME_PARSE_ERROR, 200),
    (httpx.ConnectError("refused"), OUTCOME_NETWORK, None),
    (httpx.ConnectTimeout("slow"), OUTCOME_TIMEOUT, None),
])
async def test_probe_health_names_the_failure_mode(answer, outcome, status):
    ha = _HomeAssistant(answer)
    probe = await ha.client().probe_health()
    assert (probe.outcome, probe.status) == (outcome, status)
    assert [request.url.path for request in ha.requests] == ["/api/"]


STATES = [{"entity_id": "conversation.home_assistant", "state": "x", "attributes": {"friendly_name": "Home Assistant"}},
          {"entity_id": "conversation.openai", "state": "x", "attributes": {"friendly_name": "OpenAI"}},
          {"entity_id": "light.bedroom", "state": "off", "attributes": {"friendly_name": "Bedroom"}}]


@pytest.mark.parametrize(("method", "path", "answer", "expected", "nothing"), [
    ("config", "/api/config", {"location_name": "Home", "version": "2026.5.1"},
     {"location_name": "Home", "version": "2026.5.1"}, None),
    ("list_agents", "/api/states", STATES,
     [{"entity_id": "conversation.home_assistant", "name": "Home Assistant"},
      {"entity_id": "conversation.openai", "name": "OpenAI"}], []),
])
async def test_a_read_answers_its_facts_or_nothing(method, path, answer, expected, nothing):
    ha = _HomeAssistant(httpx.Response(200, json=answer), httpx.Response(500, text="boom"))
    client = ha.client()
    assert await getattr(client, method)() == expected
    assert await getattr(client, method)() == nothing
    assert {request.url.path for request in ha.requests} == {path}


@pytest.mark.parametrize("enabled", [True, False])
def test_there_is_a_client_only_when_home_assistant_is_enabled(enabled):
    client = build_ha_client(SimpleNamespace(
        ha_enabled=enabled, ha_url=URL, ha_token="abc", ha_agent_id="conversation.x", ha_verify_ssl=True))
    assert (client and (client.url, client.agent_id)) == ((URL, "conversation.x") if enabled else None)


@pytest.mark.parametrize(("content", "expected"), [
    (None, {}),
    ("JASPER_HA_URL=http://x:8123\nJASPER_HA_TOKEN=tok\nJASPER_HA_AGENT_ID=conversation.x\n",
     {"JASPER_HA_URL": "http://x:8123", "JASPER_HA_TOKEN": "tok", "JASPER_HA_AGENT_ID": "conversation.x"}),
    ("# comment\n\nJASPER_HA_URL=   http://x:8123   \n   \n  # indented\nno equals sign\nJASPER_HA_TOKEN=tok\n",
     {"JASPER_HA_URL": "http://x:8123", "JASPER_HA_TOKEN": "tok"}),
    # A token is base64 and can end in padding.
    ("JASPER_HA_TOKEN=eyJ0eXAi.eyJpc3M9aWQ=.sig==\n", {"JASPER_HA_TOKEN": "eyJ0eXAi.eyJpc3M9aWQ=.sig=="}),
    ("JASPER_HA_URL=\"http://x:8123\"\nJASPER_HA_TOKEN='quoted-token=='\n",
     {"JASPER_HA_URL": "http://x:8123", "JASPER_HA_TOKEN": "quoted-token=="}),
], ids=["missing", "plain", "noise", "padding", "quoted"])
def test_read_ha_env_file(tmp_path, content, expected):
    path = tmp_path / "ha.env"
    if content is not None:
        path.write_text(content)
    assert read_ha_env_file(str(path)) == expected


@pytest.mark.parametrize("raw", [
    "192.168.1.42", "homeassistant.local", "uuid.local.", "fe80::1", "::1", "2001:db8::42", "[fe80::1]", ""])
def test_an_ipv6_address_gets_the_brackets_of_a_url(raw):
    """RFC 3986: discovery finds the address without them."""
    bare = raw.count(":") > 1 and not raw.startswith("[")
    assert home_assistant_setup._bracket_ipv6(raw) == (f"[{raw}]" if bare else raw)
