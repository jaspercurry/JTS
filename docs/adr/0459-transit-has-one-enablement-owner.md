# ADR-0459: Transit has one enablement owner

- **Date:** 2026-12-09
- **Status:** Accepted. Supersedes the `CityPack` / `JASPER_TRANSIT_CITIES`
  clause of [ADR-0338](0338-tools-share-one-boundary-and-defer-untrusted-distribution.md)
  and the `CityPack` registration rule of
  [ADR-0167](0167-each-transit-network-is-its-own-provider-module.md). The
  rest of both stays in force.
- **Context:** Transit had two on/off switches. The `/assistant/transit/`
  page wrote a city toggle (`JASPER_TRANSIT_CITIES`, read through
  `CityPack`), and the `/tools/` page can turn off the `nyc-transit` tool
  pack. ADR-0338 kept the city layer until a tool store with per-pack
  enablement and a second city existed, then asked for configured-implies-
  enabled provider gates with one owner for enablement. The tool store with
  per-pack enablement exists. There is still one city, so the city layer
  only duplicated the tool-pack switch.
- **Decision:** A transit provider is enabled when its own config is set
  (`build_client(env)` returns a client). The household turns transit off
  with its tool pack at `/tools/`. `jasper.transit.REGISTRY` is a flat tuple
  of provider modules; there is no city layer and no city setting. A new
  mode is a provider module plus its `REGISTRY` entry; a new city is that
  plus its own tool pack.
- **Consequences:** One switch, one place to look, and the doctor rows read
  provider config only. A household that had turned every city off with an
  empty `JASPER_TRANSIT_CITIES` gets transit tools back if stops are still
  configured; it turns the "NYC Transit" pack off at `/tools/` instead. The
  stale key in `/var/lib/jasper/transit.env` is ignored; there is no
  migration. A second city adds a tool pack, not a new runtime container.
