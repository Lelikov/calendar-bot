from unittest.mock import AsyncMock, MagicMock

import pytest

from app.adapters.sql import SqlExecutor


def make_session(*, failure: Exception | None = None, in_transaction: bool = True) -> MagicMock:
    session = MagicMock()
    session.execute = AsyncMock(side_effect=failure, return_value=MagicMock())
    session.commit = AsyncMock()
    session.rollback = AsyncMock()
    session.in_transaction.return_value = in_transaction
    return session


CALLS = {
    "fetch_one": lambda sql: sql.fetch_one("SELECT 1", {}),
    "fetch_all": lambda sql: sql.fetch_all("SELECT 1", {}),
    "execute": lambda sql: sql.execute("UPDATE t SET a = 1", {}),
    "execute_returning": lambda sql: sql.execute_returning("INSERT INTO t VALUES (1)", {}),
    "execute_in_transaction": lambda sql: sql.execute_in_transaction([("UPDATE t SET a = 1", {})]),
}


@pytest.mark.parametrize("method", list(CALLS))
async def test_failed_statement_rolls_back_and_reraises(method: str) -> None:
    session = make_session(failure=RuntimeError("relation does not exist"))

    with pytest.raises(RuntimeError, match="does not exist"):
        await CALLS[method](SqlExecutor(session))

    session.rollback.assert_awaited_once()


async def test_failed_commit_rolls_back() -> None:
    session = make_session()
    session.commit.side_effect = RuntimeError("commit failed")

    with pytest.raises(RuntimeError, match="commit failed"):
        await SqlExecutor(session).execute("UPDATE t SET a = 1", {})

    session.rollback.assert_awaited_once()


@pytest.mark.parametrize("method", ["execute", "execute_returning", "execute_in_transaction"])
async def test_successful_write_commits_without_rollback(method: str) -> None:
    session = make_session()

    await CALLS[method](SqlExecutor(session))

    session.commit.assert_awaited_once()
    session.rollback.assert_not_awaited()


@pytest.mark.parametrize("method", ["fetch_one", "fetch_all"])
async def test_successful_read_does_not_roll_back(method: str) -> None:
    session = make_session()

    await CALLS[method](SqlExecutor(session))

    session.rollback.assert_not_awaited()
