import asyncio
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError, TelegramRetryAfter
from aiogram.methods import SendMessage
from structlog.testing import capture_logs

from app.clients.exceptions import BaseValidationError
from app.clients.unisender_go_client.exceptions import (
    UnisenderGoAuthenticationError,
    UnisenderGoError,
    UnisenderGoRateLimitError,
    UnisenderGoValidationError,
)
from app.controllers.notification import NotificationController
from app.dtos import CancellationRefund, ClubUserDTO, NewOrganizerDeliveryDTO, TriggerEvent
from tests.factories import make_booking, make_settings, make_user


class TestBuildRebookUrl:
    def test_commercial_booking_uses_personal_link(self) -> None:
        settings = make_settings(cal_public_url="https://booking.zhivaya.org")
        booking = make_booking(
            event_type_parent_id=42,
            event_type_slug="consultation",
            user=make_user(username="jane-doe"),
        )

        url = NotificationController.build_rebook_url(booking=booking, settings=settings)

        assert url == "https://booking.zhivaya.org/jane-doe/consultation"

    def test_commercial_url_strips_trailing_slash_from_base(self) -> None:
        settings = make_settings(cal_public_url="https://booking.zhivaya.org/")
        booking = make_booking(
            event_type_parent_id=42,
            event_type_slug="consultation",
            user=make_user(username="jane-doe"),
        )

        url = NotificationController.build_rebook_url(booking=booking, settings=settings)

        assert url == "https://booking.zhivaya.org/jane-doe/consultation"

    def test_social_booking_falls_back_to_social_url(self) -> None:
        settings = make_settings(social_booking_url="https://booking.zhivaya.org/team/zhivaya/volunteer-psychologist")
        booking = make_booking(event_type_parent_id=None, event_type_slug="volunteer-psychologist", user=make_user())

        url = NotificationController.build_rebook_url(booking=booking, settings=settings)

        assert url == "https://booking.zhivaya.org/team/zhivaya/volunteer-psychologist"

    def test_parent_id_set_but_slug_does_not_match_falls_back_to_social(self) -> None:
        settings = make_settings(social_booking_url="https://booking.zhivaya.org/team/zhivaya/volunteer-psychologist")
        booking = make_booking(
            event_type_parent_id=42,
            event_type_slug="some-other-slug",
            user=make_user(username="jane-doe"),
        )

        url = NotificationController.build_rebook_url(booking=booking, settings=settings)

        assert url == "https://booking.zhivaya.org/team/zhivaya/volunteer-psychologist"

    def test_missing_organizer_username_falls_back_to_social(self) -> None:
        settings = make_settings(social_booking_url="https://booking.zhivaya.org/team/zhivaya/volunteer-psychologist")
        booking = make_booking(
            event_type_parent_id=42,
            event_type_slug="consultation",
            user=make_user(username=None),
        )

        url = NotificationController.build_rebook_url(booking=booking, settings=settings)

        assert url == "https://booking.zhivaya.org/team/zhivaya/volunteer-psychologist"

    def test_missing_user_falls_back_to_social(self) -> None:
        settings = make_settings(social_booking_url="https://booking.zhivaya.org/team/zhivaya/volunteer-psychologist")
        booking = make_booking(event_type_parent_id=42, event_type_slug="consultation", user=None)

        url = NotificationController.build_rebook_url(booking=booking, settings=settings)

        assert url == "https://booking.zhivaya.org/team/zhivaya/volunteer-psychologist"

    def test_never_returns_empty_string(self) -> None:
        settings = make_settings()
        booking = make_booking(event_type_parent_id=None, event_type_slug=None, user=None)

        url = NotificationController.build_rebook_url(booking=booking, settings=settings)

        assert url


class FakeEmailController:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    async def send_email(
        self,
        to_email: str,
        subject: str | None = None,
        context: dict | None = None,
        template_id: str | None = None,
        metadata: dict[str, str] | None = None,
    ) -> None:
        self.calls.append(
            {
                "to_email": to_email,
                "subject": subject,
                "context": context,
                "template_id": template_id,
                "metadata": metadata,
            },
        )


@pytest.fixture
def email_controller() -> FakeEmailController:
    return FakeEmailController()


