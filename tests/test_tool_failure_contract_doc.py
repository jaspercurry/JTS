# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Pins the documented JTS tool upstream-failure contract.
"""
from __future__ import annotations


def test_system_instruction_speaks_error_field_verbatim():
    """The "base expectation: `error` is itself speakable" claim
    is grounded only if SYSTEM_INSTRUCTION still tells the model to
    speak the `error` field verbatim."""
    from jasper.voice.prompt import build_system_instruction

    prompt = build_system_instruction(location="")
    assert "`error` field" in prompt
    assert "verbatim" in prompt
    # The confirm sibling rule the cookbook also references.
    assert "`confirm` field" in prompt
