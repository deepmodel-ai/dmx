# dmx live telemetry: reference setup

A local OpenTelemetry Collector, ClickHouse and Grafana for dmx's live telemetry. Use it to try telemetry out, or as a starting point for your own stack.

## 1. Turn on telemetry in dmx

Add this to `.dmx/config.md`:

```markdown
## Telemetry

telemetry: live
```

Then run dmx with the `otel` extra, and point it at the collector with the standard OpenTelemetry variables:

```json
{
  "mcpServers": {
    "dmx": {
      "command": "uvx",
      "args": ["--from", "deepmodel-dmx[otel]@latest", "dmx", "serve"],
      "env": { "OTEL_EXPORTER_OTLP_ENDPOINT": "http://localhost:4318" }
    }
  }
}
```

`dmx check` shows `telemetry: live, to http://localhost:4318/v1/logs` when it's set up. dmx sends OTLP over HTTP (port 4318). For a collector that needs authentication, set `OTEL_EXPORTER_OTLP_HEADERS`.

## 2. Start the stack

```bash
docker compose up -d
```

Open the **dmx live** dashboard at http://localhost:3000.

| Service | Port | What it does |
|---|---|---|
| `otel-collector` | 4318 (HTTP), 4317 (gRPC) | Receives OTLP and writes it to ClickHouse |
| `clickhouse` | 8123 | Stores the records |
| `schema` | | Runs once: adds the `dmx.events` table |
| `grafana` | 3000 | The dashboard |

The passwords in `docker-compose.yaml` are placeholders for local use.

## What dmx sends

OTLP log records, with `service.name` set to `dmx`:

- **`dmx.transition`:** one for each entry in a run's timeline, with the same `dmx.id` and fields as the entry committed in the run file.
- **`dmx.run`:** with each transition, the run's status and agent time (`dmx.agent_working_s`, and `dmx.gaps_min`: the length of each gap of more than 10 minutes between dmx calls). Keyed by `dmx.task_id`; the newest one counts.
- **`dmx.heartbeat`:** every 5 minutes for each run the dmx server has touched that isn't finished, with the same figures as `dmx.run`. Heartbeats stop when the server stops.

Every record carries `vcs.repository.url` (`host/owner/name`), `dmx.ticket_uuid`, `dmx.job_id`, `dmx.loop`, `dmx.task_id`, `dmx.segment`, `dmx.status`, `dmx.version` and `dmx.client`. A transition also carries `dmx.event`, `dmx.reason`, and `dmx.outcome` or `dmx.sha` where they apply. In a monorepo with components, records also carry `dmx.components`: the components named in the ticket's spec, plus a component loop's own component, and for exported PRs and tickets, the components the PR changed.

Transitions and run records carry only what is committed in the run files, so the CI export sends identical records for the same history.

**Never sent:** code, diffs, spec or task text, findings, file paths, ticket titles or author identities. The time of each dmx call stays on the developer's machine; only the derived totals are sent.

If the endpoint is slow or down, loops carry on: the SDK sends in the background and drops what it can't deliver. The CI export fills those gaps from the committed run files.

## The CI export

`dmx report --export otlp` sends the committed record to the same endpoint: every timeline entry and run's figures (the same records live telemetry sends), plus one `dmx.ticket` record per ticket and one `dmx.pr` record per PR. Every record has a stable key, so running it again adds nothing new.

[`dmx-export.yml`](dmx-export.yml) is an example GitHub Actions workflow that runs it nightly and on pushes to your integration branches. Copy it to `.github/workflows/`, list your integration branches, and set the `OTEL_EXPORTER_OTLP_ENDPOINT` and `OTEL_EXPORTER_OTLP_HEADERS` secrets.

## The tables

- **`dmx.otel_logs`:** every record as the collector wrote it.
- **`dmx.events`:** transitions and heartbeats, keyed by `id`, so a record that arrives twice (live, then from the CI export) counts once. Heartbeats are kept for 30 days.
- **`dmx.runs`:** each run's latest status and agent time, keyed by `task_id`.
- **`dmx.tickets`:** one row per ticket from the CI export, keyed by ticket. The latest export wins.
- **`dmx.prs`:** one row per PR from the CI export, keyed by PR number.

Query them with `FINAL`.

## The dashboard

- **Tickets ready, unplanned stops per ticket, median approval wait, agent working time** for the time range.
- **Work in progress by state:** open runs by their latest state, with the reason for each pause.
- **Waiting time by reason:** hours paused, by reason.
- **Stalled runs:** running or validating runs whose agent hasn't worked for the **Stall after** threshold (120 minutes by default). **Session** is `closed` when no heartbeat has arrived in the last 15 minutes.
- **Latest transitions:** a live feed.
- **Component** (at the top) limits every panel to PRs, tickets and runs of the components you pick.
- **Build to ready (median)** and **PR review time by month, dmx and other,** from the CI export.

`dmx report` gives the full picture from git history, including build-to-ready time and the comparison with PRs that didn't use dmx.
