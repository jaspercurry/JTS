# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""One case table for both redactors."""
from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path

import pytest

from jasper.platform.secret_redaction import (
    SECRET_ENV_NAME_RE,
    SECRET_ENV_SUFFIX_RE,
    redact_secrets,
)

from tests.secret_env_fixtures import PUBLIC_ENV_NAMES, SECRET_ENV_NAMES

ROOT = Path(__file__).resolve().parents[2]
_BASH_REDACTOR = ROOT / "scripts" / "_diagnostic_redaction.sh"

_HTTPX_REPR = (
    "HTTPStatusError(\"Server error '500' for url "
    "'https://bt.mta.info/api/?key=%s&x=y'\")"
)

# (id, text, expected, also_in_the_bash_redactor's_mandate)
CASES: tuple[tuple[str, str, str, bool], ...] = (
    ("env_double_quoted", 'OPENAI_API_KEY="sk-proj-QuOtEd0123456789"',
     "OPENAI_API_KEY=<redacted>", True),
    ("env_single_quoted", "JASPER_HA_TOKEN='eyJhbG.SiNgLe.QuOtEd99'",
     "JASPER_HA_TOKEN=<redacted>", True),
    ("env_colon_separator", "JASPER_HA_TOKEN: eyJhbGciCoLoN9876",
     "JASPER_HA_TOKEN: <redacted>", True),
    ("env_value_with_spaces", "JASPER_WIFI_PSK=my long wifi passphrase",
     "JASPER_WIFI_PSK=<redacted>", True),
    # No key that the project defines today has these suffixes.
    ("env_password_suffix", "SMB_PASSWORD=hunter2xylophone",
     "SMB_PASSWORD=<redacted>", True),
    ("env_passphrase_suffix", "BACKUP_PASSPHRASE=correct horse battery staple",
     "BACKUP_PASSPHRASE=<redacted>", True),
    ("env_inline_in_log_line",
     "2026-09-05 voice[1]: rejected OPENAI_API_KEY=sk-proj-LoGgEd01234567 invalid",
     "2026-09-05 voice[1]: rejected OPENAI_API_KEY=<redacted> invalid", True),
    ("env_inline_quoted_values",
     "started SPOTIFY_CLIENT_SECRET='two words' JASPER_WIFI_PSK=\"wifi words\" ok",
     "started SPOTIFY_CLIENT_SECRET=<redacted> JASPER_WIFI_PSK=<redacted> ok", True),
    # A value that holds the other quote character: a run scoped to one quote stops early.
    ("env_inline_double_quoted_apostrophe",
     "env JASPER_WIFI_PSK=\"don't tell anyone\" python",
     "env JASPER_WIFI_PSK=<redacted> python", True),
    ("systemd_environment_bare", "Environment=OPENAI_API_KEY=sk-live1234",
     "Environment=OPENAI_API_KEY=<redacted>", True),
    ("systemd_environment_double_quoted", 'Environment="JASPER_WIFI_PSK=two words"',
     'Environment="JASPER_WIFI_PSK=<redacted>"', True),
    ("systemd_environment_single_quoted",
     "Environment='SPOTIFY_CLIENT_SECRET=quoted secret'",
     "Environment='SPOTIFY_CLIENT_SECRET=<redacted>'", True),
    ("systemd_environment_apostrophe_in_value",
     "Environment=\"JASPER_WIFI_PSK=it's mine\"",
     'Environment="JASPER_WIFI_PSK=<redacted>"', True),
    # systemd.exec(5) allows several assignments on one Environment= line, as shell words.
    ("systemd_environment_multi_assignment",
     'Environment="VAR1=word1 word2" JASPER_WIFI_PSK=word3 "OPENAI_API_KEY=$word 5 6"',
     'Environment="VAR1=word1 word2" JASPER_WIFI_PSK=<redacted> '
     '"OPENAI_API_KEY=<redacted>"', True),
    ("execstart_env_quoted_assignment",
     "ExecStart=/usr/bin/env 'JASPER_HA_TOKEN=eyJ abc' /opt/x",
     "ExecStart=/usr/bin/env 'JASPER_HA_TOKEN=<redacted>' /opt/x", True),
    # Only the value is quoted: the bare-run expression would cut it at the first space.
    ("systemd_environment_quoted_value",
     'Environment=JASPER_WIFI_PSK="two words here"',
     "Environment=JASPER_WIFI_PSK=<redacted>", True),
    ("url_key_param", "GET https://bt.mta.info/api?key=0d4e6c2a9f1b&lat=1",
     "GET https://bt.mta.info/api?key=<redacted>&lat=1", True),
    ("url_key_param_not_first", "https://example.com/?lat=40.65&key=ABC123XYZ&lon=-73.9",
     "https://example.com/?lat=40.65&key=<redacted>&lon=-73.9", True),
    ("httpx_error_repr_with_url", _HTTPX_REPR % "SECRET_VAL",
     _HTTPX_REPR % "<redacted>", True),
    # The OAuth code is a credential in a request line; `state` is a spent CSRF nonce. Python
    # only: no KEY=value file that the bash redactor guards can hold one.
    ("url_oauth_callback_request_line",
     '"GET /callback?code=SECRET123&state=NONCE456 HTTP/1.1" 303 -',
     '"GET /callback?code=<redacted>&state=NONCE456 HTTP/1.1" 303 -', False),
    # The value run stops at `&` and `)`, because callers pass `repr(e)`.
    ("url_access_token_keeps_query_tail",
     "GET /api?access_token=abc123def&lat=40.6&lon=-73.9 200",
     "GET /api?access_token=<redacted>&lat=40.6&lon=-73.9 200", False),
    ("repr_keeps_closing_paren", "RuntimeError(api_key=sk-abcd1234efgh)",
     "RuntimeError(api_key=<redacted>)", False),
    ("json_refresh_token", '{"refresh_token": "1//0gABCDEFGHijk"}',
     '{"refresh_token": "<redacted>"}', False),
    ("json_api_key", '{"api_key": "sk-jsonAbCd12345678"}',
     '{"api_key": "<redacted>"}', False),
    ("json_api_key_with_apostrophe", '{"api_key":"ab\'cd1234efgh"}',
     '{"api_key": "<redacted>"}', False),
    ("json_spotify_access_token", '{"access_token": "BQAbCdEf1234567890"}',
     '{"access_token": "<redacted>"}', False),
    # `_supervisor` clips a provider body to `_SCAN_LIMIT` before it redacts, so the closing
    # quote can be absent.
    ("json_truncated_access_token", '{"access_token": "BQAbCdEf1234567890',
     '{"access_token": <redacted>', False),
    ("truncated_quoted_token", 'token="abcdefgh12345', "token=<redacted>", False),
    ("bearer_token", "Bearer eyJhbGciOiJIUzI1NiJ9xyz", "Bearer <redacted>", False),
    ("authorization_bearer", "Authorization: Bearer eyJhbGciOiJIUzI1NiAA",
     "Authorization: Bearer <redacted>", False),
    # The row above already took a `Bearer` value, and the run must stop at the value's own end.
    ("authorization_bearer_in_prose",
     "fatal: Authorization: Bearer FAKE-TOKEN-abc123 rejected",
     "fatal: Authorization: Bearer <redacted> rejected", False),
    ("authorization_assignment", "authorization=very-secret\nnetwork stalled",
     "authorization=<redacted>\nnetwork stalled", False),
    ("authorization_json_basic_scheme", '{"authorization": "Basic FAKE=="}',
     '{"authorization": "<redacted>"}', False),
    # Python only: no KEY=value shape that the bash redactor guards holds an HTTP header line.
    ("authorization_basic_header", "Authorization: Basic FAKE-B64-VALUE==",
     "Authorization: <redacted>", False),
    # The run stops at the quote: it would redact the scheme and leave the credential.
    ("authorization_basic_quoted_value", 'Authorization: Basic "FAKE-B64=="',
     "Authorization: <redacted>", False),
    # RFC 7616 spreads its credential over comma-separated parameters, so the value is the rest
    # of the line.
    ("authorization_digest_parameters",
     'Authorization: Digest username="alice", response="FAKEDIGEST"',
     "Authorization: <redacted>", False),
    # The wizard shows NetworkManager and OAuth refusals in its banner: the sentence must survive.
    ("authorization_refusal_prose",
     "authorization: user is not authorized to control networking",
     "authorization: <redacted> is not authorized to control networking", False),
    # With no newline the run goes to the end of the string: over-redaction is the safe direction.
    ("authorization_assignment_to_end_of_string",
     "authorization=FAKESWORDFISHTOKEN rejected",
     "authorization=<redacted>", False),
    ("url_user_info", "https://alice:FAKE-PW-xyz@example.test/repo.git",
     "https://<redacted>@example.test/repo.git", False),
    # The shapes that git and pip emit: an empty user half, and a token as the whole userinfo.
    ("url_user_info_empty_user", "https://:FAKE-PW@host.test/repo.git",
     "https://<redacted>@host.test/repo.git", False),
    ("url_user_info_token_only", "https://ghp_FAKETOKEN@github.test/x.git",
     "https://<redacted>@github.test/x.git", False),
    ("bare_openai_prefix", "Incorrect API key provided: sk-abcd1234efgh.",
     "Incorrect API key provided: <redacted>.", False),
    ("bare_google_prefix", "request denied for AIzaSyBareKey123456",
     "request denied for <redacted>", False),
    ("bare_xai_prefix", "auth failed key xai-BareKey12345678",
     "auth failed key <redacted>", False),
    ("bare_google_oauth_secret_prefix", "client rejected GOCSPX-BareCli3ntS3cr3t",
     "client rejected <redacted>", False),
    ("google_api_key_header", "x-goog-api-key: AIzaSyHeAdEr12345678",
     "x-goog-api-key: <redacted>", False),
    ("jts_household_header", "X-JTS-Household: kR3n9QpZ7sT2vX8b",
     "X-JTS-Household: <redacted>", False),
    ("jts_household_header_json", '{"X-JTS-Household": "kR3n9QpZ7sT2vX8b"}',
     '{"X-JTS-Household": "<redacted>"}', False),
    ("jts_household_header_repr", "{'X-JTS-Household': 'kR3n9QpZ7sT2vX8b'}",
     "{'X-JTS-Household': <redacted>}", False),
    ("nmcli_argv_psk", "nmcli dev wifi connect Home password hunter2xylophone",
     "nmcli dev wifi connect Home password <redacted>", False),
    ("nmcli_argv_quoted_psk", "nmcli device wifi connect 'My Net' password 'my long psk'",
     "nmcli device wifi connect 'My Net' password <redacted>", False),
    # NetworkManager echoes the rejected PSK on its property. Python only: bash knows env-name
    # shapes, not keywords.
    ("nm_psk_echo_spaced", "802-11-wireless-security.psk: hunter2xylophone",
     "802-11-wireless-security.psk: <redacted>", False),
    ("nm_psk_echo_terse", "802-11-wireless-security.psk:hunter2xylophone",
     "802-11-wireless-security.psk:<redacted>", False),
    # Shell escaping puts quote characters inside the token, so a run scoped to one quote stops
    # in the middle of the credential.
    ("password_shell_escaped_quote", "nmcli: password 'don'\\''t' rejected",
     "nmcli: password <redacted> rejected", False),
    # 7 characters: under the bare run's WPA floor, which quoting replaces.
    ("password_short_quoted", "nmcli: password 'sw0rd' rejected",
     "nmcli: password <redacted> rejected", False),
    # A passphrase after a colon is words, so the value runs to the end of the line. Python only.
    ("passphrase_colon_words", "Passphrase: correct horse battery",
     "Passphrase: <redacted>", False),
    ("password_colon_words", "password: two words", "password: <redacted>", False),
    ("psk_colon_words", "psk: three word psk", "psk: <redacted>", False),
    # Deliberate over-redaction: a rule that spares this prose also spares an all-lowercase PSK
    # that nmcli echoes, for which the wizard holds no literal.
    ("password_prose_over_redacted", "wifi password validation failed",
     "wifi password <redacted> failed", False),
    # Negatives: ordinary text neither redactor may touch.
    ("negative_prose_key", "the key is under the mat", "the key is under the mat", True),
    ("negative_tokenizer", "tokenizer=whisper rate=48000",
     "tokenizer=whisper rate=48000", True),
    ("negative_passwordless", "wifi profile is passwordless",
     "wifi profile is passwordless", True),
    ("negative_password_prose", "password reset link sent",
     "password reset link sent", True),
    ("negative_masked_display", "saved key sk-p…6789", "saved key sk-p…6789", True),
    ("negative_plain_kv", "backend=alsa sink=hw:0,0", "backend=alsa sink=hw:0,0", True),
    ("negative_wpa_psk_key_mgmt", "key-mgmt=wpa-psk connection activated",
     "key-mgmt=wpa-psk connection activated", True),
    # NetworkManager's message for a mistyped PSK: `.psk:` names a property, not a credential.
    ("negative_nm_psk_property_error",
     "Error: 802-11-wireless-security.psk: property is invalid",
     "Error: 802-11-wireless-security.psk: property is invalid", True),
    ("negative_basic_auth_prose", "Basic authentication failed for user",
     "Basic authentication failed for user", True),
    # A key at end of line must not reach across into the next one.
    ("negative_password_colon_block", "password:\n  reset_count: 3",
     "password:\n  reset_count: 3", False),
    # An `@` in the query is not user-info, so the run must not cross the port into it.
    ("negative_url_at_sign_in_query", "http://host.test:8080?u=a@b",
     "http://host.test:8080?u=a@b", False),
) + tuple(
    (f"name_{name.lower()}", f"{name}=S3CR3TV4LUE", f"{name}=<redacted>", True)
    for name in SECRET_ENV_NAMES
) + tuple(
    (f"public_{name.lower()}", f"{name}=pub1ic-1dent1f1er",
     f"{name}=pub1ic-1dent1f1er", True)
    for name in PUBLIC_ENV_NAMES
) + tuple(
    # A WPA passphrase is 8-63 printable ASCII, so each of these is legal in a PSK, and the run
    # must go to the next whitespace, as in bash.
    (f"env_inline_psk_with_{name}", f"started JASPER_WIFI_PSK=ab{ch}cd1234 ok",
     "started JASPER_WIFI_PSK=<redacted> ok", True)
    for name, ch in (
        ("ampersand", "&"), ("paren", ")"), ("comma", ","),
        ("semicolon", ";"), ("brace", "}"),
    )
)

