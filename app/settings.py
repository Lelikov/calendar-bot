from datetime import datetime
from typing import Literal, final

from pydantic import AwareDatetime, Field, SecretStr
from pydantic_settings import BaseSettings


@final
class Settings(BaseSettings):
    base_webhook_url: str
    booking_host_url: str = "localhost:3000"
    bot_token: str
    cal_signature: str = Field(strict=True)
    debug: bool = False
    is_check_first_run: bool = False
    log_level: str = "DEBUG"
    openai_api_key: str = Field(strict=True, default="")
    postgres_dsn: str = Field(strict=True)
    redis_url: str = "redis://localhost:6379/0"
    sentry_dsn: str | None = Field(strict=True, default=None)
    shortify_api_key: str | None = Field(strict=True, default=None)
    shortner_url: str
    from_email: str
    from_email_name: str | None = None
    reply_to_email: str | None = None
    reply_to_email_name: str | None = None
    email_api_url: str
    email_api_key: str = Field(strict=True)
    smtp_host: str | None = Field(strict=True, default=None)
    smtp_port: int | None = Field(strict=True, default=2525)
    smtp_user: str | None = Field(strict=True, default=None)
    smtp_password: str | None = Field(strict=True, default=None)
    support_email: str = "info@localhost.local"
    telegram_my_token: str
    webhook_path: str = "/telegram"
    # How Telegram updates reach the service. "polling": the web app leaves the webhook alone and the separate
    # `python -m app.polling` process (exactly one per bot token) fetches them, so nothing has to reach us from outside.
    telegram_updates_mode: Literal["webhook", "polling"] = "webhook"
    telegram_polling_timeout: int = Field(default=30, ge=1, le=50)
    admin_chat_ids: list[int] = Field(default_factory=list)
    admin_api_token: str = Field(strict=True)
    offer_url: str
    is_enable_booking_constraints: bool = False
    social_booking_url: str = "https://booking.zhivaya.org/team/zhivaya/volunteer-psychologist"
    cal_public_url: str = "https://booking.zhivaya.org"
    full_price_event_slug: str = "consultation"
    # Cal.com event type of the social tariff (team event "volunteer-psychologist"); a booking of any other
    # event type is told to its organizer as the commercial tariff.
    social_event_type_id: int = 30
    zoom_account_id: str
    zoom_client_id: str
    zoom_client_secret: str = Field(strict=True)
    zoom_webhook_secret_token: str = Field(strict=True)
    zoom_host_user_ids: list[str] = Field(min_length=1)
    zoom_enabled_since: AwareDatetime
    # When this service started making Zoom meetings. A booking created earlier and still without a meeting belongs
    # to scripts/migrate_to_zoom.py, the repair job leaves it alone. Unset, it is zoom_enabled_since.
    zoom_released_at: AwareDatetime | None = None
    # Our page with the two ways into a Zoom meeting (GET /join of this service, as participants reach it).
    # Set, the short links lead to it instead of Zoom's own page, which offers no browser option on a phone.
    zoom_join_page_url: str | None = None
    zoom_api_url: str = "https://api.zoom.us/v2"
    zoom_oauth_url: str = "https://zoom.us/oauth/token"

    # Step that brings booking access in line with the club (subscription state). Off by default; dry run only logs.
    club_access_enabled: bool = False
    club_access_dry_run: bool = True
    club_access_windows_enabled: bool = False
    club_access_transfers_enabled: bool = False
    club_access_locks_enabled: bool = False
    club_access_url: str = ""
    club_access_token: SecretStr | None = None
    club_access_timeout_seconds: float = 5
    club_access_snapshot_max_age_minutes: int = 30
    club_access_max_changes_per_tick: int = 10
    # Point checks of users missing from the snapshot are sequential: the rest waits for the next tick.
    club_access_point_check_budget_seconds: float = 40
    # A snapshot "generated" further in the future than this is distrusted like a failed one.
    club_access_max_clock_skew_seconds: int = 300
    club_access_warn_hours: int = 54
    club_access_transfer_open_hours: int = 30
    club_access_transfer_deadline_hours: int = 24
    club_access_min_wait_minutes: int = 60
    # An attempt the booking system still reports "in progress" after this long is cancelled by recovery.
    club_access_attempt_stale_minutes: int = 5
    # Recovery handles at most this many unfinished transfers, and as many deferred reassignments, per tick.
    club_access_recovery_batch: int = 20
    # After "no candidate" the next attempt for the booking waits this long (the deadline still wins).
    club_access_no_candidate_retry_minutes: int = 10
    # New hand-over attempts per tick, earliest consultation first; the rest waits for the next tick.
    club_access_max_attempts_per_tick: int = 3
    # The booking system's own service account: the club step never reads or writes it, even if the club links it.
    booking_service_user_id: int | None = None
    booking_service_url: str = ""
    booking_service_token: SecretStr | None = None
    # Timeout of one call to the booking system's reassign endpoint: it looks for a candidate and moves the booking, so
    # it needs more than the club's quick read (`club_access_timeout_seconds`).
    booking_service_timeout_seconds: float = Field(default=30, ge=1, le=120)

    @property
    def zoom_repair_created_since(self) -> datetime:
        return self.zoom_released_at or self.zoom_enabled_since

    class Config:
        env_file = ".env"
        extra = "ignore"
