// SPDX-FileCopyrightText: 2026 Jasper Curry
//
// SPDX-License-Identifier: Apache-2.0

// The client-rendered twin of jasper/web/chrome.py's canonical_header(). A page needing more (a
// tab strip) appends into the returned element.

import { h, svg } from "/assets/shared/js/dom.js";

export function appHeader({ title, backHref = "/", backLabel = "Home", right = null } = {}) {
  return h("header.app-header", null,
    h("div.app-header__row", null,
      h("a.icon-button", { href: backHref, "attr:aria-label": backLabel },
        svg("svg.ico", { "aria-hidden": "true" },
          svg("use", { href: "#icon-back" }))),
      h("h1.app-header__title", null, title),
      right || h("span"),
    ),
  );
}
