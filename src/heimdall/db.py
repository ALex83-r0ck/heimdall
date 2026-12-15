"""Lokale DuckDB-Persistenz (Ledger für State, Budget und LoopGuard)."""

import time
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path

import duckdb

Clock = Callable[[], datetime]

SCHEMA = """
CREATE SEQUENCE IF NOT EXISTS loop_seq;
CREATE TABLE IF NOT EXISTS loop_events (
    id BIGINT PRIMARY KEY DEFAULT nextval('loop_seq'),
    ts TIMESTAMP NOT NULL,
    tool_name VARCHAR NOT NULL,
    target VARCHAR NOT NULL,
    error_signature VARCHAR NOT NULL,
    hash VARCHAR NOT NULL,
    streak INTEGER NOT NULL
);
ALTER TABLE loop_events ADD COLUMN IF NOT EXISTS session VARCHAR DEFAULT '';
ALTER TABLE loop_events ADD COLUMN IF NOT EXISTS semantic_signature VARCHAR DEFAULT '';
ALTER TABLE loop_events ADD COLUMN IF NOT EXISTS sem_hash VARCHAR;
ALTER TABLE loop_events ADD COLUMN IF NOT EXISTS det_streak INTEGER;
ALTER TABLE loop_events ADD COLUMN IF NOT EXISTS sem_streak INTEGER;
CREATE TABLE IF NOT EXISTS transcript_cursor (
    session VARCHAR PRIMARY KEY,
    path VARCHAR NOT NULL,
    offset_bytes BIGINT NOT NULL,
    last_message_id VARCHAR,
    last_assistant_ts TIMESTAMP,
    context_tokens BIGINT NOT NULL DEFAULT 0,
    updated TIMESTAMP NOT NULL
);
ALTER TABLE transcript_cursor ADD COLUMN IF NOT EXISTS project VARCHAR DEFAULT '';
CREATE TABLE IF NOT EXISTS booked_messages (
    message_id VARCHAR PRIMARY KEY,
    request_id VARCHAR,
    session VARCHAR NOT NULL,
    sidechain BOOLEAN NOT NULL DEFAULT FALSE,
    input BIGINT NOT NULL DEFAULT 0,
    output BIGINT NOT NULL DEFAULT 0,
    cache_read BIGINT NOT NULL DEFAULT 0,
    cache_write BIGINT NOT NULL DEFAULT 0,
    booked TIMESTAMP NOT NULL
);
CREATE SEQUENCE IF NOT EXISTS trim_seq;
CREATE TABLE IF NOT EXISTS trim_events (
    id BIGINT PRIMARY KEY DEFAULT nextval('trim_seq'),
    ts TIMESTAMP NOT NULL,
    origin VARCHAR NOT NULL,
    source VARCHAR NOT NULL,
    raw_chars BIGINT NOT NULL,
    out_chars BIGINT NOT NULL,
    latency_ms INTEGER,
    fallback_reason VARCHAR
);
CREATE SEQUENCE IF NOT EXISTS gate_seq;
CREATE TABLE IF NOT EXISTS gate_events (
    id BIGINT PRIMARY KEY DEFAULT nextval('gate_seq'),
    ts TIMESTAMP NOT NULL,
    origin VARCHAR NOT NULL,
    verdict VARCHAR NOT NULL,
    changed_lines INTEGER
);
CREATE SEQUENCE IF NOT EXISTS token_seq;
CREATE TABLE IF NOT EXISTS token_usage (
    id BIGINT PRIMARY KEY DEFAULT nextval('token_seq'),
    ts TIMESTAMP NOT NULL,
    tokens BIGINT NOT NULL,
    source VARCHAR NOT NULL,
    estimated BOOLEAN NOT NULL
);
ALTER TABLE token_usage ADD COLUMN IF NOT EXISTS kind VARCHAR DEFAULT 'input';
CREATE TABLE IF NOT EXISTS budget_calibration (
    window_name VARCHAR PRIMARY KEY,
    used BIGINT NOT NULL,
    offset_tokens BIGINT NOT NULL,
    last_id BIGINT NOT NULL,
    ts TIMESTAMP NOT NULL
);
CREATE TABLE IF NOT EXISTS settings (
    key VARCHAR PRIMARY KEY,
    value VARCHAR NOT NULL
);
CREATE SEQUENCE IF NOT EXISTS local_seq;
CREATE TABLE IF NOT EXISTS local_runs (
    id BIGINT PRIMARY KEY DEFAULT nextval('local_seq'),
    ts TIMESTAMP NOT NULL,
    kind VARCHAR NOT NULL,
    model VARCHAR NOT NULL,
    status VARCHAR NOT NULL,
    attempts INTEGER NOT NULL,
    input_tokens BIGINT NOT NULL,
    output_tokens BIGINT NOT NULL,
    latency_ms BIGINT NOT NULL
);
CREATE TABLE IF NOT EXISTS phase (
    id INTEGER PRIMARY KEY,
    name VARCHAR NOT NULL,
    ts TIMESTAMP NOT NULL
);
CREATE SEQUENCE IF NOT EXISTS step_seq;
CREATE TABLE IF NOT EXISTS steps (
    id BIGINT PRIMARY KEY DEFAULT nextval('step_seq'),
    ts TIMESTAMP NOT NULL,
    phase VARCHAR,
    text VARCHAR NOT NULL
);
CREATE SEQUENCE IF NOT EXISTS blocker_seq;
CREATE TABLE IF NOT EXISTS blockers (
    id BIGINT PRIMARY KEY DEFAULT nextval('blocker_seq'),
    ts TIMESTAMP NOT NULL,
    text VARCHAR NOT NULL,
    resolved BOOLEAN NOT NULL DEFAULT FALSE
);
ALTER TABLE blockers ADD COLUMN IF NOT EXISTS session VARCHAR;
"""


def utc_now() -> datetime:
    """Naive UTC-Zeit (DuckDB TIMESTAMP ist zeitzonenlos)."""
    return datetime.now(UTC).replace(tzinfo=None)


def connect(path: Path, retries: int = 10, delay: float = 0.2) -> duckdb.DuckDBPyConnection:
    """Öffnet die DB; wartet kurz, falls ein paralleler Hook-Prozess sie gerade hält."""
    path.parent.mkdir(parents=True, exist_ok=True)
    for attempt in range(retries):
        try:
            con = duckdb.connect(str(path))
            break
        except duckdb.IOException:
            if attempt == retries - 1:
                raise
            time.sleep(delay)
    con.execute(SCHEMA)
    return con