@pytest.fixture
def notification_controller(email_controller: FakeEmailController) -> NotificationController:
    return NotificationController(
        db=None,  # not used by the methods under test
        bot=None,  # not used by the methods under test
        settings=make_settings(),
        email_controller=email_controller,
    )


class TestClientCancellationEmailRebookUrl:
    async def test_commercial_tariff_cancellation_context_has_personal_rebook_url(
        self,
        notification_controller: NotificationController,
        email_controller: FakeEmailController,
    ) -> None:
        booking = make_booking(
            event_type_parent_id=42,
            event_type_slug="consultation",
            user=make_user(username="jane-doe"),
        )

        await notification_controller.notify_client_email(
            booking=booking,
            trigger_event=TriggerEvent.BOOKING_CANCELLED,
            refund=CancellationRefund.FULL,
        )

        assert len(email_controller.calls) == 1
        context = email_controller.calls[0]["context"]
        assert context["RebookUrl"] == "https://booking.zhivaya.org/jane-doe/consultation"

    async def test_social_tariff_cancellation_context_has_social_rebook_url(
        self,
        notification_controller: NotificationController,
        email_controller: FakeEmailController,
    ) -> None:
        booking = make_booking(event_type_parent_id=None, event_type_slug="volunteer-psychologist", user=make_user())

        await notification_controller.notify_client_email(
            booking=booking,
            trigger_event=TriggerEvent.BOOKING_CANCELLED,
            refund=CancellationRefund.NONE,
        )

        assert len(email_controller.calls) == 1
        context = email_controller.calls[0]["context"]
        assert context["RebookUrl"] == "https://booking.zhivaya.org/team/zhivaya/volunteer-psychologist"

    async def test_default_cancelled_template_context_also_has_rebook_url(
        self,
        notification_controller: NotificationController,
        email_controller: FakeEmailController,
    ) -> None:
        booking = make_booking(event_type_parent_id=None, event_type_slug="volunteer-psychologist", user=make_user())

        await notification_controller.notify_client_email(
            booking=booking,
            trigger_event=TriggerEvent.BOOKING_CANCELLED,
            refund=None,
        )

        assert len(email_controller.calls) == 1
        context = email_controller.calls[0]["context"]
        assert context["RebookUrl"] == "https://booking.zhivaya.org/team/zhivaya/volunteer-psychologist"


class TestNotifyAdmins:
    async def test_notify_admins_sends_to_every_admin_and_survives_failure(self) -> None:
        bot = AsyncMock()
        bot.send_message.side_effect = [RuntimeError("blocked"), None]
        controller = NotificationController(
            db=None,
            bot=bot,
            settings=make_settings(admin_chat_ids=[1, 2]),
            email_controller=FakeEmailController(),
        )

        await controller.notify_admins("<b>alert</b>")

        assert [call.kwargs["chat_id"] for call in bot.send_message.await_args_list] == [1, 2]
        first = bot.send_message.await_args_list[0].kwargs
        assert first["text"] == "<b>alert</b>"
        assert first["parse_mode"] == "HTML"
        assert first["link_preview_options"].is_disabled is True


class TestNotifyAdminsDelivery:
    def controller(self, bot: AsyncMock, admin_chat_ids: list[int]) -> NotificationController:
        return NotificationController(
            db=None,
            bot=bot,
            settings=make_settings(admin_chat_ids=admin_chat_ids),
            email_controller=FakeEmailController(),
        )

    async def test_delivered_when_one_admin_received_it(self) -> None:
        bot = AsyncMock()
        bot.send_message.side_effect = [RuntimeError("blocked"), None]

        assert await self.controller(bot, [1, 2]).notify_admins("alert") is True

    async def test_not_delivered_when_every_send_failed(self) -> None:
        bot = AsyncMock()
        bot.send_message.side_effect = RuntimeError("Telegram unavailable")

        assert await self.controller(bot, [1, 2]).notify_admins("alert") is False

    async def test_not_delivered_without_admin_chats(self) -> None:
        assert await self.controller(AsyncMock(), []).notify_admins("alert") is False


