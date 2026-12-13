# Distributed Waste Management System (DWMS)

Welcome to the DWMS documentation. This site is built from the Markdown files in the
repository's `docs/` folder with MkDocs and published on Read the Docs. When a pull
request that changes `docs/` is merged, the site is rebuilt.

## Project objectives

1. **Objective 1: collect waste-location information.** Capture geographic waste
   deposits, fill levels, waste types and telemetry from citizens, field agents and
   IoT smart bins.
2. **Objective 2: colour-coded map.** Render reported waste locations and the
   condition of serving roads using the versioned DWMS palette.
3. **Objective 3: real-time cloud service.** Expose an authenticated API and a live
   WebSocket/SSE channel to view and update the map and to dispatch waste-collection
   requests to service providers.

## Platform architecture

DWMS runs these containerised services: `gateway`, `locations`, `map`, `requests`,
`realtime`, `notifications` and `analytics`, backed by PostgreSQL + PostGIS, Redis and
Mosquitto MQTT.

## Writing documentation

Every group writes only inside its own folder under `docs/`. See
[Contributing to the docs](CONTRIBUTING-docs.md).
