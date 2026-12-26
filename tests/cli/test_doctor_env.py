# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Unit tests for the jasper-doctor env domain."""

import os
from pathlib import Path

import pytest

from jasper.cli.doctor import env
from jasper.platform.env_load import parse_env_file

from tests.doctor_test_support import _registered_check_names
from tests.secret_env_fixtures import SECRET_ENV_NAMES


# ---------------------------------------------------------------- env loading


def test_parse_env_file_basic(tmp_path: Path):
    p = tmp_path / "jasper.env"
    p.write_text(
        "# comment line\n"
        "\n"
        "GEMINI_API_KEY=AIzaSyABC\n"
        "JASPER_VOICE_PROVIDER=openai\n"
        'OPENAI_API_KEY="sk-quoted"\n'
        "EMPTY=\n"
        "  WHITESPACE_KEY  =  trimmed  \n"
    )
    out = parse_env_file(str(p))
    assert out["GEMINI_API_KEY"] == "AIzaSyABC"
    assert out["JASPER_VOICE_PROVIDER"] == "openai"
    assert out["OPENAI_API_KEY"] == "sk-quoted"
    assert out["EMPTY"] == ""
    assert out["WHITESPACE_KEY"] == "trimmed"


def test_parse_env_file_missing_returns_empty(tmp_path: Path):
    out = parse_env_file(str(tmp_path / "does-not-exist"))
    assert out == {}


def test_read_env_file_state_reports_loaded_and_missing(tmp_path: Path):
    from jasper.platform.env_load import read_env_file_state

    p = tmp_path / "jasper.env"
    p.write_text("JASPER_HOSTNAME=jts.local\n")

    loaded = read_env_file_state(str(p))
    assert loaded.status == "loaded"
    assert loaded.loaded
    assert loaded.values["JASPER_HOSTNAME"] == "jts.local"

    missing = read_env_file_state(str(tmp_path / "missing.env"))
    assert missing.status == "missing"
    assert missing.values == {}


def test_read_env_file_state_reports_unreadable(monkeypatch, tmp_path: Path):
    from jasper.platform.env_load import read_env_file_state

    p = tmp_path / "jasper.env"
    p.write_text("JASPER_HOSTNAME=jts.local\n")

    def boom(self, *args, **kwargs):
        raise PermissionError("blocked")

    monkeypatch.setattr(Path, "read_text", boom)

    state = read_env_file_state(str(p))
    assert state.status == "unreadable"
    assert state.values == {}
    assert "PermissionError" in state.error


def test_load_env_files_wizard_overrides_operator(monkeypatch, tmp_path: Path):
    """`/var/lib/jasper/voice_provider.env` (wizard) must override
    `/etc/jasper/jasper.env` (operator) — same precedence as the
    systemd unit's `EnvironmentFile=` ordering."""
    from jasper.platform.env_load import load_env_files

    operator = tmp_path / "jasper.env"
    operator.write_text("GEMINI_API_KEY=op-key\nJASPER_VOICE_PROVIDER=gemini\n")
    wizard = tmp_path / "voice_provider.env"
    wizard.write_text("OPENAI_API_KEY=wiz-key\nJASPER_VOICE_PROVIDER=openai\n")
    for var in ("GEMINI_API_KEY", "OPENAI_API_KEY", "JASPER_VOICE_PROVIDER"):
        monkeypatch.delenv(var, raising=False)

    load_env_files((str(operator), str(wizard)))

    assert os_environ_get("GEMINI_API_KEY") == "op-key"
    assert os_environ_get("OPENAI_API_KEY") == "wiz-key"
    assert os_environ_get("JASPER_VOICE_PROVIDER") == "openai"


