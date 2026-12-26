# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

# shellcheck shell=bash
# What a diagnostic collects from the Pi, and its redaction. Sourced, by bash only (the arrays):
#
#   . "$(dirname "$0")/_diagnostic_redaction.sh"
#   some_command | redact_jasper_diagnostics > out.txt
#
# Redacts each variable with a secret name: *_API_KEY, *_TOKEN, *_SECRET, *_PSK, *_PASSWORD,
# *_PASSPHRASE. JASPER_MTA_BUSTIME_KEY does not follow that convention, so it is listed.
#
# Pure sed: this is the only guard on the `cat` of the secret files in fetch-pi-logs.sh and
# pi-bundle.sh, and it must work when the Python venv is what is broken.
# tests/platform/test_secret_redaction.py pins it beside jasper/platform/secret_redaction.py.

JASPER_SECRET_ENV_NAME_RE='([A-Za-z_][A-Za-z0-9_]*(_API_KEY|_TOKEN|_SECRET|_PSK|_PASSWORD|_PASSPHRASE)|JASPER_MTA_BUSTIME_KEY)'

# The config files that a bundle may collect. KEY=value files only: the redactor finds a secret by its
# name, so it cannot scrub a raw-value file such as /var/lib/jasper/household_secret. Never add one.
# shellcheck disable=SC2034  # consumed by the sourcing scripts, not here
JASPER_SECRET_ENV_FILES=(
    /etc/jasper/jasper.env
    /var/lib/jasper/voice_provider.env
    /var/lib/jasper-secrets/voice_keys.env
    /var/lib/jasper-secrets/google_credentials.env
    /var/lib/jasper-secrets/google_routes.env
    /var/lib/jasper-intsecrets/spotify_credentials.env
    /var/lib/jasper-intsecrets/home_assistant.env
    /var/lib/jasper/transit.env
    /var/lib/jasper-secrets/wifi_guardian.env
)

# The units whose journals a diagnostic collects: names and patterns, for journalctl and systemctl.
JTS_LOG_UNITS=('jasper-*' librespot shairport-sync nqptp bluealsa bluealsa-aplay bt-agent)

# Print each installed service that JTS_LOG_UNITS matches, without ".service". The arguments are the
# command that runs an argv on the speaker; without any, it runs here. `list-unit-files`, because
# `list-units` forgets a oneshot that has ended; it takes the patterns as they are, so they get their
# suffix here. A template unit (`name@`) has no journal and no status of its own.
jts_log_unit_names() {
    "$@" systemctl list-unit-files --plain --no-legend "${JTS_LOG_UNITS[@]/%/.service}" \
        | sed -nE 's/^([^@[:space:]]+)\.service[[:space:]].*/\1/p'
}

redact_jasper_diagnostics() {
    sed -E \
        -e "s/^([[:space:]]*${JASPER_SECRET_ENV_NAME_RE}[[:space:]]*[=:][[:space:]]*).*/\1<redacted>/" \
        -e "s/(Environment=|[[:space:]])\"(${JASPER_SECRET_ENV_NAME_RE})=[^\"]*\"/\1\"\2=<redacted>\"/g" \
        -e "s/(Environment=|[[:space:]])'(${JASPER_SECRET_ENV_NAME_RE})=[^']*'/\1'\2=<redacted>'/g" \
        -e "s/(Environment=|[[:space:]])(${JASPER_SECRET_ENV_NAME_RE})=\"[^\"]*\"/\1\2=<redacted>/g" \
        -e "s/(Environment=|[[:space:]])(${JASPER_SECRET_ENV_NAME_RE})='[^']*'/\1\2=<redacted>/g" \
        -e "s/(Environment=|[[:space:]])(${JASPER_SECRET_ENV_NAME_RE})=[^[:space:]]+/\1\2=<redacted>/g" \
        -e "s/([?&][Kk][Ee][Yy]=)[^&[:space:]\"'<>]+/\1<redacted>/g"
}