_BASH_CASES = tuple((cid, text, expected) for cid, text, expected, m in CASES if m)


@pytest.fixture(scope="module")
def bash_redacted() -> dict[str, str]:
    assert not any("\n" in text for _, text, _ in _BASH_CASES)
    proc = subprocess.run(
        [
            "bash",
            "-c",
            f"set -euo pipefail; . {_BASH_REDACTOR}; redact_jasper_diagnostics",
        ],
        input="".join(f"{text}\n" for _, text, _ in _BASH_CASES),
        text=True,
        capture_output=True,
        check=True,
    )
    lines = proc.stdout.split("\n")[:-1]
    assert len(lines) == len(_BASH_CASES)
    return {cid: line for (cid, _, _), line in zip(_BASH_CASES, lines)}


@pytest.mark.parametrize(
    ("text", "expected"),
    [pytest.param(text, expected, id=cid) for cid, text, expected, _ in CASES],
)
def test_python_redactor(text: str, expected: str) -> None:
    assert redact_secrets(text) == expected


@pytest.mark.parametrize(
    ("cid", "expected"),
    [pytest.param(cid, expected, id=cid) for cid, _, expected in _BASH_CASES],
)
def test_bash_redactor(cid: str, expected: str, bash_redacted: dict[str, str]) -> None:
    assert bash_redacted[cid] == expected