class TestTelegramMeetingLink:
    @pytest.mark.parametrize(
        "trigger_event",
        [TriggerEvent.BOOKING_CREATED, TriggerEvent.BOOKING_RESCHEDULED, TriggerEvent.MEET_CLIENT_JOINED],
    )
    def test_without_meeting_link_says_it_comes_later(
        self,
        notification_controller: NotificationController,
        trigger_event: TriggerEvent,
    ) -> None:
        booking = make_booking(previous_booking=make_booking())

        text = notification_controller._get_telegram_notification_text(  # noqa: SLF001
            booking=booking,
            time_zone="Europe/Moscow",
            meeting_url=None,
            trigger_event=trigger_event,
        )

        assert text is not None
        assert "None" not in text
        assert "Ссылка на встречу появится позже" in text

    def test_with_meeting_link_keeps_the_link(self, notification_controller: NotificationController) -> None:
        text = notification_controller._get_telegram_notification_text(  # noqa: SLF001
            booking=make_booking(),
            time_zone="Europe/Moscow",
            meeting_url="https://meet.example/abc",
            trigger_event=TriggerEvent.BOOKING_CREATED,
        )

        assert text is not None
        assert '<a href="https://meet.example/abc">Ссылка на встречу</a>' in text


TARIFF_EVENTS = [TriggerEvent.BOOKING_CREATED, TriggerEvent.BOOKING_RESCHEDULED, TriggerEvent.BOOKING_CANCELLED]


class TestTelegramTariffMark:
    def _text(self, controller: NotificationController, trigger_event: TriggerEvent, **booking: object) -> str:
        text = controller._get_telegram_notification_text(  # noqa: SLF001
            booking=make_booking(previous_booking=make_booking(), **booking),
            time_zone="Europe/Moscow",
            meeting_url="https://meet.example/abc",
            trigger_event=trigger_event,
        )
        assert text is not None
        return text

    @pytest.mark.parametrize("trigger_event", TARIFF_EVENTS)
    def test_social_event_type_is_marked_social(
        self,
        notification_controller: NotificationController,
        trigger_event: TriggerEvent,
    ) -> None:
        text = self._text(notification_controller, trigger_event, event_type_id=30)

        assert text.splitlines()[1] == "🏷 <b>Социальный тариф</b>"
        assert "Коммерческий" not in text

    @pytest.mark.parametrize("trigger_event", TARIFF_EVENTS)
    def test_any_other_event_type_is_marked_commercial(
        self,
        notification_controller: NotificationController,
        trigger_event: TriggerEvent,
    ) -> None:
        text = self._text(notification_controller, trigger_event, event_type_id=63)

        assert text.splitlines()[1] == "🏷 <b>Коммерческий тариф</b>"
        assert "Социальный" not in text

    @pytest.mark.parametrize("trigger_event", TARIFF_EVENTS)
    def test_unknown_event_type_gets_no_mark(
        self,
        notification_controller: NotificationController,
        trigger_event: TriggerEvent,
    ) -> None:
        text = self._text(notification_controller, trigger_event, event_type_id=None)

        assert "тариф" not in text
        assert text.splitlines()[1] == ""

    @pytest.mark.parametrize(
        "trigger_event",
        [TriggerEvent.MEETING_LINK_READY, TriggerEvent.MEETING_ENDING_SOON, TriggerEvent.MEET_CLIENT_JOINED],
    )
    def test_other_messages_have_no_mark(
        self,
        notification_controller: NotificationController,
        trigger_event: TriggerEvent,
    ) -> None:
        assert "тариф" not in self._text(notification_controller, trigger_event, event_type_id=30)


class TestEmailMeetingLink:
    async def test_with_meeting_link_shows_the_button(
        self,
        notification_controller: NotificationController,
        email_controller: FakeEmailController,
    ) -> None:
        await notification_controller.notify_client_email(
            booking=make_booking(),
            trigger_event=TriggerEvent.BOOKING_CREATED,
            meeting_url="https://meet.example/abc",
        )

        context = email_controller.calls[0]["context"]
        assert context["MeetingUrl"] == "meet.example/abc"
        assert context["MeetingLinkDisplay"] == "block"
        assert context["MeetingLaterDisplay"] == "none"

    async def test_without_meeting_link_shows_it_comes_later(
        self,
        notification_controller: NotificationController,
        email_controller: FakeEmailController,
    ) -> None:
        await notification_controller.notify_organizer_email(
            make_user(),
            make_booking(),
            TriggerEvent.BOOKING_CREATED,
            None,
        )

        context = email_controller.calls[0]["context"]
        assert context["MeetingLinkDisplay"] == "none"
        assert context["MeetingLinkMsoHide"] == "all"
        assert context["MeetingLaterDisplay"] == "block"
        assert context["MeetingLaterMsoHide"] == "none"
        assert email_controller.calls[0]["template_id"] == "a68bf672-e1f3-11f1-ab65-fa5b6b99df30"


