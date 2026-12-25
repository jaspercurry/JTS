# ADR-0515: The Home Assistant status is probed inside jasper-control

- **Date:** 2026-12-25
- **Status:** Accepted. Supersedes
  [ADR-0171](0171-rarely-viewed-dashboard-probes-run-in-short-lived-child-processes.md).
- **Context:** ADR-0171 ran the Home Assistant status probe in a child Python, because the probe
  loaded a large import graph into a daemon that is always resident. Its reason had two parts, and
  both are gone. The card is not rarely viewed: the home page reads the snapshot that carries it,
  so one open page started an interpreter up to four times each minute, which
  [ADR-0226](0226-constrained-hardware-doctrine-push-dont-pull-no-spawns-one-interpreter.md)
  forbids on a poll. The graph is not large: two GET requests need only `http.client`, `ssl` and
  `json`, and jasper-control has all three loaded.
- **Decision:** jasper-control probes Home Assistant on one daemon thread, with
  `home_assistant_client.probe_status`. That function is blocking, uses `http.client`, and is the
  one reachability probe; the doctor calls it too.
  1. The probe has one budget of 9 s for the reads of both requests, on one deadline. A socket
     timeout is not sufficient: it starts again at each byte that arrives. The answer is cut at
     1 MB. A card is good for 60 s.
  2. The probe follows no redirect, so the bearer token goes only to the configured host.
  3. `JASPER_HA_VERIFY_SSL` selects the same trust as the voice tool: the certifi store, or none.
  4. No exception text of the probe is logged or shown, only its type. `http.client` quotes a header
     that it refuses, and that header is the token.
- **Consequences:**
  - An open home page starts no process.
  - A wizard save still shows without a restart: the env file is read at each snapshot, and a
    changed address or token starts a probe at once.
  - A thread cannot be killed. The deadline bounds the reads, the connect timeout bounds each
    address, and the resolver bounds the name lookup. At most one probe runs, and no request waits
    for it.
  - `Couldn't reach Home Assistant` can stay on the card up to one minute after a repair.
  - A child process is still correct for a probe whose imports a resident daemon must not hold, and
    that no page polls.
  - Rejected: `httpx` on the thread. Its import graph would stay in the daemon.
