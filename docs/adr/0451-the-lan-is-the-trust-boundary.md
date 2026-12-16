# ADR-0451: The LAN is the trust boundary; the control-token gate is deleted

- **Date:** 2026-12-08
- **Status:** Accepted
- **Context:** `jasper-control` (port 8780) checked a per-speaker "control
  token" (`X-JTS-Token`, file `/var/lib/jasper/control_token`) on sixteen
  high-impact POST routes: power-off, reboot, voice and audio restart, the
  assistant pause (`/mic/mute`), USB microphone export, microphone firmware
  update, the enhanced-AEC install, AEC commissioning, audio-quality and
  USB-latency changes, USB forensics, the measurement hold and release, and
  `/grouping/set`. The gate claimed to stop drive-by, CSRF and "casual curl"
  use of those routes. It stopped none of them from a LAN device: the token
  was written into the landing page (`deploy/index.html`, mode 0644, served by
  nginx to any client) and into a `<meta>` tag on every wizard page, so any
  device that loaded a page could read it and send it. `SECURITY.md` already
  said so. Cross-site and DNS-rebinding browsers were already refused before
  the token check ran, by the Host / Origin / Fetch-Metadata guard. Audit
  findings: web lane S2 and S3, control-platform lane F1 (cleanup campaign
  2026-12-08). No earlier ADR recorded the gate, so this ADR supersedes no
  ADR; it replaces the "Control token" section of `SECURITY.md`.
- **Decision:** The management plane (the web pages and the `jasper-control`
  API) trusts the local network. There is no login and no control token. Any
  device on the LAN can read the pages and use every control route.
  - The browser-attack guard stays and is the only request guard on
    `jasper-control`: every GET passes the Host and Fetch-Metadata check, and
    every POST passes the Host, Origin and Fetch-Metadata check, before any
    route runs (`jasper/net/http_security.py`). The web wizards keep the same
    guard plus double-submit CSRF (SameSite=Strict) on every POST.
  - The custom token header also forced a CORS preflight, which
    jasper-control never answers, so a page on another port of the same host
    could not POST to it; the Origin check now compares the port too (a Host
    with no port, as nginx forwards it, matches the scheme's default port).
    Accepted now: a form POST from a very old browser that sends neither
    `Origin` nor `Sec-Fetch-Site` passes the guard, as `curl` does.
  - `/grouping/set` keeps the household credential (`X-JTS-Household`): a
    paired speaker refuses it without the matching header. An unpaired
    speaker accepts it, because the first bond hands out the credential over
    that route. The household credential is not changed by this decision.
  - Secrets for outside services (provider API keys, OAuth tokens, the Wi-Fi
    password, the Home Assistant token) stay in their compartment files and
    never appear in a response, a log, `/state` or doctor output.
  - An install removes the old token file through
    `deploy/lib/install/retirements.sh`.
- **Consequences:**
  - What protects the speaker: the network itself, and the browser guard
    against a hostile web page. What is NOT protected: anyone on the LAN can
    use the web UI and the control API — change settings, swap the voice
    provider key, pause the assistant, export the USB microphone, flash mic
    firmware, reboot or power off. This was already true with the token,
    because the token was served to every LAN client; now the docs say it.
  - Mixed-version households: a speaker not yet updated still demands a
    token on its own gated routes. No call from an updated speaker breaks on
    it: pages and the measurement hold talk only to their own speaker, and
    the one cross-speaker call to a gated route, `/grouping/set` (the bond
    fan-out, the swap and trim writes, the autonomous re-group), carries the
    household credential, which the old gate also accepts (and an unpaired
    old speaker accepts with no header). A page loaded before the update
    still sends the token header; an updated speaker ignores it.
  - Gone: `jasper-control-token` (CLI), `jasper/control/control_token.py`,
    the token `<meta>` tags and `http.js` header, the token forwarding in the
    wizards, the rooms fan-out and the measurement hold, the doctor's
    "control token gate" row, and the install-time mode fix for the token
    file.
  - Rejected: keep the token and serve `/` through a guarded handler. It
    would still hand the token to every LAN device that opens a page, so it
    would protect nothing more. Rejected for now: an optional household
    password checked once in the dispatchers. It is a possible later
    decision and is not built; reverse this ADR to add it.
