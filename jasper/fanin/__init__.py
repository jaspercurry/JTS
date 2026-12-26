# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Pi-side contracts with the jasper-fanin (Rust) summing daemon: the ring
vocabulary, the TTS socket client, and STATUS readers.

The daemon itself lives in ``rust/jasper-fanin``; see :mod:`jasper.route.coupling`
for the fan-in -> CamillaDSP coupling.
"""
