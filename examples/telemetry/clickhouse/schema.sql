-- dmx telemetry in ClickHouse (GH-177).
--
-- The collector's clickhouse exporter writes every OTLP log record to
-- dmx.otel_logs. This adds tables with one row per dmx record, so a record
-- sent twice (live, then again by the CI export) counts once. Query them
-- with FINAL.
--
-- dmx.events: transitions (event_name = 'dmx.transition'), keyed by the id
--   of the timeline entry committed in the run file, and heartbeats
--   ('dmx.heartbeat'), sent every 5 minutes while a run is open and kept
--   for 30 days. Heartbeats carry the run's agent time; transitions don't.
-- dmx.runs: each run's latest status and agent time, keyed by task_id.
--
-- Every table has components: in a monorepo, the components a record is
-- about (GH-191). Filter with hasAny(components, [...]).
--
-- From the CI export (dmx report --export otlp) only:
-- dmx.tickets: one row per ticket, keyed by ticket_key, latest export wins.
-- dmx.prs: one row per PR the repository comparison counts, keyed by PR number.

CREATE TABLE IF NOT EXISTS dmx.events
(
    id String,
    event_name LowCardinality(String),
    at DateTime64(9),
    repo LowCardinality(String),
    ticket_uuid String,
    job_id String,
    loop LowCardinality(String),
    task_id String,
    segment LowCardinality(String),
    client LowCardinality(String),
    event LowCardinality(String),
    reason LowCardinality(String),
    outcome LowCardinality(String),
    sha String,
    status LowCardinality(String),
    dmx_version LowCardinality(String),
    agent_working_s Nullable(Float64),
    gaps_min Array(Float64),
    components Array(String)
)
ENGINE = ReplacingMergeTree
ORDER BY id
TTL toDateTime(at) + INTERVAL 30 DAY DELETE WHERE event_name = 'dmx.heartbeat';

CREATE TABLE IF NOT EXISTS dmx.runs
(
    at DateTime64(9),
    repo LowCardinality(String),
    ticket_uuid String,
    job_id String,
    loop LowCardinality(String),
    task_id String,
    segment LowCardinality(String),
    client LowCardinality(String),
    status LowCardinality(String),
    dmx_version LowCardinality(String),
    agent_working_s Nullable(Float64),
    gaps_min Array(Float64),
    components Array(String)
)
ENGINE = ReplacingMergeTree(at)
ORDER BY task_id;

CREATE TABLE IF NOT EXISTS dmx.tickets
(
    exported_at DateTime64(9),
    repo LowCardinality(String),
    ticket_key String,
    ticket_uuid String,
    job_id String,
    legacy Bool,
    in_flight Bool,
    started_at Nullable(DateTime64(6)),
    build_start_at Nullable(DateTime64(6)),
    ready_at Nullable(DateTime64(6)),
    ready_from_snapshot Bool,
    ready_sha String,
    approvals UInt32,
    unplanned_stops UInt32,
    rework_rounds UInt32,
    first_pass_checks UInt32,
    first_pass_passed UInt32,
    conformance LowCardinality(String),
    scope_creep UInt32,
    regressions UInt32,
    pr_number Nullable(UInt32),
    merged_at Nullable(DateTime64(6)),
    size LowCardinality(String),
    lines Nullable(UInt32),
    files Nullable(UInt32),
    changes_after_ready Nullable(Int64),
    components Array(String)
)
ENGINE = ReplacingMergeTree(exported_at)
ORDER BY (repo, ticket_key);

CREATE TABLE IF NOT EXISTS dmx.prs
(
    exported_at DateTime64(9),
    repo LowCardinality(String),
    pr_number UInt32,
    base LowCardinality(String),
    sha String,
    opened_at Nullable(DateTime64(6)),
    merged_at Nullable(DateTime64(6)),
    review_s Nullable(Int64),
    lines UInt32,
    files UInt32,
    size LowCardinality(String),
    uses_dmx Bool,
    reverted Bool,
    components Array(String)
)
ENGINE = ReplacingMergeTree(exported_at)
ORDER BY (repo, pr_number);