def test_default_env_files_include_spotify_credentials_in_systemd_order():
    from jasper.platform.env_load import ENV_FILES

    spotify_creds = "/var/lib/jasper-intsecrets/spotify_credentials.env"
    assert "/etc/jasper/jasper.env" in ENV_FILES
    assert spotify_creds in ENV_FILES
    assert ENV_FILES.index("/etc/jasper/jasper.env") < ENV_FILES.index(
        spotify_creds,
    )
    assert ENV_FILES.index(spotify_creds) < ENV_FILES.index(
        "/var/lib/jasper/voice_provider.env",
    )


def test_load_env_files_shell_wins_over_files(monkeypatch, tmp_path: Path):
    """A var already in the calling shell must NOT be overwritten by
    the env files. Lets an operator probe with `FOO=bar jasper-doctor`."""
    from jasper.platform.env_load import load_env_files

    operator = tmp_path / "jasper.env"
    operator.write_text("JASPER_VOICE_PROVIDER=gemini\n")
    monkeypatch.setenv("JASPER_VOICE_PROVIDER", "openai")

    load_env_files((str(operator),))
    assert os_environ_get("JASPER_VOICE_PROVIDER") == "openai"


def os_environ_get(name: str) -> str | None:
    return os.environ.get(name)


# -------------------------------------------------- env-file secret posture


# JASPER_MTA_BUSTIME_KEY is a documented jasper.env key (see
# jasper/web/transit_page.py's _bus_key_source) rather than a compartment
# escapee, so it alone must read "ok" non-empty too.
_NONEMPTY_STATUS = {
    k: ("ok" if k == "JASPER_MTA_BUSTIME_KEY" else "fail") for k in SECRET_ENV_NAMES
}


@pytest.mark.parametrize(
    "key, value, status",
    [(k, "notasecretvalue", _NONEMPTY_STATUS[k]) for k in SECRET_ENV_NAMES]
    + [(k, "", "ok") for k in SECRET_ENV_NAMES],
    ids=[f"{k}-nonempty" for k in SECRET_ENV_NAMES]
    + [f"{k}-empty" for k in SECRET_ENV_NAMES],
)
def test_check_env_file_secrets_verdict_by_key_and_value(
    monkeypatch, tmp_path, key, value, status
):
    p = tmp_path / "jasper.env"
    p.write_text(f"{key}={value}\n")
    monkeypatch.setenv("JASPER_ENV_FILE", str(p))

    r = env.check_env_file_secrets()

    assert r.status == status
    if status == "fail":
        assert r.reason == env.REASON_SECRET_IN_ENV_FILE
        assert value not in r.detail


def test_check_env_file_secrets_ok_with_no_secret_keys(monkeypatch, tmp_path):
    p = tmp_path / "jasper.env"
    p.write_text("JASPER_HOSTNAME=jts.local\nJASPER_VOICE_PROVIDER=gemini\n")
    monkeypatch.setenv("JASPER_ENV_FILE", str(p))

    r = env.check_env_file_secrets()

    assert r.status == "ok"


def test_check_env_file_secrets_skipped_when_file_absent(monkeypatch, tmp_path):
    monkeypatch.setenv("JASPER_ENV_FILE", str(tmp_path / "missing.env"))

    r = env.check_env_file_secrets()

    assert r.status == "skipped"


def test_check_env_file_secrets_warns_when_file_unreadable(monkeypatch, tmp_path):
    # Root bypasses chmod, so simulate "can't read" with a directory in
    # place of the file — Path.read_text() raises IsADirectoryError there,
    # same OSError family env_load.read_env_file_state maps to "unreadable".
    # jasper-doctor runs as root, so this is a real fault (undecodable bytes
    # or a genuine permission problem) while systemd still exports every
    # key in the file — worth a warn, not a silent skip.
    p = tmp_path / "jasper.env"
    p.mkdir()
    monkeypatch.setenv("JASPER_ENV_FILE", str(p))

    r = env.check_env_file_secrets()

    assert r.status == "warn"
    assert r.reason == env.REASON_ENV_FILE_UNREADABLE


def test_check_env_file_secrets_is_registered():
    assert "check_env_file_secrets" in _registered_check_names()
