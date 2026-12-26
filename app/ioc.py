from collections.abc import AsyncGenerator
from typing import Any

from aiogram import Bot, Dispatcher, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from dishka import Provider, Scope, provide
from redis.asyncio import ConnectionPool, Redis
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine

from app.adapters.booking_reassign_client import BookingReassignClient
from app.adapters.club_access_client import ClubAccessClient
from app.adapters.club_access_state import ClubAccessStateDatabaseAdapter
from app.adapters.db import BookingDatabaseAdapter
from app.adapters.email_event import EmailEventDatabaseAdapter
from app.adapters.mail import UnisenderGoEmailClient
from app.adapters.shortener import UrlShortenerAdapter
from app.adapters.sql import SqlExecutor
from app.adapters.zoom import ZoomAdapter
from app.adapters.zoom_event import ZoomEventDatabaseAdapter
from app.adapters.zoom_meeting import ZoomMeetingDatabaseAdapter
from app.adapters.zoom_meeting_log import ZoomMeetingLogDatabaseAdapter
from app.controllers.booking import BookingController
from app.controllers.booking_constraints import BookingConstraintsAnalyzer
from app.controllers.cache import CacheController
from app.controllers.club_access import ClubAccessController
from app.controllers.club_transfer import ClubTransferCompleter
from app.controllers.mail import EmailController
from app.controllers.mail_webhook import MailWebhookController
from app.controllers.meet_notification_state import NotificationStateController
from app.controllers.meeting import MeetingController
from app.controllers.meeting_dashboard import MeetingDashboardController
from app.controllers.meeting_log import MeetingLogController
from app.controllers.meeting_scheduler import MeetingSchedulerController
from app.controllers.notification import NotificationController
from app.controllers.telegram import TelegramController
from app.controllers.zoom_webhook import ZoomWebhookController
from app.interfaces.booking import IBookingController, IBookingDatabaseAdapter
from app.interfaces.booking_constraints import IBookingConstraintsAnalyzer
from app.interfaces.cache import ICacheController
from app.interfaces.club_access import (
    IBookingReassignClient,
    IClubAccessClient,
    IClubAccessController,
    IClubAccessStateDb,
    IClubTransferCompleter,
)
from app.interfaces.mail import (
    IEmailClient,
    IEmailController,
    IEmailEventDatabaseAdapter,
    IMailWebhookController,
)
from app.interfaces.meeting import (
    IMeetingController,
    IMeetingDashboardController,
    IMeetingLogController,
    IMeetingSchedulerController,
    INotificationStateController,
)
from app.interfaces.notification import INotificationController
from app.interfaces.sql import ISqlExecutor
from app.interfaces.telegram import ITelegramController
from app.interfaces.url_shortener import IUrlShortener
from app.interfaces.zoom import (
    IMeetingLogDatabaseAdapter,
    IZoomClient,
    IZoomEventDatabaseAdapter,
    IZoomMeetingDatabaseAdapter,
    IZoomWebhookController,
)
from app.settings import Settings


dp = Dispatcher()
telegram_router = Router(name="telegram")
dp.include_router(telegram_router)


