# ADR-0520: One web server picks the page by its public path

- **Date:** 2026-12-25
- **Status:** Accepted. Supersedes (partial) [ADR-0253](0253-web-ia-manifest-and-url-policy.md) §3 — the
  nginx block and the slash redirect of each new page.
- **Context:** jasper-web was one process with 16 listeners, one for each page. A new page needed a port in
  a registry, a `ListenStream=` in the socket unit, an nginx block that took the public prefix off, and a
  server factory. The unit also bound the ports of pages that a speaker type does not have, so a thread had
  to accept and close their connections, or systemd started the process again without end.
- **Decision:**
  1. `jasper-web.socket` has one listener, 127.0.0.1:8772, and jasper-web is one server. `PAGES` in
     `jasper/web/__main__.py` is the only table: public path to page. The longest matching prefix wins. A
     path that no page owns answers 404, and so does a page that this speaker type does not have.
  2. nginx passes the public path on. `/assistant/` and `/sound/` are one block each, so a page under them
     needs no nginx change. A page has a block of its own only for a timeout or a log rule of its own, or
     when it is outside those two areas. `location /` still answers 404.
  3. A page is a `WizardHandler` class that `_make_handler()` returns, with production paths as its
     defaults. It sees its path without the public prefix and reads the prefix from `mount`. It may not
     rely on a port, a server or a header of its own.
  4. The host reads the request line and then changes the handler's class to the page's class. The page's
     guards, methods, logger and socket timeout then apply as if it were alone. This is safe because each
     answer is HTTP/1.0 and closes its connection: a second request would skip the host.
  5. The install publishes the nginx routes directly after the Python code, because the two share the paths.
- **Consequences:** A new page is one row in `PAGES` and one row in the site map. A page without an nginx
  block or redirect of its own now gets the 301 for its missing last slash from jasper-web, and an unknown
  name under `/assistant/` gets its 404 there; both start the process. An nginx conf that `nginx -t` rejects
  now stops the install before the units restart. jasper-correction-web on 127.0.0.1:8770 stays its own
  process. Rejected: a second allow-list of page names in nginx, which is one more table to keep equal; and
  the first listener that systemd passes, because an install changes the code before the unit.