CREATE MATERIALIZED VIEW IF NOT EXISTS dmx.events_mv TO dmx.events AS
SELECT
    LogAttributes['dmx.id'] AS id,
    EventName AS event_name,
    Timestamp AS at,
    LogAttributes['vcs.repository.url'] AS repo,
    LogAttributes['dmx.ticket_uuid'] AS ticket_uuid,
    LogAttributes['dmx.job_id'] AS job_id,
    LogAttributes['dmx.loop'] AS loop,
    LogAttributes['dmx.task_id'] AS task_id,
    LogAttributes['dmx.segment'] AS segment,
    LogAttributes['dmx.client'] AS client,
    LogAttributes['dmx.event'] AS event,
    LogAttributes['dmx.reason'] AS reason,
    LogAttributes['dmx.outcome'] AS outcome,
    LogAttributes['dmx.sha'] AS sha,
    LogAttributes['dmx.status'] AS status,
    LogAttributes['dmx.version'] AS dmx_version,
    toFloat64OrNull(LogAttributes['dmx.agent_working_s']) AS agent_working_s,
    JSONExtract(if(LogAttributes['dmx.gaps_min'] = '', '[]', LogAttributes['dmx.gaps_min']),
                'Array(Float64)') AS gaps_min,
    JSONExtract(if(LogAttributes['dmx.components'] = '', '[]', LogAttributes['dmx.components']),
                'Array(String)') AS components
FROM dmx.otel_logs
WHERE ServiceName = 'dmx' AND EventName IN ('dmx.transition', 'dmx.heartbeat')
  AND LogAttributes['dmx.id'] != '';

CREATE MATERIALIZED VIEW IF NOT EXISTS dmx.runs_mv TO dmx.runs AS
SELECT
    Timestamp AS at,
    LogAttributes['vcs.repository.url'] AS repo,
    LogAttributes['dmx.ticket_uuid'] AS ticket_uuid,
    LogAttributes['dmx.job_id'] AS job_id,
    LogAttributes['dmx.loop'] AS loop,
    LogAttributes['dmx.task_id'] AS task_id,
    LogAttributes['dmx.segment'] AS segment,
    LogAttributes['dmx.client'] AS client,
    LogAttributes['dmx.status'] AS status,
    LogAttributes['dmx.version'] AS dmx_version,
    toFloat64OrNull(LogAttributes['dmx.agent_working_s']) AS agent_working_s,
    JSONExtract(if(LogAttributes['dmx.gaps_min'] = '', '[]', LogAttributes['dmx.gaps_min']),
                'Array(Float64)') AS gaps_min,
    JSONExtract(if(LogAttributes['dmx.components'] = '', '[]', LogAttributes['dmx.components']),
                'Array(String)') AS components
FROM dmx.otel_logs
WHERE ServiceName = 'dmx' AND EventName = 'dmx.run' AND LogAttributes['dmx.task_id'] != '';

CREATE MATERIALIZED VIEW IF NOT EXISTS dmx.tickets_mv TO dmx.tickets AS
SELECT
    Timestamp AS exported_at,
    LogAttributes['vcs.repository.url'] AS repo,
    LogAttributes['dmx.ticket_key'] AS ticket_key,
    LogAttributes['dmx.ticket_uuid'] AS ticket_uuid,
    LogAttributes['dmx.job_id'] AS job_id,
    LogAttributes['dmx.legacy'] = 'true' AS legacy,
    LogAttributes['dmx.in_flight'] = 'true' AS in_flight,
    parseDateTime64BestEffortOrNull(LogAttributes['dmx.started_at'], 6) AS started_at,
    parseDateTime64BestEffortOrNull(LogAttributes['dmx.build_start_at'], 6) AS build_start_at,
    parseDateTime64BestEffortOrNull(LogAttributes['dmx.ready_at'], 6) AS ready_at,
    LogAttributes['dmx.ready_from_snapshot'] = 'true' AS ready_from_snapshot,
    LogAttributes['dmx.ready_sha'] AS ready_sha,
    toUInt32OrZero(LogAttributes['dmx.approvals']) AS approvals,
    toUInt32OrZero(LogAttributes['dmx.unplanned_stops']) AS unplanned_stops,
    toUInt32OrZero(LogAttributes['dmx.rework_rounds']) AS rework_rounds,
    toUInt32OrZero(LogAttributes['dmx.first_pass_checks']) AS first_pass_checks,
    toUInt32OrZero(LogAttributes['dmx.first_pass_passed']) AS first_pass_passed,
    LogAttributes['dmx.conformance'] AS conformance,
    toUInt32OrZero(LogAttributes['dmx.scope_creep']) AS scope_creep,
    toUInt32OrZero(LogAttributes['dmx.regressions']) AS regressions,
    toUInt32OrNull(LogAttributes['dmx.pr_number']) AS pr_number,
    parseDateTime64BestEffortOrNull(LogAttributes['dmx.merged_at'], 6) AS merged_at,
    LogAttributes['dmx.size'] AS size,
    toUInt32OrNull(LogAttributes['dmx.lines']) AS lines,
    toUInt32OrNull(LogAttributes['dmx.files']) AS files,
    toInt64OrNull(LogAttributes['dmx.changes_after_ready']) AS changes_after_ready,
    JSONExtract(if(LogAttributes['dmx.components'] = '', '[]', LogAttributes['dmx.components']),
                'Array(String)') AS components