class TestMeetingEndingSoon:
    def test_telegram_text_tells_about_the_automatic_end(self, notification_controller: NotificationController) -> None:
        text = notification_controller._get_telegram_notification_text(  # noqa: SLF001
            booking=make_booking(),
            time_zone="Europe/Moscow",
            meeting_url=None,
            trigger_event=TriggerEvent.MEETING_ENDING_SOON,
        )

        assert text is not None
        assert "завершится через 5 минут" in text


class TestMeetingLinkReady:
    def test_telegram_text_carries_the_link(self, notification_controller: NotificationController) -> None:
        text = notification_controller._get_telegram_notification_text(  # noqa: SLF001
            booking=make_booking(),
            time_zone="Europe/Moscow",
            meeting_url="https://meet.example/abc",
            trigger_event=TriggerEvent.MEETING_LINK_READY,
        )

        assert text is not None
        assert "Ссылка на встречу готова" in text
        assert '<a href="https://meet.example/abc">' in text

    async def test_emails_use_the_booking_confirmation_with_the_button(
        self,
        notification_controller: NotificationController,
        email_controller: FakeEmailController,
    ) -> None:
        await notification_controller.notify_client_email(
            booking=make_booking(),
            trigger_event=TriggerEvent.MEETING_LINK_READY,
            meeting_url="https://meet.example/abc",
        )
        await notification_controller.notify_organizer_email(
            make_user(),
            make_booking(),
            TriggerEvent.MEETING_LINK_READY,
            "https://meet.example/abc",
        )

        client, organizer = email_controller.calls
        assert client["template_id"] == "a77add96-e1f3-11f1-8d0a-3e404e030a3f"
        assert organizer["template_id"] == "a68bf672-e1f3-11f1-ab65-fa5b6b99df30"
        assert client["context"]["MeetingLinkDisplay"] == "block"


def _club_user(**overrides: Any) -> ClubUserDTO:
    values: dict[str, Any] = {
        "id": 7,
        "uuid": "user-uuid-7",
        "name": "Psychologist",
        "email": "psychologist@example.test",
        "time_zone": "Europe/Moscow",
        "telegram_chat_id": 555,
        "locked": False,
        "locked_by_admin": False,
        "locked_by_club": False,
        "club_unpaid_from": None,
        "club_freeze_start": None,
        "club_freeze_end": None,
    }
    values.update(overrides)
    return ClubUserDTO(**values)


def _controller(*, bot: Any, email_controller: Any, db: Any = None) -> NotificationController:
    return NotificationController(db=db, bot=bot, settings=make_settings(), email_controller=email_controller)


class FailingEmailController:
    async def send_email(self, **_: Any) -> None:
        msg = "transport down"
        raise RuntimeError(msg)


class TestSendToChat:
    async def test_no_chat_does_not_touch_the_bot(self) -> None:
        bot = AsyncMock()

        result = await _controller(bot=bot, email_controller=FakeEmailController()).send_to_chat(
            chat_id=None,
            text="hi",
        )

        assert result == "no_chat"
        bot.send_message.assert_not_called()

    @pytest.mark.parametrize("error", [RuntimeError("boom"), TelegramForbiddenError(MagicMock(), "blocked by user")])
    async def test_any_bot_error_is_failed(self, error: Exception) -> None:
        bot = AsyncMock()
        bot.send_message.side_effect = error

        result = await _controller(bot=bot, email_controller=FakeEmailController()).send_to_chat(
            chat_id=5,
            text="hi",
        )

        assert result == "failed"

    async def test_success_sends_html_without_organizer_lookup(self) -> None:
        bot = AsyncMock()
        db = AsyncMock()

        result = await _controller(bot=bot, email_controller=FakeEmailController(), db=db).send_to_chat(
            chat_id=5,
            text="hi",
        )

        assert result == "delivered"
        kwargs = bot.send_message.await_args.kwargs
        assert kwargs["chat_id"] == 5
        assert kwargs["text"] == "hi"
        assert kwargs["parse_mode"] == "HTML"
        db.get_organizer_chat_id.assert_not_called()

    async def test_failure_log_has_no_text_or_chat_id(self) -> None:
        bot = AsyncMock()
        bot.send_message.side_effect = RuntimeError("secret-text 555")

        with capture_logs() as logs:
            await _controller(bot=bot, email_controller=FakeEmailController()).send_to_chat(chat_id=555, text="hello")

        assert logs
        assert "secret-text" not in str(logs)
        assert "555" not in str(logs)
        assert "RuntimeError" in str(logs)


