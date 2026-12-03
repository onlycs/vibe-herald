# transit

> Vendored from https://github.com/benmross/herald-transit at commit
> 4872a821cdd8f66a38c81f1ade0df63729cc7d35, no license file upstream (the same
> author's Herald is MIT), by Ben Ross. Adapted for this container: see
> "Changes from upstream" below.

DC-region transit for Herald: Metrobus and Metrorail through WMATA's developer
API and GTFS, Montgomery County Ride On through its GTFS and the live data
behind RideOn.app, and a Connection Scan trip planner over all three.

Ask Herald how to get somewhere, when to leave, or whether your bus is coming,
and the `transit` skill answers from live predictions, vehicle positions,
alerts and the published schedules. Trips are planned between places Herald
already knows (your gazetteer), addresses, coordinates or stop codes.

It is bundled with this Herald and on by default.

## Deploy: what it needs

| key | kind | needed | what |
|---|---|---|---|
| `transit.wmata_api_key` | secret | yes | WMATA developer API key, default tier (free) |

How to get the key: register at https://developer.wmata.com, subscribe to the
**Default Tier** product, and copy its primary key. Store it with
`herald secret request transit.wmata_api_key` or as
`transit.wmata_api_key` in the deployment's secrets. It is sent as the
`api_key` header to `api.wmata.com` only.

Feeds it reads (no other keys):

| feed | URL | key |
|---|---|---|
| Metrobus GTFS (static) | `https://api.wmata.com/gtfs/bus-gtfs-static.zip` | WMATA |
| Metrorail GTFS (static) | `https://api.wmata.com/gtfs/rail-gtfs-static.zip` | WMATA |
| Ride On GTFS (static) | `https://www.montgomerycountymd.gov/DOT-Transit/Resources/Files/GTFS/RideOnGTFS.zip` | none |
| WMATA GTFS-realtime, predictions, positions, incidents | `https://api.wmata.com/...` | WMATA |
| Ride On live arrivals and detours | `https://rideon.app` pages (public, unauthenticated, parsed from HTML) | none |
| WMATA advisories (planned detours) | `https://www.wmata.com/ride/alerts-and-advisories/...` | none |
| Address lookup | Herald's `geo.geocode` (OpenStreetMap Nominatim, cached) | none |

Packages: `gtfs-realtime-bindings` (in `requirements.txt`; it is protobuf
bindings under a `google.transit` module name and talks to nothing of
Google's).

Storage: the schedule lives in `ledger/raw/transit/gtfs.db` under `$HERALD_HOME`
(a few hundred MB while building), rebuilt weekly by the `transit_gtfs`
collector on Herald's shared collector timer. No scheduled jobs of its own.

Known places for `plan` come from `places` in secrets.json (Herald's
gazetteer); `here` is the newest `current` location fact from any source.

## Use

`herald-transit plan | arrivals | stops | vehicles | alerts | advisory | gtfs`,
with `--json` on any of them. `skills/transit/SKILL.md` says what each answer
rests on and where it is wrong, including the SECU Stadium game-day detours
that skip stops the advisory says are served.

## Changes from upstream

- Bundled under `extensions/transit` and on by default for this install.
- No Telegram: "share your location on Telegram" became "in chat"; `here`
  reads the newest `current` fact from whichever source wrote it.
- The command's Herald bootstrap no longer crashes when `herald` is not on
  `PATH` (it uses `HERALD_ROOT`, which the scheduler and launcher set).
- Tests put Herald's `lib/` on the path themselves, so they run from
  `herald test`, `pytest` or `unittest` alike, with no network.

## Notes

- RideOn.app endpoints were found by recording the site's own network
  traffic on 16 Oct 2026; `lib/transit/live.py` documents them. They are
  public and unauthenticated. If the county ships a real GTFS-realtime feed,
  this should switch to it.