@pytest.mark.parametrize("name", SECRET_ENV_NAMES)
def test_secret_env_name_pattern_covers_every_real_key(name: str) -> None:
    assert re.fullmatch(SECRET_ENV_NAME_RE, name) is not None


@pytest.mark.parametrize("name", PUBLIC_ENV_NAMES)
def test_secret_env_name_pattern_leaves_public_names_alone(name: str) -> None:
    assert re.fullmatch(SECRET_ENV_NAME_RE, name) is None


@pytest.mark.parametrize("literal", ["k(e)y+1*2", "two word secret"])
def test_a_caller_held_literal_is_replaced_whatever_shape_it_has(literal: str) -> None:
    """A pasted key in an unknown shape can be removed only by its literal value."""
    assert (
        redact_secrets(f"rejected {literal} upstream", [literal])
        == "rejected <redacted> upstream"
    )


@pytest.mark.parametrize("literal", ['synthetic-left"synthetic-right', "12345678"])
def test_json_literals_are_redacted_in_each_nested_value(literal: str) -> None:
    scalar = int(literal) if literal.isdigit() else literal
    text = json.dumps({"first": literal, "nested": [scalar], "count": 2})
    redacted = redact_secrets(text, iter([literal]))
    assert json.loads(redacted) == {
        "first": "<redacted>", "nested": ["<redacted>"], "count": 2,
    }
    assert redact_secrets(redacted, [literal]) == redacted


