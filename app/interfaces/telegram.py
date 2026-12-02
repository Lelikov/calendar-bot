from __future__ import annotations
from typing import TYPE_CHECKING, Protocol


if TYPE_CHECKING:
    from aiogram import Dispatcher


class ITelegramController(Protocol):
    async def start(self) -> None: ...

    async def poll(self, *, dispatcher: Dispatcher) -> None: ...
