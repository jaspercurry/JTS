# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Where the grouped program reaches snapserver. A leaf, so a graph door can
name the pipe without importing the grouping planner (ADR-0226)."""

# The leader's CamillaDSP writes it (File sink) and snapserver reads it as its pipe source.
# Lives in snapserver's OWN per-unit runtime dir: a RuntimeDirectory is reaped when its unit
# stops, so a shared one would let snapserver stopping destroy another daemon's sockets.
SNAPFIFO = "/run/jasper-snapserver/snapfifo"
