from datetime import UTC, datetime
from typing import Any

from app.dtos import BookingClientDTO, BookingDTO, UserDTO
from app.settings import Settings


def make_settings(**overrides: Any) -> Settings:
    defaults: dict[str, Any] = {
        "base_webhook_url": "https://example.test/webhook",
        "bot_token": "test-bot-token",
        "cal_signature": "test-cal-signature",
        "postgres_dsn": "postgresql://user:pass@localhost/test",
        "shortner_url": "https://short.test",
        "from_email": "noreply@example.test",
        "email_api_url": "https://email.test",
        "email_api_key": "test-email-key",
        "telegram_my_token": "test-telegram-token",
        "admin_api_token": "test-admin-token",
        "offer_url": "https://offer.test",
        "zoom_account_id": "test-zoom-account",
        "zoom_client_id": "test-zoom-client",
        "zoom_client_secret": "test-zoom-secret",
        "zoom_webhook_secret_token": "test-zoom-webhook-token",
        "zoom_host_user_ids": ["host-1", "host-2", "host-3"],
        "zoom_enabled_since": datetime(2025, 12, 1, tzinfo=UTC),
        # JITSI-FALLBACK
        "jitsi_jwt_token": "test-jitsi-secret-of-at-least-32-bytes",
        "meeting_host_url": "https://meet.test",
        "meeting_jwt_aud": "test-aud",
        "meeting_jwt_iss": "test-iss",
        "chat_api_key": "test-chat-key",
        "chat_api_secret": "test-chat-secret",
        "chat_user_id_encryption_key": "test-chat-encryption-key",
    }
    defaults.update(overrides)
    return Settings(**defaults)


def make_user(**overrides: Any) -> UserDTO:
    defaults: dict[str, Any] = {
        "id": 1,
        "name": "Psychologist",
        "email": "psychologist@example.test",
        "locked": False,
        "time_zone": "Europe/Moscow",
    }
    defaults.update(overrides)
    return UserDTO(**defaults)


def make_booking(**overrides: Any) -> BookingDTO:
    now = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
    defaults: dict[str, Any] = {
        "created_at": now,
        "end_time": now,
        "ical_sequence": 0,
        "id": 1,
        "is_recorded": False,
        "paid": True,
        "responses": {"name": "Client", "email": "client@example.test"},
        "start_time": now,
        "status": "accepted",
        "title": "Consultation",
        "uid": "booking-uid",
        "event_type_id": 100,
        "client": BookingClientDTO(name="Client", email="client@example.test", time_zone="Europe/Moscow"),
    }
    defaults.update(overrides)
    return BookingDTO(**defaults)
