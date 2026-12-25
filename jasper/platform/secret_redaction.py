# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""The one Python redactor for text bound for logs, ``/state`` or doctor.

See ADR-0243.
"""
from __future__ import annotations

import json
import re
from collections.abc import Iterable

# The project's secret-env-name convention: such a name may live only in a secret
# compartment.
SECRET_ENV_SUFFIX_RE = r"_(?:API_KEY|TOKEN|SECRET|PSK|PASSWORD|PASSPHRASE)"

# The convention plus one older key. `JASPER_MTA_BUSTIME_KEY` is also a documented
# `/etc/jasper/jasper.env` key, so a consumer asking which names belong *only* in a
# compartment uses the suffix rule above. Keep in step with
# `JASPER_SECRET_ENV_NAME_RE` in scripts/_diagnostic_redaction.sh.
SECRET_ENV_NAME_RE = (
    rf"(?:[A-Za-z_][A-Za-z0-9_]*{SECRET_ENV_SUFFIX_RE}|JASPER_MTA_BUSTIME_KEY)"
)

# A value run scoped to its own quote character. The closing quote is optional so a
# body clipped mid-value still redacts; `\n` is excluded so an unterminated quote
# cannot swallow the following lines.
_QUOTED = r"'[^'\n]*'?|\"[^\"\n]*\"?"
# Where a bare (unquoted) secret value ends. `.` stays inside the run: a JWT is three
# dot-joined parts, so a period after `<redacted>` is re-eaten on a second pass rather
# than a token tail surviving the first.
_BARE = r"[^'\"\s,;}\])&]"

# An env-file or `NAME: value` line. The value runs to end of line, which is the only way
# a space-bearing WPA passphrase comes out whole.
_ENV_LINE_RE = re.compile(
    rf"(?m)^([ \t]*{SECRET_ENV_NAME_RE}[ \t]*[=:][ \t]*).*$",
)

# systemd `Environment="NAME=value with spaces"`. The backreference scopes the run to the
# opening quote, so an apostrophe inside a double-quoted value does not end it early.
_ENV_QUOTED_RE = re.compile(
    rf"(['\"])({SECRET_ENV_NAME_RE}=)(?:(?!\1)[^\n])*\1",
)

# A convention-named assignment anywhere on the line, value to the next whitespace. `&`,
# `)`, `,`, `;` and `}` are legal WPA passphrase characters that `_BARE` stops at, so
# without this a mid-line PSK leaks its tail. A quote *before* the name is
# `_ENV_QUOTED_RE`'s shape.
_ENV_ASSIGN_RE = re.compile(
    rf"(?<![A-Za-z0-9_'\"])({SECRET_ENV_NAME_RE}=)(?:{_QUOTED}|\S+)",
)

_BEARER_RE = re.compile(r"(?i)\b(Bearer)\s+[A-Za-z0-9._~+/=-]{8,}")

# The rest of an `Authorization` value, as ordered branches: a quoted value; `Digest`,
# whose credential is comma-separated parameters to end of line; a named scheme with one
# value, quoted or bare; an unnamed scheme whose value clears `_SECRET_WORD_RE`'s
# 8-character WPA floor; a bare value. Bare runs stop at `_BARE`'s delimiters so a second
# pass over redacted text leaves the closing quote, brace or `&` in place. The lookahead
# spares a value `_BEARER_RE` already took, but only when the placeholder ends its token: a
# secret glued onto `<redacted>` must still redact.
_AUTHORIZATION_RE = re.compile(
    r"(?i)(?<![A-Za-z0-9])(authorization['\"]?[ \t]*[=:][ \t]*)"
    rf"(?!(?:[A-Za-z]+[ \t]+)?<redacted>(?!{_BARE}))"
    rf"(?:{_QUOTED}"
    r"|digest[ \t]+.*"
    rf"|(?:basic|bearer|token|negotiate|ntlm)[ \t]+(?:{_QUOTED}|{_BARE}+)"
    rf"|[A-Za-z]+[ \t]+{_BARE}{{8,}}"
    rf"|{_BARE}+)",
)

# URL user-info: a failed fetch echoes the whole remote back, credentials included.
# RFC 3986 userinfo holds no `/`, `?` or `#`, so excluding those keeps the run inside the
# authority. The colon is not required: git and pip both carry a token as the whole
# userinfo, or as the password half of an empty user.
_URL_CREDENTIAL_RE = re.compile(r"(https?://)[^/?#\s@]+@")

# NetworkManager names a *property* `802-11-wireless-security.psk`, and its "property is
# invalid" error reaches the wizard's banner. Only that prose is spared; NM's own echo
# shape `.psk: <value>` still redacts.
_NOT_NM_PROPERTY = r"(?![ \t]*[=:][ \t]*property\b)"

# The left boundary is a lookbehind, not `\b`, which cannot match between `_` and a letter
# and so misses the project's own `*_API_KEY` names. `[ \t]` around the separator, not
# `\s`, so it cannot cross a newline. `)` and `&` stay out of the bare run so `repr(e)`
# keeps its paren and a query string keeps the parameters after the secret.
_KEY_VALUE_RE = re.compile(
    r"(?i)(?<![A-Za-z0-9])"
    r"((?:api[_-]?key|bustime[_-]?key|token|secret|password|passphrase"
    rf"|x-jts-household|psk{_NOT_NM_PROPERTY})"
    r"['\"]?[ \t]*[=:][ \t]*)"
    rf"(?:{_QUOTED}|{_BARE}+)",
)

# A keyword introducing a value, in the two shapes that are not `NAME=`.
#
# After an unquoted colon the value runs to end of line: such a passphrase is words, not
# one token. That branch stays unguarded even when the value opens `<redacted>`, because it
# sweeps up the rest of a multi-word value that `_KEY_VALUE_RE` only partly redacted.
#
# After a space it is one run, floored at 8 (the WPA minimum, below which prose such as
# "password reset link sent" gets eaten) unless it opens with a quote, which shell escaping
# puts *inside* the token (`'don'\''t'`). This branch IS guarded against a value that is
# already `<redacted>` as a whole token, because re-matching the placeholder the literal
# pass leaves on an echoed nmcli PSK (net.wifi._readable_nmcli_error) would swallow a
# trailing quote; a secret glued onto the placeholder still redacts.
#
# `wpa-psk` is a key-mgmt value, not a secret. An unmatched group renders empty, so one
# template serves both shapes.
_SECRET_WORD_RE = re.compile(
    rf"(?im)(?<![A-Za-z0-9])(password|passphrase|(?<!wpa-)psk){_NOT_NM_PROPERTY}"
    rf"(?:([ \t]*:[ \t]*)\S.*$"
    rf"|([ \t]+)(?!<redacted>(?![^\s'\"]))(?:(?:{_QUOTED})\S*|\S{{8,}}))",
)

# `key` and `code` alone: `code` is the single-use OAuth authorization code, which reaches
# a wizard's stdlib request line verbatim. Anchored on `[?&]` so prose ("error code: 404")
# is untouched. `state` stays readable: a CSRF nonce is spent by the time it is logged.
_URL_PARAM_RE = re.compile(r"(?i)([?&](?:key|code)=)[^&\s'\"<>]+")

# Live provider key prefixes: Google (AIza), OpenAI (sk-), xAI (xai-), Google OAuth client
# secret (GOCSPX-).
_KEY_PREFIX_RE = re.compile(
    r"(?<![A-Za-z0-9])(?:AIza|sk-|xai-|GOCSPX-)[A-Za-z0-9_-]{8,}",
)

_RULES: tuple[tuple[re.Pattern[str], str], ...] = (
    (_BEARER_RE, r"\1 <redacted>"),
    (_AUTHORIZATION_RE, r"\1<redacted>"),
    (_URL_CREDENTIAL_RE, r"\1<redacted>@"),
    (_ENV_LINE_RE, r"\1<redacted>"),
    (_ENV_QUOTED_RE, r"\1\2<redacted>\1"),
    (_ENV_ASSIGN_RE, r"\1<redacted>"),
    (_KEY_VALUE_RE, r"\1<redacted>"),
    (_SECRET_WORD_RE, r"\1\2\3<redacted>"),
    (_URL_PARAM_RE, r"\1<redacted>"),
    (_KEY_PREFIX_RE, "<redacted>"),
)


def redact_secrets(message: str, literals: Iterable[str] = ()) -> str:
    """Replace anything credential-shaped in `message` with `<redacted>`.

    `literals` are secret values the caller holds. They are replaced first and by value,
    the only way a credential in an unrecognised shape comes out (ADR-0243).
    """
    literals = tuple(literals)
    # JSON escapes belong to the serializer: regex replacement can split a quoted
    # credential and leave its tail in the journal.
    if message.lstrip().startswith(("{", "[")):
        try:
            value = json.loads(message)
            redacted = _redact_json(value, literals)
            return message if redacted == value else json.dumps(redacted)
        except json.JSONDecodeError:
            pass
        except (ValueError, RecursionError):
            return json.dumps("<redacted>")
    return _redact_text(message, literals)


def _redact_json(value: object, literals: tuple[str, ...]) -> object:
    if isinstance(value, dict):
        result = {}
        for key, item in value.items():
            probe = f"{key}=redaction-probe"
            result[_redact_text(key, literals)] = (
                "<redacted>" if _redact_text(probe, ()) != probe
                else _redact_json(item, literals)
            )
        return result
    if isinstance(value, list):
        return [_redact_json(item, literals) for item in value]
    if isinstance(value, str):
        return redact_secrets(value, literals)
    text = json.dumps(value)
    return value if _redact_text(text, literals) == text else "<redacted>"


def _redact_text(message: str, literals: Iterable[str]) -> str:
    for literal in literals:
        if literal:
            message = message.replace(literal, "<redacted>")
    for pattern, replacement in _RULES:
        message = pattern.sub(replacement, message)
    return message
