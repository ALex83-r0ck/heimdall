"""Lokale DuckDB-Persistenz (Ledger für State, Budget und LoopGuard)."""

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
CREATE SEQUENCE IF NOT EXISTS token_seq;
CREATE TABLE IF NOT EXISTS token_usage (
    id BIGINT PRIMARY KEY DEFAULT nextval('token_seq'),
    ts TIMESTAMP NOT NULL,
    tokens BIGINT NOT NULL,
    source VARCHAR NOT NULL,
    estimated BOOLEAN NOT NULL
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
"""


def utc_now() -> datetime:
    """Naive UTC-Zeit (DuckDB TIMESTAMP ist zeitzonenlos)."""
    return datetime.now(UTC).replace(tzinfo=None)


def connect(path: Path) -> duckdb.DuckDBPyConnection:
    path.parent.mkdir(parents=True, exist_ok=True)
    con = duckdb.connect(str(path))
    con.execute(SCHEMA)
    return con
