from unittest.mock import AsyncMock, MagicMock

import pytest

from app.controllers.telegram import TelegramController
from tests.factories import make_settings


def make_dispatcher() -> MagicMock:
    dispatcher = MagicMock()
    dispatcher.start_polling = AsyncMock()
    dispatcher.resolve_used_update_types.return_value = ["message"]
    return dispatcher


async def test_start_leaves_webhook_alone_in_polling_mode() -> None:
    bot = AsyncMock()
    controller = TelegramController(bot=bot, settings=make_settings(telegram_updates_mode="polling"))

    await controller.start()

    bot.set_webhook.assert_not_awaited()
    bot.delete_webhook.assert_not_awaited()


async def test_start_sets_webhook_by_default() -> None:
    bot = AsyncMock()
    bot.get_webhook_info.return_value = MagicMock(pending_update_count=0)
    controller = TelegramController(bot=bot, settings=make_settings())

    await controller.start()

    bot.set_webhook.assert_awaited_once()
    assert bot.set_webhook.await_args.args == ("https://example.test/webhook/telegram",)


async def test_poll_removes_webhook_keeping_pending_updates_then_polls_one_by_one() -> None:
    bot = AsyncMock()
    dispatcher = make_dispatcher()
    order = MagicMock()
    order.attach_mock(bot.delete_webhook, "delete_webhook")
    order.attach_mock(dispatcher.start_polling, "start_polling")
    settings = make_settings(telegram_updates_mode="polling", telegram_polling_timeout=25)

    await TelegramController(bot=bot, settings=settings).poll(dispatcher=dispatcher)

    assert [call[0] for call in order.mock_calls] == ["delete_webhook", "start_polling"]
    assert bot.delete_webhook.await_args.kwargs["drop_pending_updates"] is False
    dispatcher.start_polling.assert_awaited_once_with(
        bot,
        polling_timeout=25,
        handle_as_tasks=False,
        allowed_updates=["message"],
        close_bot_session=False,
    )


async def test_poll_refuses_to_remove_webhook_in_webhook_mode() -> None:
    bot = AsyncMock()
    dispatcher = make_dispatcher()

    with pytest.raises(RuntimeError):
        await TelegramController(bot=bot, settings=make_settings()).poll(dispatcher=dispatcher)

    bot.delete_webhook.assert_not_awaited()
    dispatcher.start_polling.assert_not_awaited()


async def test_poll_does_not_start_when_webhook_cannot_be_removed() -> None:
    bot = AsyncMock()
    bot.delete_webhook.side_effect = ConnectionError
    dispatcher = make_dispatcher()
    settings = make_settings(telegram_updates_mode="polling")

    with pytest.raises(ConnectionError):
        await TelegramController(bot=bot, settings=settings).poll(dispatcher=dispatcher)

    dispatcher.start_polling.assert_not_awaited()
