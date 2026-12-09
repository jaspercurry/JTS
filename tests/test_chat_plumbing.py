# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

from jasper.web.nav import entry

from . import nginx_site


def test_chat_route_is_nginx_and_nav_wired():
    nginx = nginx_site.conf_text("full")

    assert "location /assistant/chat/" in nginx
    assert "location = /assistant/chat { return 308 /assistant/chat/; }" in nginx
    assert "proxy_pass http://127.0.0.1:8787/;" in nginx
    assert entry("/assistant/chat/").label == "Chat history"
