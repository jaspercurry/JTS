// SPDX-FileCopyrightText: 2026 Jasper Curry
//
// SPDX-License-Identifier: Apache-2.0

// For a link to another JTS speaker's web host. Raw IPs are rejected: the link should use the
// stable mDNS name, not whichever address discovery last saw.
const HOST_RE = /^[A-Za-z0-9][A-Za-z0-9.-]{0,253}$/;
const IPV4_RE = /^(?:\d{1,3}\.){3}\d{1,3}$/;

export function localWebHost(value) {
  const host = String(value || "").trim().replace(/\.$/, "");
  if (!host || !HOST_RE.test(host) || IPV4_RE.test(host)) return "";
  return host.endsWith(".local") ? host : `${host}.local`;
}
