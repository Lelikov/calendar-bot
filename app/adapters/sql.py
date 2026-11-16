from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from sqlalchemy import text
from sqlalchemy.engine import RowMapping
from sqlalchemy.ext.asyncio import AsyncSession


class SqlExecutor:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    @asynccontextmanager
    async def _rollback_on_error(self) -> AsyncIterator[None]:
        """Roll back on failure: an aborted transaction would fail every later statement of the session.

        Writes are committed one by one, so nothing but the failed statement is lost.
        """
        try:
            yield
        except BaseException:
            await self.session.rollback()
            raise

    async def fetch_one(self, query: str, values: dict) -> RowMapping | None:
        async with self._rollback_on_error():
            result = await self.session.execute(text(query), values)
            return result.mappings().first()

    async def fetch_all(self, query: str, values: dict) -> list[RowMapping]:
        async with self._rollback_on_error():
            result = await self.session.execute(text(query), values)
            return list(result.mappings().all())

    async def execute(self, query: str, values: dict) -> None:
        async with self._rollback_on_error():
            await self.session.execute(text(query), values)
            await self.session.commit()

    async def execute_returning(self, query: str, values: dict) -> RowMapping | None:
        """Write that has to be committed and read back, such as INSERT ... RETURNING."""
        async with self._rollback_on_error():
            result = await self.session.execute(text(query), values)
            row = result.mappings().first()
            await self.session.commit()
            return row

    async def execute_in_transaction(self, statements: list[tuple[str, dict]]) -> None:
        async with self._rollback_on_error():
            if self.session.in_transaction():
                for query, values in statements:
                    await self.session.execute(text(query), values)
                await self.session.commit()
                return
            async with self.session.begin():
                for query, values in statements:
                    await self.session.execute(text(query), values)