FROM dmx.otel_logs
WHERE ServiceName = 'dmx' AND EventName = 'dmx.ticket' AND LogAttributes['dmx.ticket_key'] != '';

CREATE MATERIALIZED VIEW IF NOT EXISTS dmx.prs_mv TO dmx.prs AS
SELECT
    Timestamp AS exported_at,
    LogAttributes['vcs.repository.url'] AS repo,
    toUInt32OrZero(LogAttributes['dmx.pr_number']) AS pr_number,
    LogAttributes['dmx.base'] AS base,
    LogAttributes['dmx.sha'] AS sha,
    parseDateTime64BestEffortOrNull(LogAttributes['dmx.opened_at'], 6) AS opened_at,
    parseDateTime64BestEffortOrNull(LogAttributes['dmx.merged_at'], 6) AS merged_at,
    toInt64OrNull(LogAttributes['dmx.review_s']) AS review_s,
    toUInt32OrZero(LogAttributes['dmx.lines']) AS lines,
    toUInt32OrZero(LogAttributes['dmx.files']) AS files,
    LogAttributes['dmx.size'] AS size,
    LogAttributes['dmx.uses_dmx'] = 'true' AS uses_dmx,
    LogAttributes['dmx.reverted'] = 'true' AS reverted,
    JSONExtract(if(LogAttributes['dmx.components'] = '', '[]', LogAttributes['dmx.components']),
                'Array(String)') AS components
FROM dmx.otel_logs
WHERE ServiceName = 'dmx' AND EventName = 'dmx.pr' AND LogAttributes['dmx.pr_number'] != '';

-- Records that arrived before this schema existed.
INSERT INTO dmx.events
SELECT
    LogAttributes['dmx.id'] AS id,
    EventName AS event_name,
    Timestamp AS at,
    LogAttributes['vcs.repository.url'] AS repo,
    LogAttributes['dmx.ticket_uuid'] AS ticket_uuid,
    LogAttributes['dmx.job_id'] AS job_id,
    LogAttributes['dmx.loop'] AS loop,
    LogAttributes['dmx.task_id'] AS task_id,
    LogAttributes['dmx.segment'] AS segment,
    LogAttributes['dmx.client'] AS client,
    LogAttributes['dmx.event'] AS event,
    LogAttributes['dmx.reason'] AS reason,
    LogAttributes['dmx.outcome'] AS outcome,
    LogAttributes['dmx.sha'] AS sha,
    LogAttributes['dmx.status'] AS status,
    LogAttributes['dmx.version'] AS dmx_version,
    toFloat64OrNull(LogAttributes['dmx.agent_working_s']) AS agent_working_s,
    JSONExtract(if(LogAttributes['dmx.gaps_min'] = '', '[]', LogAttributes['dmx.gaps_min']),
                'Array(Float64)') AS gaps_min,
    JSONExtract(if(LogAttributes['dmx.components'] = '', '[]', LogAttributes['dmx.components']),
                'Array(String)') AS components
FROM dmx.otel_logs
WHERE ServiceName = 'dmx' AND EventName IN ('dmx.transition', 'dmx.heartbeat')
  AND LogAttributes['dmx.id'] != '';

INSERT INTO dmx.runs
SELECT
    Timestamp AS at,
    LogAttributes['vcs.repository.url'] AS repo,
    LogAttributes['dmx.ticket_uuid'] AS ticket_uuid,
    LogAttributes['dmx.job_id'] AS job_id,
    LogAttributes['dmx.loop'] AS loop,
    LogAttributes['dmx.task_id'] AS task_id,
    LogAttributes['dmx.segment'] AS segment,
    LogAttributes['dmx.client'] AS client,
    LogAttributes['dmx.status'] AS status,
    LogAttributes['dmx.version'] AS dmx_version,
    toFloat64OrNull(LogAttributes['dmx.agent_working_s']) AS agent_working_s,
    JSONExtract(if(LogAttributes['dmx.gaps_min'] = '', '[]', LogAttributes['dmx.gaps_min']),
                'Array(Float64)') AS gaps_min,
    JSONExtract(if(LogAttributes['dmx.components'] = '', '[]', LogAttributes['dmx.components']),
                'Array(String)') AS components
