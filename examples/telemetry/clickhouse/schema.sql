-- dmx live telemetry in ClickHouse (GH-177).
--
-- The collector's clickhouse exporter writes every OTLP log record to
-- dmx.otel_logs. This adds dmx.events: one row per dmx record, keyed by the
-- record's id, so a record sent twice (live, then again by the CI export)
-- counts once. Query it with FINAL.
--
-- Transitions (event_name = 'dmx.transition') carry the same id as the
-- timeline entry committed in the run file. Heartbeats ('dmx.heartbeat')
-- come every 5 minutes while a run is open, and are kept for 30 days.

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
    status LowCardinality(String),
    reason LowCardinality(String),
    outcome LowCardinality(String),
    sha String,
    dmx_version LowCardinality(String),
    agent_working_s Nullable(Float64),
    gaps_min Array(Float64)
)
ENGINE = ReplacingMergeTree
ORDER BY id
TTL toDateTime(at) + INTERVAL 30 DAY DELETE WHERE event_name = 'dmx.heartbeat';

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
    LogAttributes['dmx.status'] AS status,
    LogAttributes['dmx.reason'] AS reason,
    LogAttributes['dmx.outcome'] AS outcome,
    LogAttributes['dmx.sha'] AS sha,
    LogAttributes['dmx.version'] AS dmx_version,
    toFloat64OrNull(LogAttributes['dmx.agent_working_s']) AS agent_working_s,
    JSONExtract(if(LogAttributes['dmx.gaps_min'] = '', '[]', LogAttributes['dmx.gaps_min']),
                'Array(Float64)') AS gaps_min
FROM dmx.otel_logs
WHERE ServiceName = 'dmx' AND LogAttributes['dmx.id'] != '';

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
    LogAttributes['dmx.status'] AS status,
    LogAttributes['dmx.reason'] AS reason,
    LogAttributes['dmx.outcome'] AS outcome,
    LogAttributes['dmx.sha'] AS sha,
    LogAttributes['dmx.version'] AS dmx_version,
    toFloat64OrNull(LogAttributes['dmx.agent_working_s']) AS agent_working_s,
    JSONExtract(if(LogAttributes['dmx.gaps_min'] = '', '[]', LogAttributes['dmx.gaps_min']),
                'Array(Float64)') AS gaps_min
FROM dmx.otel_logs
WHERE ServiceName = 'dmx' AND LogAttributes['dmx.id'] != '';
