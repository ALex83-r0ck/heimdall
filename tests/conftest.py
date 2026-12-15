from collections.abc import Iterator
from datetime import datetime
from pathlib import Path

import duckdb
import pytest

from heimdall.db import connect
from heimdall.state import BudgetLedger, StateStore


@pytest.fixture(autouse=True)
def heimdall_home(
    tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch
) -> Path:
    """Tests (auch ihre Unterprozesse) berühren nie das echte `~/.heimdall`."""
    home = tmp_path_factory.mktemp("heimdall-home")
    monkeypatch.setenv("HEIMDALL_HOME", str(home))
    return home


class FakeClock:
    def __init__(self) -> None:
        self.now = datetime(2026, 12, 14, 12, 0, 0)

    def __call__(self) -> datetime:
        return self.now


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture
def con(tmp_path: Path) -> Iterator[duckdb.DuckDBPyConnection]:
    c = connect(tmp_path / ".heimdall" / "test.duckdb")
    yield c
    c.close()


@pytest.fixture
def state(con: duckdb.DuckDBPyConnection, tmp_path: Path, clock: FakeClock) -> StateStore:
    ledger = BudgetLedger(con, budget_5h=1000, clock=clock)
    return StateStore(con, tmp_path / "STATE.md", ledger, clock=clock)