FROM dmx.otel_logs
WHERE ServiceName = 'dmx' AND EventName = 'dmx.run' AND LogAttributes['dmx.task_id'] != '';

INSERT INTO dmx.tickets
SELECT
    Timestamp AS exported_at,
    LogAttributes['vcs.repository.url'] AS repo,
    LogAttributes['dmx.ticket_key'] AS ticket_key,
    LogAttributes['dmx.ticket_uuid'] AS ticket_uuid,
    LogAttributes['dmx.job_id'] AS job_id,
    LogAttributes['dmx.legacy'] = 'true' AS legacy,
    LogAttributes['dmx.in_flight'] = 'true' AS in_flight,
    parseDateTime64BestEffortOrNull(LogAttributes['dmx.started_at'], 6) AS started_at,
    parseDateTime64BestEffortOrNull(LogAttributes['dmx.build_start_at'], 6) AS build_start_at,
    parseDateTime64BestEffortOrNull(LogAttributes['dmx.ready_at'], 6) AS ready_at,
    LogAttributes['dmx.ready_from_snapshot'] = 'true' AS ready_from_snapshot,
    LogAttributes['dmx.ready_sha'] AS ready_sha,
    toUInt32OrZero(LogAttributes['dmx.approvals']) AS approvals,
    toUInt32OrZero(LogAttributes['dmx.unplanned_stops']) AS unplanned_stops,
    toUInt32OrZero(LogAttributes['dmx.rework_rounds']) AS rework_rounds,
    toUInt32OrZero(LogAttributes['dmx.first_pass_checks']) AS first_pass_checks,
    toUInt32OrZero(LogAttributes['dmx.first_pass_passed']) AS first_pass_passed,
    LogAttributes['dmx.conformance'] AS conformance,
    toUInt32OrZero(LogAttributes['dmx.scope_creep']) AS scope_creep,
    toUInt32OrZero(LogAttributes['dmx.regressions']) AS regressions,
    toUInt32OrNull(LogAttributes['dmx.pr_number']) AS pr_number,
    parseDateTime64BestEffortOrNull(LogAttributes['dmx.merged_at'], 6) AS merged_at,
    LogAttributes['dmx.size'] AS size,
    toUInt32OrNull(LogAttributes['dmx.lines']) AS lines,
    toUInt32OrNull(LogAttributes['dmx.files']) AS files,
    toInt64OrNull(LogAttributes['dmx.changes_after_ready']) AS changes_after_ready,
    JSONExtract(if(LogAttributes['dmx.components'] = '', '[]', LogAttributes['dmx.components']),
                'Array(String)') AS components
FROM dmx.otel_logs
WHERE ServiceName = 'dmx' AND EventName = 'dmx.ticket' AND LogAttributes['dmx.ticket_key'] != '';

INSERT INTO dmx.prs
SELECT
    Timestamp AS exported_at,
    LogAttributes['vcs.repository.url'] AS repo,
    toUInt32OrZero(LogAttributes['dmx.pr_number']) AS pr_number,
    LogAttributes['dmx.base'] AS base,
    LogAttributes['dmx.sha'] AS sha,
    parseDateTime64BestEffortOrNull(LogAttributes['dmx.opened_at'], 6) AS opened_at,
    parseDateTime64BestEffortOrNull(LogAttributes['dmx.merged_at'], 6) AS merged_at,
    toInt64OrNull(LogAttributes['dmx.review_s']) AS review_s,
    toUInt32OrZero(LogAttributes['dmx.lines']) AS lines,
    toUInt32OrZero(LogAttributes['dmx.files']) AS files,
    LogAttributes['dmx.size'] AS size,
    LogAttributes['dmx.uses_dmx'] = 'true' AS uses_dmx,
    LogAttributes['dmx.reverted'] = 'true' AS reverted,
    JSONExtract(if(LogAttributes['dmx.components'] = '', '[]', LogAttributes['dmx.components']),
                'Array(String)') AS components
FROM dmx.otel_logs
WHERE ServiceName = 'dmx' AND EventName = 'dmx.pr' AND LogAttributes['dmx.pr_number'] != '';
