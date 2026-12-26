// SPDX-FileCopyrightText: 2026 Jasper Curry
//
// SPDX-License-Identifier: Apache-2.0

// The area hubs (/sound/, /assistant/) are static pages rendered at install time. The title
// stays the hub's own name (docs/web-ia.md §2).

import {
  bakedCaps,
  initSettingsStatus,
} from "/assets/shared/js/settings-status.js";

initSettingsStatus({ caps: bakedCaps(), titleFollowsSpeakerName: false });