class TestNotifyNewOrganizer:
    async def notify(self, controller: NotificationController, **overrides: Any) -> NewOrganizerDeliveryDTO:
        params: dict[str, Any] = {
            "user": _club_user(),
            "booking": make_booking(),
            "meeting_url": "https://meet.example/abc",
        }
        params.update(overrides)
        return await controller.notify_new_organizer(**params)

    async def test_both_channels_succeed_with_the_created_texts(self) -> None:
        bot = AsyncMock()
        email = FakeEmailController()

        result = await self.notify(_controller(bot=bot, email_controller=email))

        assert result == NewOrganizerDeliveryDTO(telegram="delivered", email="sent")
        text = bot.send_message.await_args.kwargs["text"]
        assert "Новая запись" in text
        assert '<a href="https://meet.example/abc">Ссылка на встречу</a>' in text
        assert bot.send_message.await_args.kwargs["chat_id"] == 555
        assert email.calls[0]["to_email"] == "psychologist@example.test"
        assert (
            email.calls[0]["template_id"]
            == NotificationController.EMAIL_TEMPLATES["organizer"][TriggerEvent.BOOKING_CREATED]
        )
        assert email.calls[0]["context"]["OrganizerName"] == "Psychologist"

    async def test_telegram_failure_does_not_stop_the_email(self) -> None:
        bot = AsyncMock()
        bot.send_message.side_effect = RuntimeError("boom")
        email = FakeEmailController()

        result = await self.notify(_controller(bot=bot, email_controller=email))

        assert result == NewOrganizerDeliveryDTO(telegram="failed", email="sent")
        assert len(email.calls) == 1

    async def test_email_failure_does_not_stop_telegram(self) -> None:
        bot = AsyncMock()

        result = await self.notify(_controller(bot=bot, email_controller=FailingEmailController()))

        assert result == NewOrganizerDeliveryDTO(telegram="delivered", email="failed")
        bot.send_message.assert_awaited_once()

    async def test_no_chat_with_sent_email(self) -> None:
        bot = AsyncMock()

        result = await self.notify(
            _controller(bot=bot, email_controller=FakeEmailController()),
            user=_club_user(telegram_chat_id=None),
        )

        assert result == NewOrganizerDeliveryDTO(telegram="no_chat", email="sent")
        bot.send_message.assert_not_called()

    async def test_telegram_false_skips_the_bot(self) -> None:
        bot = AsyncMock()

        result = await self.notify(_controller(bot=bot, email_controller=FakeEmailController()), telegram=False)

        assert result == NewOrganizerDeliveryDTO(telegram="skipped", email="sent")
        bot.send_message.assert_not_called()

    async def test_email_false_skips_the_mail(self) -> None:
        email = FakeEmailController()

        result = await self.notify(_controller(bot=AsyncMock(), email_controller=email), email=False)

        assert result == NewOrganizerDeliveryDTO(telegram="delivered", email="skipped")
        assert email.calls == []

    async def test_missing_template_for_the_event_skips_the_mail(self, monkeypatch: pytest.MonkeyPatch) -> None:
        email = FakeEmailController()
        monkeypatch.setattr(NotificationController, "EMAIL_TEMPLATES", {"organizer": {}, "client": {}})

        result = await self.notify(_controller(bot=AsyncMock(), email_controller=email))

        assert result.email == "skipped"
        assert email.calls == []

    async def test_notify_organizer_still_swallows_email_errors(self) -> None:
        controller = _controller(bot=AsyncMock(), email_controller=FailingEmailController(), db=AsyncMock())

        await controller.notify_organizer_email(make_user(), make_booking(), TriggerEvent.BOOKING_CREATED)


class RejectingEmailController:
    async def send_email(self, **_: Any) -> None:
        raise BaseValidationError