@pytest.mark.parametrize(
    "text",
    [
        '{"number":' + "9" * 5000 + ',' + json.dumps({"api_key": 'synthetic-left"SYNTHETIC_TAIL'})[1:],
        "[" * 1500 + json.dumps({"api_key": 'synthetic-left"SYNTHETIC_TAIL'}) + "]" * 1500,
    ],
)
def test_json_parser_limits_do_not_prevent_redaction(text: str) -> None:
    redacted = redact_secrets(text)
    assert "synthetic-left" not in redacted
    assert "SYNTHETIC_TAIL" not in redacted
    assert "<redacted>" in redacted
    json.loads(redacted)


@pytest.mark.parametrize(
    "text",
    [
        "headers={'Authorization': 'Bearer abcdefgh12345678'}",
        "Authorization=Bearer abcdefgh12345678&next=1",
        "[Authorization: Basic abcdefgh12345678]",
        "Authorization: Bearer abcdefgh12345678; Content-Type: t",
    ],
)
def test_redacting_twice_keeps_the_delimiter_after_the_placeholder(text: str) -> None:
    """The doctor redacts text that is already redacted: the second pass must not eat the
    delimiter after the placeholder."""
    once = redact_secrets(text)
    assert redact_secrets(once) == once
    assert once.endswith(text[-1])


def test_authorization_value_glued_to_the_placeholder_still_redacts() -> None:
    """A replaced literal can glue a further secret onto the `<redacted>` placeholder, so the
    guard may skip only a whole placeholder token."""
    assert (
        redact_secrets("Authorization: sekrit123abcXYZ", literals=["sekrit123"])
        == "Authorization: <redacted>"
    )


@pytest.mark.parametrize("name", SECRET_ENV_NAMES)
def test_the_suffix_rule_is_the_convention_without_the_key_predating_it(
    name: str,
) -> None:
    """`JASPER_MTA_BUSTIME_KEY` is also a documented `/etc/jasper/jasper.env` key, so the rule
    "this name may live only in a compartment" must not match it."""
    composed = rf"[A-Za-z_][A-Za-z0-9_]*{SECRET_ENV_SUFFIX_RE}"

    matched = re.fullmatch(composed, name) is not None

    assert matched is (name != "JASPER_MTA_BUSTIME_KEY")
