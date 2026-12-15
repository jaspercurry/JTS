# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""USB gadget (UAC2) audio source helpers: the host computer as a music source.

``jasper-fanin``'s direct capture of the gadget is the only data plane
(ADR-0107). ``jasper-usbsink.service`` is a process-free readiness marker; its
card gate is not data-plane liveness.
"""