class TestNewOrganizerIsolation:
    async def test_a_mail_rejected_for_good_is_skipped_not_failed(self) -> None:
        result = await _controller(bot=AsyncMock(), email_controller=RejectingEmailController()).notify_new_organizer(
            user=_club_user(),
            booking=make_booking(),
            meeting_url="https://meet.example/abc",
        )

        assert result == NewOrganizerDeliveryDTO(telegram="delivered", email="skipped")

    async def test_bad_zone_fails_telegram_but_email_is_still_attempted(self) -> None:
        bot = AsyncMock()
        email = FakeEmailController()

        result = await _controller(bot=bot, email_controller=email).notify_new_organizer(
            user=_club_user(time_zone="Nope/Zone"),
            booking=make_booking(),
            meeting_url="https://meet.example/abc",
        )

        assert result.telegram == "failed"
        assert result.email in {"sent", "failed"}
        bot.send_message.assert_not_called()

    async def test_bad_zone_email_context_failure_is_an_outcome(self) -> None:
        result = await _controller(bot=AsyncMock(), email_controller=FakeEmailController()).notify_new_organizer(
            user=_club_user(time_zone="Nope/Zone"),
            booking=make_booking(),
            meeting_url="https://meet.example/abc",
        )

        assert result == NewOrganizerDeliveryDTO(telegram="failed", email="failed")

    async def test_cancelled_error_from_the_bot_propagates(self) -> None:
        bot = AsyncMock()
        bot.send_message.side_effect = asyncio.CancelledError

        with pytest.raises(asyncio.CancelledError):
            await _controller(bot=bot, email_controller=FakeEmailController()).notify_new_organizer(
                user=_club_user(),
                booking=make_booking(),
                meeting_url="https://meet.example/abc",
            )

    async def test_empty_text_is_failed_and_sends_nothing(self, monkeypatch: pytest.MonkeyPatch) -> None:
        bot = AsyncMock()
        controller = _controller(bot=bot, email_controller=FakeEmailController())
        monkeypatch.setattr(controller, "_get_telegram_notification_text", lambda **_: None)

        result = await controller.notify_new_organizer(
            user=_club_user(),
            booking=make_booking(),
            meeting_url="https://meet.example/abc",
        )

        assert result.telegram == "failed"
        bot.send_message.assert_not_called()

    async def test_new_path_does_not_log_the_address(self) -> None:
        with capture_logs() as logs:
            await _controller(bot=AsyncMock(), email_controller=FakeEmailController()).notify_new_organizer(
                user=_club_user(),
                booking=make_booking(uid="uid-9"),
                meeting_url="https://meet.example/abc",
            )

        assert logs
        assert "psychologist@example.test" not in str(logs)
        sending = next(entry for entry in logs if "Sending email" in entry["event"])
        assert sending["booking_uid"] == "uid-9"
        assert sending["booking_user_uuid"] == "user-uuid-7"

    async def test_existing_path_still_logs_the_address(self) -> None:
        controller = _controller(bot=AsyncMock(), email_controller=FakeEmailController())

        with capture_logs() as logs:
            await controller.notify_organizer_email(make_user(), make_booking(), TriggerEvent.BOOKING_CREATED)

        sending = next(entry for entry in logs if "Sending email" in entry["event"])
        assert sending["email"] == "psychologist@example.test"


class TestNotifyOrganizerOutcomes:
    def controller(
        self,
        *,
        bot: AsyncMock,
        email: FakeEmailController,
        chat_id: int | None = 5,
    ) -> NotificationController:
        db = AsyncMock()
        db.get_organizer_chat_id.return_value = chat_id
        return NotificationController(db=db, bot=bot, settings=make_settings(), email_controller=email)

    async def test_both_channels_report_delivered(self) -> None:
        delivery = await self.controller(bot=AsyncMock(), email=FakeEmailController()).notify_organizer(
            make_user(),
            make_booking(),
            TriggerEvent.BOOKING_CREATED,
        )

        assert (delivery.telegram, delivery.email) == ("delivered", "sent")

    async def test_a_transport_error_is_an_outcome_and_does_not_stop_the_other_channel(self) -> None:
        bot = AsyncMock()
        bot.send_message.side_effect = RuntimeError("telegram down")
        email = FakeEmailController()

        delivery = await self.controller(bot=bot, email=email).notify_organizer(
            make_user(),
            make_booking(),
            TriggerEvent.BOOKING_CREATED,
        )

        assert (delivery.telegram, delivery.email) == ("failed", "sent")
        assert len(email.calls) == 1

    async def test_a_channel_not_asked_for_is_skipped_and_not_sent(self) -> None:
        bot = AsyncMock()
        email = FakeEmailController()

        delivery = await self.controller(bot=bot, email=email).notify_organizer(
            make_user(),
            make_booking(),
            TriggerEvent.BOOKING_CREATED,
            telegram=False,
        )

        assert (delivery.telegram, delivery.email) == ("skipped", "sent")
        bot.send_message.assert_not_awaited()

    async def test_no_chat_is_its_own_outcome(self) -> None:
        delivery = await self.controller(bot=AsyncMock(), email=FakeEmailController(), chat_id=None).notify_organizer(
            make_user(),
            make_booking(),
            TriggerEvent.BOOKING_CREATED,
        )

        assert delivery.telegram == "no_chat"


