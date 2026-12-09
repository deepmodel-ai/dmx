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
    gaps_min Array(Float64)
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
    gaps_min Array(Float64)
)
ENGINE = ReplacingMergeTree(at)
ORDER BY task_id;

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
                'Array(Float64)') AS gaps_min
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
                'Array(Float64)') AS gaps_min
FROM dmx.otel_logs
WHERE ServiceName = 'dmx' AND EventName = 'dmx.run' AND LogAttributes['dmx.task_id'] != '';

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
                'Array(Float64)') AS gaps_min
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
                'Array(Float64)') AS gaps_min
FROM dmx.otel_logs
WHERE ServiceName = 'dmx' AND EventName = 'dmx.run' AND LogAttributes['dmx.task_id'] != '';
