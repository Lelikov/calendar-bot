"""Long polling of Telegram updates: `python -m app.polling`.

Run exactly one such process per bot token, with TELEGRAM_UPDATES_MODE=polling for it and for the web app.
"""

import asyncio
from logging import getLevelNamesMapping

import sentry_sdk
import structlog
from dishka import make_async_container
from dishka.integrations.aiogram import AiogramProvider, setup_dishka

from app.config.logger import setup_logger
from app.handlers import messages  # noqa: F401
from app.interfaces.telegram import ITelegramController
from app.ioc import AppProvider, dp
from app.settings import Settings


logger = structlog.get_logger(__name__)


async def main() -> None:
    container = make_async_container(AppProvider(), AiogramProvider())
    try:
        settings = await container.get(Settings)
        setup_logger(log_level=getLevelNamesMapping().get(settings.log_level), console_render=settings.debug)
        if settings.sentry_dsn:
            sentry_sdk.init(
                dsn=settings.sentry_dsn,
                send_default_pii=True,
                environment="dev" if settings.debug else "production",
                debug=settings.debug,
            )

        setup_dishka(container=container, router=dp, auto_inject=True)
        telegram_controller = await container.get(ITelegramController)
        logger.info("Starting Telegram polling")
        await telegram_controller.poll(dispatcher=dp)
    finally:
        await container.close()
        logger.info("Telegram polling stopped")


if __name__ == "__main__":
    asyncio.run(main())
