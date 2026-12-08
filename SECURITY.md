# Security Policy

JTS is a household LAN appliance that can control audio, wake-word
recording, Wi-Fi setup, Home Assistant, and system power actions. Treat
security reports seriously even though this is not yet a product with
formal release support.

## Supported Versions

Only the current `main` branch is supported. There are no long-lived
release branches or patch trains yet.

## Reporting a Vulnerability

Please do not publish exploit details, secrets, wake-event audio, or
private network data in a public issue.

Preferred path today: email `jc@jasper.tech` with a short subject such
as `JTS security report`. Do not include secrets, wake-event audio,
Wi-Fi PSKs, API keys, OAuth tokens, or private network data unless the
maintainer asks for a safer transfer path.

GitHub private vulnerability reporting may become the preferred path
once it is enabled for the repository. Until then, use the email path
above rather than filing sensitive details in a public issue.

Include:
- the affected commit or approximate date of the checkout;
- which surface is affected (`jasper-control`, a web wizard, deploy
  scripts, diagnostics bundle, wake-event corpus, etc.);
- the impact and reproduction steps, with secrets redacted;
- whether physical access, LAN access, or internet access is required.

## Current Security Model

**The local network is the trust boundary.** The speaker has no login.
Its web pages and its control API use plain HTTP. Any device on the same
network can read the speaker's pages and control it: change settings,
pause the assistant, restart, reboot or power it off. Put the speaker on
a network you trust. [ADR-0451](docs/adr/0451-the-lan-is-the-trust-boundary.md)
records this decision.

What the speaker does defend against is a hostile web page in a browser
on that network. The `jasper-control` API binds `0.0.0.0:8780` directly
(LAN-reachable on all interfaces, not loopback-only — nginx additionally
proxies a subset of routes for same-origin browser access) and rejects
cross-site and DNS-rebinding requests via `jasper/net/http_security.py`
(`management_read_allowed` / `mutating_request_allowed`): every GET must
pass the Host and Fetch Metadata checks, and every POST must pass the
Host, Origin and Fetch Metadata checks, before any route runs. It also
caps request sizes and avoids logging credentials. The nginx-fronted
setup wizards under `jasper/web/` share those guards and add a
double-submit CSRF token (SameSite=Strict cookie) on every state-changing
request. A DNS-rebinding / cross-site browser should not be able to read
masked wizard pages, write Wi-Fi PSKs, Home Assistant tokens, or API
keys, or trigger reboots. The Origin must match the request's host and
port. These guards do not stop a program on the LAN that sends its own
requests (for example `curl`), nor a form POST from a very old browser
that sends neither `Origin` nor `Sec-Fetch-Site`.

### Threat model — what network position gets you

Any device already on the LAN can use every `jasper-control` route
without a credential, except `/grouping/set` on a paired speaker (see
below): volume, transport and source; AEC mode, profile and
threshold; the voice-assistant pause (`POST /mic/mute`); USB microphone
export; microphone firmware update; restart, reboot and power-off; and
the measurement hold. Supported accessories, Home Assistant and
Shortcuts-style automations use the same access. Browser-origin attacks
are a different class and are blocked with Host / Origin / Fetch
Metadata checks plus CSRF, as above.

Setup wizards submit API keys, Home Assistant tokens, and Wi-Fi PSKs
over plain HTTP on the LAN. nginx serves the management UI over HTTP;
only the measurement pages have HTTPS, because phone browsers require it
for microphone capture. Do setup from a trusted network. A guest VLAN,
rogue access point, or hostile device on the same Wi-Fi can observe or
send LAN traffic unless the network itself isolates it. Server-side,
secrets are kept in root-owned files where possible, usually mode
`0600` or group-readable `0640` when sibling non-root daemons must share
them. A secret goes in but never comes back out: wizard pages show a
stored secret masked, and no wizard route returns its value.

Bluetooth pairing uses Just Works auto-accept, but only inside an
explicit 300-second pairing window opened from `/bluetooth/`. This is
the same usability trade-off as common smart speakers: pairing is easy
while a local operator has opened the window. At rest, non-pairability
is enforced at runtime by the pairing agent's window-scoped adapter
toggling, not by BlueZ `main.conf`; already-paired devices can still
reconnect without reopening pairing.

The peering arbitration gossip (multicast UDP) is unauthenticated LAN
traffic today; a device on the same LAN can spoof those messages. The
cross-device multiroom **grouping** route (`POST /grouping/set`) checks
a shared **household credential** minted at the bond — a static bearer
in an `X-JTS-Household` header, compared in constant time. A speaker
that was never paired has no household credential, and its
`/grouping/set` accepts any LAN caller until it is paired: the first
bond hands out the credential over that same route. A paired speaker
refuses a `/grouping/set` without the matching header with `403
{"error":"household_credential_required"}`. A future HMAC over the
peering gossip could reuse that same household secret.

Diagnostic scripts redact environment-style secret assignments in their
log/config snapshots before writing logs or bundles to disk. Wake-event
audio stays local to the speaker unless an operator explicitly exports it.

### CamillaGUI

CamillaGUI (`deploy/systemd/camillagui*`) is a third-party web UI for
hand-authoring CamillaDSP configs — a prebuilt binary fetched unmodified
from `HEnquist/camillagui-backend` releases, run root-backed
(`ReadWritePaths=/etc/camilladsp /var/lib/camillagui /var/log`). It is a
separate service chain from `jasper-control` and the `jasper/web/`
wizards: nginx does not front it, so it carries none of the Host/Origin
or CSRF guards those surfaces share. Through it, an
operator can author and live-apply any CamillaDSP config for any device,
including one that omits or raises `devices.volume_limit` above JTS's
0 dB safety ceiling — CamillaGUI has no knowledge of that convention.

What bounds it: the listener (`systemd-socket-proxyd`, socket-activated)
binds loopback-only, `127.0.0.1:5005`, proxying to a backend on
`127.0.0.1:5006` (also socket-activated, so both idle-exit and reclaim
their RAM between sessions) — since #2319, there is no LAN-wide bind, so
reaching it from a laptop requires an explicit tunnel:
`ssh -L 5005:localhost:5005 <pi-host>`, then `http://localhost:5005/`.
`jasper-doctor`'s `CamillaDSP volume_limit` check (`jasper/cli/doctor/
audio.py`) is the backstop: it fails when the *active* config on disk
exceeds the 0 dB ceiling. It is detective, not preventive — a config
applied through CamillaGUI reaches the DAC before the next doctor run
notices it.

Operator assumption: tunnelling to CamillaGUI is equivalent to a root
shell on the audio path. Treat the tunnel like any other
root-administrative access, and run `jasper-doctor` (or check
`/system/`) after using it to confirm the safety floor still holds.

## Out of Scope

Security reports are welcome even when the current fix is only a
documented limitation. The project does not offer a bug bounty, SLA, or
guaranteed embargo timeline.
