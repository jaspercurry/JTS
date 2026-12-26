// SPDX-FileCopyrightText: 2026 Jasper Curry
//
// SPDX-License-Identifier: Apache-2.0

// Per-device metric/imperial preference for the crossover walk. Every walk distance carries BOTH
// units in one string ("NN in (MM cm)", from
// jasper.active_speaker.crossover_v2.capture_plan's format_position_distance), so this only
// reorders which one leads (#1805).

const STORAGE_KEY = "jts-crossover-units";
export const UNIT_METRIC = "metric";
export const UNIT_IMPERIAL = "imperial";

function readStored() {
  try {
    const value = localStorage.getItem(STORAGE_KEY);
    return value === UNIT_METRIC || value === UNIT_IMPERIAL ? value : null;
  } catch (_) {
    return null; // private mode / storage disabled
  }
}

function writeStored(unit) {
  try {
    localStorage.setItem(STORAGE_KEY, unit);
  } catch (_) {
    /* private mode / storage disabled: the in-memory preference still works for this page view */
  }
}

// Matches format_position_distance's exact output.
const DISTANCE_RE = /(-?[\d.]+)\s*in\s*\((-?[\d.]+)\s*cm\)/g;

let current = readStored() || UNIT_IMPERIAL;

export function currentUnits() {
  return current;
}

export function setUnits(unit) {
  current = unit === UNIT_METRIC ? UNIT_METRIC : UNIT_IMPERIAL;
  writeStored(current);
}

// Imperial is format_position_distance's own order.
export function formatDistances(text) {
  if (current !== UNIT_METRIC || !text) return text;
  return text.replace(DISTANCE_RE, (match, inches, cm) => `${cm} cm (${inches} in)`);
}
