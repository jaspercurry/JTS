# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""WebRTC AEC3 Python binding for jasper-aec-bridge.

``Aec3`` wraps Debian Trixie's apt-installed
``libwebrtc-audio-processing-1`` (v1.3-3). It takes 16 kHz mono int16 mic
and ref byte buffers (a multiple of 10 ms = 160 samples = 320 bytes) and
returns AEC'd mic bytes of the same size.
"""
from __future__ import annotations

from ._aec3 import Aec3

__all__ = ["Aec3"]