class AppProvider(Provider):
    @provide(scope=Scope.APP)
    def provide_settings(self) -> Settings:
        return Settings()

    @provide(scope=Scope.APP)
    async def provide_bot(self, settings: Settings) -> AsyncGenerator[Bot, Any]:
        async with Bot(token=settings.bot_token, default=DefaultBotProperties(parse_mode=ParseMode.HTML)) as bot:
            yield bot

    @provide(scope=Scope.APP)
    async def provide_db_engine(self, settings: Settings) -> AsyncGenerator[AsyncEngine, Any]:
        engine = create_async_engine(
            settings.postgres_dsn,
            pool_size=10,
            max_overflow=20,
            pool_pre_ping=True,
        )
        try:
            yield engine
        finally:
            await engine.dispose()

    @provide(scope=Scope.APP)
    def provide_sessionmaker(self, engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
        return async_sessionmaker(
            bind=engine,
            expire_on_commit=False,
            autoflush=False,
        )

    @provide(scope=Scope.REQUEST)
    async def provide_session(
        self,
        sessionmaker: async_sessionmaker[AsyncSession],
    ) -> AsyncGenerator[AsyncSession, Any]:
        async with sessionmaker() as session:
            yield session

    @provide(scope=Scope.REQUEST)
    def provide_sql_executor(self, session: AsyncSession) -> ISqlExecutor:
        return SqlExecutor(session)

    @provide(scope=Scope.APP)
    async def provide_cache_client(self, settings: Settings) -> AsyncGenerator[Redis, Any]:
        redis = Redis(connection_pool=ConnectionPool.from_url(settings.redis_url))
        try:
            yield redis
        finally:
            await redis.aclose()

    @provide(scope=Scope.APP)
    def provide_cache_controller(self, cache_client: Redis) -> ICacheController:
        return CacheController(client=cache_client)

    @provide(scope=Scope.REQUEST)
    def provide_email_event_db(self, sql: ISqlExecutor) -> IEmailEventDatabaseAdapter:
        return EmailEventDatabaseAdapter(sql)

    @provide(scope=Scope.REQUEST)
    def provide_zoom_meeting_db(self, sql: ISqlExecutor) -> IZoomMeetingDatabaseAdapter:
        return ZoomMeetingDatabaseAdapter(sql)

    @provide(scope=Scope.REQUEST)
    def provide_meeting_log_db(self, sql: ISqlExecutor) -> IMeetingLogDatabaseAdapter:
        return ZoomMeetingLogDatabaseAdapter(sql)

    @provide(scope=Scope.REQUEST)
    def provide_meeting_log_controller(
        self,
        log_db: IMeetingLogDatabaseAdapter,
        zoom_db: IZoomMeetingDatabaseAdapter,
    ) -> IMeetingLogController:
        return MeetingLogController(log_db=log_db, zoom_db=zoom_db)

    @provide(scope=Scope.REQUEST)
    def provide_zoom_event_db(self, sql: ISqlExecutor) -> IZoomEventDatabaseAdapter:
        return ZoomEventDatabaseAdapter(sql)

    @provide(scope=Scope.APP)
    def provide_zoom_client(self, settings: Settings) -> IZoomClient:
        return ZoomAdapter(settings=settings)

    # REQUEST-scoped because of the database adapter: the session it writes through
    # lives for one request.
    @provide(scope=Scope.REQUEST)
    def provide_mail_webhook_controller(
        self,
        bot: Bot,
        settings: Settings,
        email_event_db: IEmailEventDatabaseAdapter,
    ) -> IMailWebhookController:
        return MailWebhookController(bot=bot, settings=settings, email_event_db=email_event_db)

    @provide(scope=Scope.APP)
    def provide_email_client(self, settings: Settings) -> IEmailClient:
        return UnisenderGoEmailClient(
            api_url=settings.email_api_url,
            api_key=settings.email_api_key,
            max_retries=3,
        )

    @provide(scope=Scope.APP)
    def provide_email_controller(self, client: IEmailClient, settings: Settings) -> IEmailController:
        return EmailController(client=client, settings=settings)

    @provide(scope=Scope.REQUEST)
    def provide_db(self, sql: ISqlExecutor, settings: Settings) -> IBookingDatabaseAdapter:
        return BookingDatabaseAdapter(sql, social_event_type_id=settings.social_event_type_id)

    @provide(scope=Scope.APP)
    def provide_shortener(self, settings: Settings) -> IUrlShortener:
        return UrlShortenerAdapter(settings=settings)

    @provide(scope=Scope.APP)
    def provide_club_access_client(self, settings: Settings) -> IClubAccessClient:
        return ClubAccessClient(settings=settings)

    @provide(scope=Scope.APP)
    def provide_booking_reassign_client(self, settings: Settings) -> IBookingReassignClient:
        return BookingReassignClient(settings=settings)

    @provide(scope=Scope.REQUEST)
    def provide_club_access_state_db(self, sql: ISqlExecutor) -> IClubAccessStateDb:
        return ClubAccessStateDatabaseAdapter(sql)

    @provide(scope=Scope.REQUEST)
    def provide_club_access_controller(
        self,
        club_client: IClubAccessClient,
        db: IBookingDatabaseAdapter,
        state_db: IClubAccessStateDb,
        notification_controller: INotificationController,
        cache: ICacheController,
        settings: Settings,
        reassign_client: IBookingReassignClient,
        transfer_completer: IClubTransferCompleter,
        booking_controller: IBookingController,
    ) -> IClubAccessController:
        return ClubAccessController(
            club_client=club_client,
            booking_db=db,
            state_db=state_db,
            notification_controller=notification_controller,
            cache=cache,
            settings=settings,
            reassign_client=reassign_client,
            transfer_completer=transfer_completer,
            booking_controller=booking_controller,
        )

    @provide(scope=Scope.REQUEST)
    def provide_club_transfer_completer(
        self,
        state_db: IClubAccessStateDb,
        db: IBookingDatabaseAdapter,
        meeting_controller: IMeetingController,
        notification_controller: INotificationController,
        reassign_client: IBookingReassignClient,
        cache: ICacheController,
        settings: Settings,
    ) -> IClubTransferCompleter:
        return ClubTransferCompleter(
            state_db=state_db,
            booking_db=db,
            meeting_controller=meeting_controller,
            notification_controller=notification_controller,
            reassign_client=reassign_client,
            cache=cache,
            settings=settings,
        )

    @provide(scope=Scope.REQUEST)
    def provide_meeting_controller(
        self,
        db: IBookingDatabaseAdapter,
        zoom_db: IZoomMeetingDatabaseAdapter,
        zoom_client: IZoomClient,
        shortener: IUrlShortener,
        cache: ICacheController,
        notification_controller: INotificationController,
        notification_state_controller: INotificationStateController,
        meeting_log: IMeetingLogController,
        settings: Settings,
    ) -> IMeetingController:
        return MeetingController(
            booking_db=db,
            zoom_db=zoom_db,
            zoom_client=zoom_client,
            shortener=shortener,
            cache=cache,
            notification_controller=notification_controller,
            notification_state_controller=notification_state_controller,
            meeting_log=meeting_log,
            settings=settings,
        )

    @provide(scope=Scope.REQUEST)
    def provide_meeting_dashboard_controller(
        self,
        zoom_db: IZoomMeetingDatabaseAdapter,
        zoom_client: IZoomClient,
        log_db: IMeetingLogDatabaseAdapter,
        cache: ICacheController,
        meeting_log: IMeetingLogController,
    ) -> IMeetingDashboardController:
        return MeetingDashboardController(
            zoom_db=zoom_db,
            zoom_client=zoom_client,
            log_db=log_db,
            cache=cache,
            meeting_log=meeting_log,
        )

    @provide(scope=Scope.REQUEST)
    def provide_meeting_scheduler_controller(
        self,
        zoom_db: IZoomMeetingDatabaseAdapter,
        zoom_client: IZoomClient,
        db: IBookingDatabaseAdapter,
        meeting_controller: IMeetingController,
        notification_controller: INotificationController,
        notification_state_controller: INotificationStateController,
        cache: ICacheController,
        meeting_log: IMeetingLogController,
        log_db: IMeetingLogDatabaseAdapter,
        dashboard: IMeetingDashboardController,
        club_access: IClubAccessController,
        settings: Settings,
    ) -> IMeetingSchedulerController:
        return MeetingSchedulerController(
            zoom_db=zoom_db,
            zoom_client=zoom_client,
            booking_db=db,
            meeting_controller=meeting_controller,
            notification_controller=notification_controller,
            notification_state_controller=notification_state_controller,
            cache=cache,
            meeting_log=meeting_log,
            log_db=log_db,
            dashboard=dashboard,
            club_access=club_access,
            settings=settings,
        )

    @provide(scope=Scope.REQUEST)
    def provide_notification_controller(
        self,
        db: IBookingDatabaseAdapter,
        bot: Bot,
        settings: Settings,
        email_controller: IEmailController,
    ) -> INotificationController:
        return NotificationController(db=db, bot=bot, settings=settings, email_controller=email_controller)

    @provide(scope=Scope.REQUEST)
    def provide_booking_constraints_analyzer(self) -> IBookingConstraintsAnalyzer:
        return BookingConstraintsAnalyzer()

    @provide(scope=Scope.APP)
    def provide_telegram_controller(self, bot: Bot, settings: Settings) -> ITelegramController:
        return TelegramController(bot=bot, settings=settings)

    @provide(scope=Scope.APP)
    def provide_notification_state_controller(
        self,
        cache_controller: ICacheController,
    ) -> INotificationStateController:
        return NotificationStateController(cache_controller=cache_controller)

    @provide(scope=Scope.REQUEST)
    def provide_zoom_webhook_controller(
        self,
        zoom_db: IZoomMeetingDatabaseAdapter,
        zoom_event_db: IZoomEventDatabaseAdapter,
        booking_db: IBookingDatabaseAdapter,
        notification_controller: INotificationController,
        notification_state_controller: INotificationStateController,
        meeting_log: IMeetingLogController,
    ) -> IZoomWebhookController:
        return ZoomWebhookController(
            zoom_db=zoom_db,
            zoom_event_db=zoom_event_db,
            booking_db=booking_db,
            notification_controller=notification_controller,
            notification_state_controller=notification_state_controller,
            meeting_log=meeting_log,
        )

    @provide(scope=Scope.REQUEST)
    def provide_booking_controller(
        self,
        db: IBookingDatabaseAdapter,
        meeting_controller: IMeetingController,
        notification_controller: INotificationController,
        notification_state_controller: INotificationStateController,
        booking_constraints_analyzer: IBookingConstraintsAnalyzer,
        settings: Settings,
        club_state_db: IClubAccessStateDb,
        reassign_client: IBookingReassignClient,
        transfer_completer: IClubTransferCompleter,
    ) -> IBookingController:
        return BookingController(
            db=db,
            meeting_controller=meeting_controller,
            notification_controller=notification_controller,
            notification_state_controller=notification_state_controller,
            booking_constraints_analyzer=booking_constraints_analyzer,
            settings=settings,
            club_state_db=club_state_db,
            reassign_client=reassign_client,
            transfer_completer=transfer_completer,
        )
