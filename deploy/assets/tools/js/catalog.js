// SPDX-FileCopyrightText: 2026 Jasper Curry
//
// SPDX-License-Identifier: Apache-2.0

// The last known tool catalog, as the list page and the pack page keep it.

export const EMPTY_CATALOG = { tools: [], packs: [], pending: false, unavailable: true };

// Valid JSON of the wrong shape ({}, {tools:null}, {tools:"..."}) must not throw and freeze the
// page.
const list = (value) => (Array.isArray(value) ? value : []);

// `keepStale` keeps the known tools while the daemon rewrites its catalog file.
export function nextCatalog(catalog, answer, keepStale) {
  const { tools, packs, pending, unavailable } = answer || EMPTY_CATALOG;
  if (unavailable && keepStale && catalog.tools.length) return { ...catalog, pending: !!pending };
  return { tools: list(tools), packs: list(packs), pending: !!pending, unavailable: !!unavailable };
}
