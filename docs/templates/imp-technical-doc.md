<!--
Template for the technical page of an IMP (implementer).
Copy it to docs/<service>/reference/<feature>.md and fill every section.
This folder (docs/templates/) is not published on the site.
Delete these comments and any section that truly does not apply (write "N/A" and why).
-->

# <Feature name> (Feature <id>)

**Service:** `<service>` · **Owner (IMP):** <name, GitHub username> · **Status:** draft / stable

## Purpose

Two or three sentences: what this feature does and who uses it.

## Where it fits

```mermaid
flowchart LR
  Client --> Gateway --> Service[<service>] --> Store[(Database / Redis)]
```

List the other services or components it talks to and in which direction.

## API

Embed the OpenAPI file (kept in `docs/api/`, in the same folder as any file it references):

```
<swagger-ui src="../../api/<your-file>.yaml"/>
```

Add the cases the spec cannot show: ordering, pagination, idempotency, rate limits.

## Data model

Tables, columns and indexes this feature owns, or the events it publishes and consumes. Name the schema. Services never read another service's database.

## Configuration

| Variable | Required | Default | Meaning |
|---|---|---|---|
| `EXAMPLE_URL` | yes | none | What it points to |

## Errors

| Code | HTTP status | When |
|---|---|---|
| `EXAMPLE_ERROR` | 400 | Condition |

## Run and test locally

```bash
# commands that start the service and run its tests
```

## Limits and known gaps

Provisional values, things not done yet, open questions (link the issue or Discussion).

## Related

Links to the ADR, the contract in `docs/api/`, the PR, and the guide written by the DOC role (`docs/<service>/guides/`).