class TestPermanentChannelFailures:
    @staticmethod
    def controller(*, bot: AsyncMock, email: AsyncMock | None = None) -> NotificationController:
        db = AsyncMock()
        db.get_organizer_chat_id.return_value = 5
        return NotificationController(
            db=db,
            bot=bot,
            settings=make_settings(),
            email_controller=email or FakeEmailController(),
        )

    @pytest.mark.parametrize(
        ("error", "outcome"),
        [
            (
                TelegramForbiddenError(method=SendMessage(chat_id=5, text="x"), message="Forbidden: bot was blocked"),
                "no_chat",
            ),
            (
                TelegramBadRequest(method=SendMessage(chat_id=5, text="x"), message="Bad Request: chat not found"),
                "no_chat",
            ),
            (
                TelegramBadRequest(method=SendMessage(chat_id=5, text="x"), message="Bad Request: message is too long"),
                "failed",
            ),
            (TelegramRetryAfter(method=SendMessage(chat_id=5, text="x"), message="Flood", retry_after=3), "failed"),
            (RuntimeError("network"), "failed"),
        ],
    )
    async def test_telegram_outcome_of_an_error(self, error: Exception, outcome: str) -> None:
        bot = AsyncMock()
        bot.send_message.side_effect = error

        delivery = await self.controller(bot=bot).notify_organizer(
            make_user(),
            make_booking(),
            TriggerEvent.BOOKING_CREATED,
            email=False,
        )

        assert delivery.telegram == outcome

    @pytest.mark.parametrize(
        ("error", "outcome"),
        [
            (UnisenderGoValidationError("bad address"), "skipped"),
            (UnisenderGoRateLimitError("slow down"), "failed"),
            (UnisenderGoAuthenticationError("key"), "failed"),
            (UnisenderGoError("server error"), "failed"),
            (RuntimeError("network"), "failed"),
        ],
    )
    async def test_email_outcome_of_an_error(self, error: Exception, outcome: str) -> None:
        email = AsyncMock()
        email.send_email.side_effect = error

        delivery = await self.controller(bot=AsyncMock(), email=email).notify_organizer(
            make_user(),
            make_booking(),
            TriggerEvent.BOOKING_CREATED,
            telegram=False,
        )

        assert delivery.email == outcome


class TestSendToChatFinalRefusal:
    @staticmethod
    def controller(error: Exception) -> NotificationController:
        bot = AsyncMock()
        bot.send_message.side_effect = error
        return NotificationController(
            db=None,
            bot=bot,
            settings=make_settings(),
            email_controller=FakeEmailController(),
        )  # type: ignore[arg-type]

    async def test_a_blocked_bot_is_failed_for_admins_and_final_when_asked(self) -> None:
        error = TelegramForbiddenError(method=SendMessage(chat_id=5, text="x"), message="Forbidden: bot was blocked")
        controller = self.controller(error)

        assert await controller.send_to_chat(chat_id=5, text="t") == "failed"
        assert await controller.send_to_chat(chat_id=5, text="t", final_on_refusal=True) == "no_chat"

    async def test_other_errors_stay_failed_even_when_final_is_asked(self) -> None:
        controller = self.controller(RuntimeError("network"))

        assert await controller.send_to_chat(chat_id=5, text="t", final_on_refusal=True) == "failed"
