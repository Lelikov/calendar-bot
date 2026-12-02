from typing import Any
from unittest.mock import AsyncMock

import pytest

from app.controllers.notification import NotificationController
from app.dtos import CancellationRefund, TriggerEvent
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


class TestJitsiFallbackTemplates:
    """JITSI-FALLBACK: delete together with the fallback."""

    async def test_jitsi_booking_gets_the_original_templates(
        self,
        notification_controller: NotificationController,
        email_controller: FakeEmailController,
    ) -> None:
        booking = make_booking(metadata={"jitsiMeetingFor": "booking-uid"})

        await notification_controller.notify_client_email(
            booking=booking,
            trigger_event=TriggerEvent.BOOKING_REMINDER,
            meeting_url="https://meet.example/abc",
        )
        await notification_controller.notify_organizer_email(
            make_user(),
            booking,
            TriggerEvent.BOOKING_CREATED,
            "https://meet.example/abc",
        )
        await notification_controller.notify_organizer_email(make_user(), booking, TriggerEvent.BOOKING_CANCELLED)

        reminder, created, cancelled = email_controller.calls
        assert reminder["template_id"] == "84fe871e-2dd4-11f1-a2fc-66028c6421c3"
        assert created["template_id"] == "e05d2280-3286-11f1-b49a-aa5f97242f68"
        # Not a template with a meeting link: one for both paths.
        assert cancelled["template_id"] == "e825b1ee-3281-11f1-8ffc-aa5f97242f68"

    async def test_zoom_booking_keeps_the_zoom_templates(
        self,
        notification_controller: NotificationController,
        email_controller: FakeEmailController,
    ) -> None:
        await notification_controller.notify_client_email(
            booking=make_booking(metadata={"jitsiMeetingFor": "another-uid"}),
            trigger_event=TriggerEvent.BOOKING_REMINDER,
            meeting_url="https://meet.example/abc",
        )

        assert email_controller.calls[0]["template_id"] == "a885ef1e-e1f3-11f1-b04d-927381fe45d8"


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
