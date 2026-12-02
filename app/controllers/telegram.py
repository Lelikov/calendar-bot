import structlog
from aiogram import Bot, Dispatcher
from aiogram.types import BotCommand, WebhookInfo

from app.settings import Settings
from app.system import is_first_run


logger = structlog.get_logger(__name__)


class TelegramController:
    def __init__(self, bot: Bot, settings: Settings) -> None:
        self.bot = bot
        self.settings = settings

    async def _set_webhook(self, base_webhook_url: str) -> None:
        async def check_webhook() -> WebhookInfo | None:
            try:
                logger.info("Checking webhook info")
                return await self.bot.get_webhook_info(request_timeout=60)
            except Exception:
                logger.exception("Can't get webhook info")
                return None

        current_webhook_info = await check_webhook()
        if self.settings.debug:
            logger.debug(f"Current bot info: {current_webhook_info}")
        try:
            logger.info(f"Start setting webhook {base_webhook_url}{self.settings.webhook_path}")
            await self.bot.set_webhook(
                f"{base_webhook_url}{self.settings.webhook_path}",
                secret_token=self.settings.telegram_my_token,
                drop_pending_updates=current_webhook_info.pending_update_count > 0,
                max_connections=40 if self.settings.debug else 100,
                request_timeout=60,
            )
            logger.info("Webhook set")
            if self.settings.debug:
                logger.debug(f"Updated bot info: {await check_webhook()}")
        except Exception:
            logger.exception("Can't set webhook")

    async def _set_bot_commands_menu(self) -> None:
        commands = [
            BotCommand(command="/id", description="👋 Get my ID"),
        ]
        try:
            await self.bot.set_my_commands(commands)
        except Exception:
            logger.exception("Can't set commands")

    async def start(self) -> None:
        logger.info("Starting bot")
        if self.settings.telegram_updates_mode == "polling":
            logger.info("Updates come by long polling, the webhook is left to the polling process")
            return

        fr = True
        if self.settings.is_check_first_run:
            logger.info("Checking first run")
            fr = await is_first_run(self.settings.redis_url)
            if self.settings.debug:
                logger.debug(f"First run: {fr}")

        if fr:
            logger.info("Setting webhook")
            await self._set_webhook(self.settings.base_webhook_url)
            await self._set_bot_commands_menu()

    async def poll(self, *, dispatcher: Dispatcher) -> None:
        """Fetch updates by long polling until the process is stopped."""
        if self.settings.telegram_updates_mode != "polling":
            # Polling takes the webhook away, and the web app would set it back on its next start.
            msg = "TELEGRAM_UPDATES_MODE is not 'polling', refusing to remove the webhook"
            raise RuntimeError(msg)

        # Telegram refuses getUpdates while a webhook is set. Pending updates are kept: they are delivered by polling.
        await self.bot.delete_webhook(drop_pending_updates=False, request_timeout=60)
        logger.info("Webhook removed, starting long polling")
        await self._set_bot_commands_menu()
        await dispatcher.start_polling(
            self.bot,
            polling_timeout=self.settings.telegram_polling_timeout,
            # One update at a time: the next batch is requested, and this one confirmed, only after the handlers ran.
            handle_as_tasks=False,
            allowed_updates=dispatcher.resolve_used_update_types(),
            close_bot_session=False,
        )
