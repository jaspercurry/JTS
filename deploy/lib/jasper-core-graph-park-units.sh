#!/usr/bin/env bash

# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

# Sourced, never executed. The shebang is for the linter.

# The audio clients to STOP before a restart of the core graph: each can hold a fan-in,
# Camilla, outputd or renderer ALSA endpoint, and the graph start then fails with "Device or
# resource busy".
#
# NOT the set of a multiroom follower, local_source_park_units() in
# jasper.local_sources.registry: that one also parks bluealsa, bt-agent and usbsink, and no
# core daemon. A missing unit is harmless: the consumer ignores not-found.

# SC2034 (appears unused) — consumed by deploy/lib/install/systemd-units.sh.
# shellcheck disable=SC2034
JASPER_CORE_GRAPH_PARK_UNITS=(
    jasper-voice.service
    jasper-aec-bridge.service
    jasper-outputd.service
    jasper-camilla-crossover.service
    jasper-snapclient.service
    jasper-snapserver.service
    shairport-sync.service
    nqptp.service
    librespot.service
    bluealsa-aplay.service
    jasper-mux.service
)
