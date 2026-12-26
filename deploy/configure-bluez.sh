#!/usr/bin/env bash

# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

# Sets JTS's keys in /etc/bluetooth/main.conf. Called by install.sh as root.

set -eu

# shellcheck source=deploy/lib/jasper-sed-inplace.sh
. "$(dirname "$0")/lib/jasper-sed-inplace.sh"
# shellcheck source=deploy/lib/jasper-env-file.sh
. "$(dirname "$0")/lib/jasper-env-file.sh"

CONF=/etc/bluetooth/main.conf
SPEAKER_NAME_FILE=${JASPER_SPEAKER_NAME_FILE:-/var/lib/jasper/speaker_name.env}

# The name is operator text: a `$(…)`, backtick or space in it must reach sed as data, so the
# file is read, never sourced.
speaker_name=${JASPER_SPEAKER_NAME:-}
if speaker_name_from_file="$(jasper_env_file_get "$SPEAKER_NAME_FILE" JASPER_SPEAKER_NAME)"; then
    speaker_name="$speaker_name_from_file"
fi
speaker_name=${speaker_name:-JTS}
speaker_name_sed=$(printf '%s' "$speaker_name" | sed -e 's/[\/&]/\\&/g')

if [ ! -f "$CONF" ]; then
    echo "ERROR: $CONF not found — is bluez installed?" >&2
    exit 1
fi

# What Pi OS shipped, kept once.
if [ ! -f "${CONF}.bak.orig" ]; then
    cp "$CONF" "${CONF}.bak.orig"
fi

sed_inplace "$CONF" "s/^#\?Name = .*/Name = ${speaker_name_sed}/"

# Class of Device: audio service, audio/video major, loudspeaker minor. Phones then show a
# speaker (the speaker icon on iOS).
sed_inplace "$CONF" 's/^#\?Class = .*/Class = 0x200414/'

# Discoverable and Pairable are runtime properties of the adapter, not keys of main.conf. The
# web page sets both with its own timeout. These defaults are for another tool, such as
# bluetoothctl, that opens a window without one: 0 would leave the speaker open for pairing
# forever.
sed_inplace "$CONF" 's/^#\?DiscoverableTimeout = .*/DiscoverableTimeout = 300/'
sed_inplace "$CONF" 's/^#\?PairableTimeout = .*/PairableTimeout = 300/'

echo "$CONF updated. Restart bluetooth with: sudo systemctl restart bluetooth"
