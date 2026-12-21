from datetime import datetime
from typing import ClassVar, Literal

import pytz
import structlog
from aiogram import Bot
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError
from aiogram.types import LinkPreviewOptions

from app.clients.exceptions import BaseValidationError
from app.controllers.notification_format import (
    TIME_FORMAT,  # noqa: F401 - kept importable from here
    client_info_link,
    format_participant_time,
    time_zone_city,
)
from app.controllers.tariff import is_commercial
from app.dtos import (
    BookingDTO,
    CancellationRefund,
    ClubUserDTO,
    NewOrganizerDeliveryDTO,
    TriggerEvent,
    UserDTO,
)
from app.interfaces import INotificationController
from app.interfaces.booking import IBookingDatabaseAdapter
from app.interfaces.mail import IEmailController
from app.settings import Settings


def _is_permanent_telegram_refusal(error: Exception) -> bool:
    """Tell whether Telegram will never take a message for this chat: the bot is blocked or the chat is gone."""
    if isinstance(error, TelegramForbiddenError):
        return True
    return isinstance(error, TelegramBadRequest) and "chat not found" in str(error).lower()


logger = structlog.get_logger(__name__)


def _meeting_link_context(meeting_url: str | None) -> dict[str, str]:
    """Show either the meeting button or "the link comes later": the templates' simple engine has no conditions.

    mso-hide is for Outlook, which ignores display.
    """
    if meeting_url:
        return {
            "MeetingLinkDisplay": "block",
            "MeetingLinkMsoHide": "none",
            "MeetingLaterDisplay": "none",
            "MeetingLaterMsoHide": "all",
        }
    return {
        "MeetingLinkDisplay": "none",
        "MeetingLinkMsoHide": "all",
        "MeetingLaterDisplay": "block",
        "MeetingLaterMsoHide": "none",
    }


class NotificationController(INotificationController):
    # Cancelling a paid booking: the client's email depends on whether the money comes
    # back. Cal.com decides that and sends it in the webhook; here it only picks a
    # template.
    #
    # This does not concern the organizer - their side never receives the money, so their
    # cancellation email stays the single one from EMAIL_TEMPLATES. Bookings with no
    # payment keep the old template too.
    CLIENT_CANCELLED_TEMPLATES: ClassVar = {
        CancellationRefund.FULL: "458af1da-2e60-11f1-ab1f-aa5f97242f68",
        CancellationRefund.NONE: "6505ed3c-9245-11f1-9667-aec22e8f6b54",
    }

    # Templates with the meeting link are the "(Zoom)" copies: they show "the link comes later" instead of the
    # button when there is no meeting yet (see _meeting_link_context).
    EMAIL_TEMPLATES: ClassVar = {
        "organizer": {
            TriggerEvent.BOOKING_CREATED: "a68bf672-e1f3-11f1-ab65-fa5b6b99df30",
            TriggerEvent.BOOKING_RESCHEDULED: "a6f2f1ce-e1f3-11f1-989e-66f2c6dae2f0",
            # The booking confirmation again, now with the button: it is the email the link was missing from.
            TriggerEvent.MEETING_LINK_READY: "a68bf672-e1f3-11f1-ab65-fa5b6b99df30",
            TriggerEvent.BOOKING_CANCELLED: "e825b1ee-3281-11f1-8ffc-aa5f97242f68",
        },
        "client": {
            TriggerEvent.BOOKING_CREATED: "a77add96-e1f3-11f1-8d0a-3e404e030a3f",
            TriggerEvent.BOOKING_RESCHEDULED: "a8072148-e1f3-11f1-8450-52f445ff4933",
            TriggerEvent.MEETING_LINK_READY: "a77add96-e1f3-11f1-8d0a-3e404e030a3f",
            TriggerEvent.BOOKING_CANCELLED: "458af1da-2e60-11f1-ab1f-aa5f97242f68",
            TriggerEvent.BOOKING_REMINDER: "a885ef1e-e1f3-11f1-b04d-927381fe45d8",
            TriggerEvent.BOOKING_REJECTED: "7bd3f34a-3284-11f1-948b-aa5f97242f68",
        },
    }

    def __init__(
        self,
        db: IBookingDatabaseAdapter,
        bot: Bot,
        settings: Settings,
        email_controller: IEmailController,
    ) -> None:
        self.db = db
        self.bot = bot
        self.settings = settings
        self.email_controller = email_controller
        self.timeshift = 10 * 60

    @staticmethod
    def build_rebook_url(*, booking: BookingDTO, settings: Settings) -> str:
        """Pick the booking link for "book a new consultation" in client emails.

        A commercial (full-price) booking lives on a personal child event type of a
        Cal.com MANAGED event type - parentId is set and the slug matches the configured
        full-price slug. Everything else (social tariff, missing event type data, no
        organizer username) falls back to the shared social booking link so the button
        is never left without a destination.
        """
        username = booking.user.username if booking.user else None
        if is_commercial(booking=booking, settings=settings) and username:
            return f"{settings.cal_public_url.rstrip('/')}/{username}/{booking.event_type_slug}"
        return settings.social_booking_url

    @staticmethod
    def get_time_zone_city(*, time_zone: str) -> str:
        return time_zone_city(time_zone=time_zone)

    @staticmethod
    def _get_participant_time(participant_tz_str: str, start_time: datetime | None) -> str:
        if not start_time:
            return ""
        return format_participant_time(time_zone=participant_tz_str, moment=start_time)

    @staticmethod
    def _build_previous_meetings_html(meeting_dates: list[str]) -> str:
        if not meeting_dates:
            return ""
        items = "".join(f'<li style="margin-bottom: 4px;">{date}</li>' for date in meeting_dates)
        return (
            '<table width="100%" cellpadding="0" cellspacing="0" role="presentation"'
            ' style="background-color: #f9fafb; border-radius: 12px; border: 1px solid #e5e7eb; margin-bottom: 24px;">'
            '<tr><td style="padding: 24px;">'
            '<p style="margin: 0 0 12px 0; color: #374151; font-size: 16px; font-family: inherit;">'
            "<strong>Ваши последние встречи:</strong></p>"
            '<ul style="margin: 0; padding-left: 20px; color: #4b5563; font-size: 15px; line-height: 1.6; '
            'font-family: inherit;">'
            f"{items}"
            "</ul></td></tr></table>"
        )

    @staticmethod
    def _build_rejection_reason(
        *,
        rejection_type: str | None,
        active_booking_start_text: str | None,
        last_meeting_date: str | None,
    ) -> str:
        if rejection_type == "has_active_booking":
            return (
                f"У вас уже есть одна подтверждённая встреча с психологом на {active_booking_start_text}, "
                "поэтому мы не можем записать вас на консультацию. "
                "По правилам проекта, нельзя записаться на несколько консультаций одновременно."
            )
        if rejection_type == "month_limit":
            return (
                "В этом месяце вы уже использовали доступный лимит — 2 встречи, поэтому мы не можем записать вас "
                "на консультацию с психологом."
            )
        if rejection_type == "year_limit":
            return (
                "В этом году вы уже использовали доступный лимит — 10 встреч, поэтому мы не можем записать вас "
                "на консультацию с психологом."
            )
        if rejection_type == "min_interval":
            date_part = f" ({last_meeting_date})" if last_meeting_date else ""
            return (
                f"С момента вашей последней встречи{date_part} прошло менее 7 календарных дней, поэтому мы не "
                f"можем записать вас на консультацию с психологом."
            )
        if rejection_type == "cancelled_booking":
            date_part = f" ({last_meeting_date})" if last_meeting_date else ""
            return (
                f"Ваша последняя запись{date_part} была отменена. По правилам проекта, следующая консультация "
                "возможна не ранее чем через 2 месяца после отмены, поэтому мы не можем записать вас "
                "на консультацию с психологом."
            )
        return "К сожалению, сейчас мы не можем подтвердить вашу запись."

    def _calculate_duration(self, start_time: datetime, end_time: datetime) -> str:
        duration_seconds = (end_time - start_time).total_seconds()
        duration_minutes = int((duration_seconds - self.timeshift) / 60)
        return f"{duration_minutes} минут"

    def _get_tariff_mark(self, *, booking: BookingDTO) -> str:
        """Line telling the organizer the tariff of the booking; empty when its event type is unknown."""
        if booking.event_type_id is None:
            return ""
        tariff = "Социальный" if booking.event_type_id == self.settings.social_event_type_id else "Коммерческий"
        return f"\n🏷 <b>{tariff} тариф</b>"

    def _client_info_link(self, *, booking_uid: str) -> str:
        return client_info_link(booking_host_url=self.settings.booking_host_url, booking_uid=booking_uid)

    def _get_telegram_notification_text(
        self,
        *,
        booking: BookingDTO,
        time_zone: str,
        meeting_url: str | None,
        trigger_event: TriggerEvent,
    ) -> str | None:
        start_time = booking.start_time
        booking_uid = booking.uid
        previous_start_time = booking.previous_booking.start_time if booking.previous_booking else None
        organizer_time = self._get_participant_time(participant_tz_str=time_zone, start_time=start_time)

        # No meeting yet (e.g. no free Zoom host): the repair job makes it later, the admins already know.
        meeting_link = (
            f'🔗 <a href="{meeting_url}">Ссылка на встречу</a>'
            if meeting_url
            else "🔗 Ссылка на встречу появится позже"
        )
        tariff_mark = self._get_tariff_mark(booking=booking)
        messages = {}

        if trigger_event == TriggerEvent.BOOKING_CREATED:
            messages[TriggerEvent.BOOKING_CREATED] = f"""✅ <b>Новая запись</b>{tariff_mark}

📅 <b>Время начала:</b> {organizer_time}
🌍 <b>Часовой пояс:</b> {self.get_time_zone_city(time_zone=time_zone)}

{meeting_link}
{self._client_info_link(booking_uid=booking_uid)}"""

        if trigger_event == TriggerEvent.BOOKING_RESCHEDULED:
            previous_time = self._get_participant_time(participant_tz_str=time_zone, start_time=previous_start_time)
            messages[TriggerEvent.BOOKING_RESCHEDULED] = f"""↻ <b>Встреча перенесена</b>{tariff_mark}

📅 <b>Предыдущее время начала:</b> {previous_time}
📅 <b>Новое время начала:</b> {organizer_time}
🌍 <b>Часовой пояс:</b> {self.get_time_zone_city(time_zone=time_zone)}

{meeting_link}
{self._client_info_link(booking_uid=booking_uid)}"""

        if trigger_event == TriggerEvent.BOOKING_CANCELLED:
            messages[TriggerEvent.BOOKING_CANCELLED] = f"""❌ <b>Встреча отменена</b>{tariff_mark}

📅 <b>Время начала:</b> {organizer_time}
🌍 <b>Часовой пояс:</b> {self.get_time_zone_city(time_zone=time_zone)}
{self._client_info_link(booking_uid=booking_uid)}"""

        if trigger_event == TriggerEvent.MEETING_LINK_READY:
            messages[TriggerEvent.MEETING_LINK_READY] = f"""🔗 <b>Ссылка на встречу готова</b>

📅 <b>Время начала:</b> {organizer_time}
🌍 <b>Часовой пояс:</b> {self.get_time_zone_city(time_zone=time_zone)}

{meeting_link}
{self._client_info_link(booking_uid=booking_uid)}"""

        if trigger_event == TriggerEvent.MEETING_ENDING_SOON:
            messages[TriggerEvent.MEETING_ENDING_SOON] = """⏳ <b>Встреча автоматически завершится через 5 минут</b>

Предупредите, пожалуйста, клиента: Zoom закроет встречу для всех участников."""

        if trigger_event == TriggerEvent.MEET_CLIENT_JOINED:
            messages[TriggerEvent.MEET_CLIENT_JOINED] = f"""🏃<b>Клиент зашел на встречу</b>

📅 <b>Время начала:</b> {organizer_time}
{meeting_link}
{self._client_info_link(booking_uid=booking_uid)}

⚠️ Если после этого сообщения вы не видите клиента, обновите страницу встречи в браузере и подключитесь снова ⚠️
"""

        return messages.get(trigger_event)

    async def notify_organizer_telegram(
        self,
        user: UserDTO,
        booking: BookingDTO,
        trigger_event: TriggerEvent,
        meeting_url: str | None = None,
    ) -> None:
        await self._deliver_organizer_telegram(
            user=user,
            booking=booking,
            trigger_event=trigger_event,
            meeting_url=meeting_url,
        )

    async def _deliver_organizer_telegram(
        self,
        *,
        user: UserDTO,
        booking: BookingDTO,
        trigger_event: TriggerEvent,
        meeting_url: str | None,
    ) -> Literal["delivered", "no_chat", "failed", "skipped"]:
        """Send the organizer's Telegram message and say what happened; a transport error is "failed", not raised.

        "skipped": the event has no Telegram text. A failed chat lookup or text building still propagates.
        """
        organizer_chat_id = await self.db.get_organizer_chat_id(user.email)
        if not organizer_chat_id:
            logger.warning("Organizer chat ID not found", email=user.email)
            return "no_chat"

        notification_text = self._get_telegram_notification_text(
            booking=booking,
            time_zone=user.time_zone,
            meeting_url=meeting_url,
            trigger_event=trigger_event,
        )

        if not notification_text:
            return "skipped"
        logger.info("Sending telegram notification to organizer", email=user.email, trigger_event=trigger_event)
        try:
            await self.bot.send_message(
                chat_id=organizer_chat_id,
                text=notification_text,
                link_preview_options=LinkPreviewOptions(is_disabled=True),
            )
        except Exception as error:
            if _is_permanent_telegram_refusal(error):
                # The bot is blocked or the chat is gone: no retry can change that, the same as no chat at all.
                logger.warning(
                    f"Telegram refuses the organizer for good: {type(error).__name__}",
                    email=user.email,
                    trigger_event=trigger_event,
                )
                return "no_chat"
            logger.exception("Error sending telegram notification", email=user.email, trigger_event=trigger_event)
            return "failed"
        return "delivered"

    def _prepare_email_context(
        self,
        *,
        booking: BookingDTO,
        trigger_event: TriggerEvent,
        participant_time_zone: str,
        meeting_url: str | None,
        additional_context: dict,
    ) -> dict:
        participant_time = self._get_participant_time(participant_time_zone, booking.start_time)

        context = {
            "Duration": self._calculate_duration(booking.start_time, booking.end_time),
            "TimeZone": self.get_time_zone_city(time_zone=participant_time_zone),
            "MeetingUrl": meeting_url.replace("https://", "") if meeting_url else "",
            **_meeting_link_context(meeting_url),
            **additional_context,
            "StartTime": participant_time,
        }

        if trigger_event == TriggerEvent.BOOKING_RESCHEDULED:
            context["StartTime"] = self._get_participant_time(
                participant_time_zone,
                booking.previous_booking.start_time if booking.previous_booking else None,
            )
            context["RescheduleStartTime"] = participant_time

        return context

    @staticmethod
    def _email_metadata(*, booking_uid: str, trigger_event: TriggerEvent, role: str) -> dict[str, str]:
        """Keys Unisender Go echoes back in the delivery webhooks.

        Without booking_uid a webhook event cannot be tied to a meeting, and the handler
        drops it - the same webhook channel also carries emails of other systems.
        """
        return {
            "booking_uid": booking_uid,
            "trigger_event": str(trigger_event),
            "role": role,
        }

    async def _send_email_or_raise(
        self,
        *,
        recipient_email: str,
        role: str,
        trigger_event: TriggerEvent,
        context: dict,
        booking_uid: str,
        template_id: str | None = None,
        log_identity: dict[str, str] | None = None,
    ) -> Literal["sent", "skipped"]:
        """Send one email; "skipped" when no template is configured, transport errors propagate.

        log_identity replaces the recipient's address in the log line (the club flow logs ids only).
        """
        template_id = template_id or self.EMAIL_TEMPLATES.get(role, {}).get(trigger_event)
        if not template_id:
            logger.warning("No email template for trigger event", trigger_event=trigger_event, role=role)
            return "skipped"

        # The template goes into the log: a cancellation now has two of them, and
        # without it the log cannot tell whether the email promised a refund.
        logger.info(
            f"Sending email to {role}",
            **(log_identity if log_identity is not None else {"email": recipient_email}),
            trigger_event=trigger_event,
            template_id=template_id,
        )
        await self.email_controller.send_email(
            to_email=recipient_email,
            context=context,
            template_id=template_id,
            metadata=self._email_metadata(booking_uid=booking_uid, trigger_event=trigger_event, role=role),
        )
        return "sent"

    async def _send_email_notification(
        self,
        *,
        recipient_email: str,
        role: str,
        trigger_event: TriggerEvent,
        context: dict,
        booking_uid: str,
        template_id: str | None = None,
    ) -> Literal["sent", "skipped", "failed"]:
        """Send one email; a transport error is logged and answered as "failed", never raised."""
        try:
            return await self._send_email_or_raise(
                recipient_email=recipient_email,
                role=role,
                trigger_event=trigger_event,
                context=context,
                booking_uid=booking_uid,
                template_id=template_id,
            )
        except BaseValidationError:
            # The mail service rejects this very request (400/422): the same request fails again, so it is final.
            logger.exception(f"Email to {role} is rejected for good")
            return "skipped"
        except Exception:
            logger.exception(f"Error sending email to {role}")
            return "failed"

    def _organizer_email_context(
        self,
        *,
        organizer_name: str,
        booking: BookingDTO,
        trigger_event: TriggerEvent,
        time_zone: str,
        meeting_url: str | None,
    ) -> dict:
        return self._prepare_email_context(
            booking=booking,
            trigger_event=trigger_event,
            participant_time_zone=time_zone,
            meeting_url=meeting_url,
            additional_context={
                "OrganizerName": organizer_name,
                "ClientName": booking.client.name,
            },
        )

    async def notify_organizer_email(
        self,
        organizer: UserDTO,
        booking: BookingDTO,
        trigger_event: TriggerEvent,
        meeting_url: str | None = None,
    ) -> None:
        await self._deliver_organizer_email(
            organizer=organizer,
            booking=booking,
            trigger_event=trigger_event,
            meeting_url=meeting_url,
        )

    async def _deliver_organizer_email(
        self,
        *,
        organizer: UserDTO,
        booking: BookingDTO,
        trigger_event: TriggerEvent,
        meeting_url: str | None,
    ) -> Literal["sent", "skipped", "failed"]:
        context = self._organizer_email_context(
            organizer_name=organizer.name,
            booking=booking,
            trigger_event=trigger_event,
            time_zone=organizer.time_zone,
            meeting_url=meeting_url,
        )

        return await self._send_email_notification(
            recipient_email=organizer.email,
            role="organizer",
            trigger_event=trigger_event,
            context=context,
            booking_uid=booking.uid,
        )

    async def notify_organizer(
        self,
        user: UserDTO,
        booking: BookingDTO,
        trigger_event: TriggerEvent,
        meeting_url: str | None = None,
        *,
        telegram: bool = True,
        email: bool = True,
    ) -> NewOrganizerDeliveryDTO:
        """Send the organizer's message and return the outcome per channel; a channel not asked for is "skipped".

        A transport error of one channel never stops the other and is not raised, only reported as "failed": the
        caller that must not lose the message (a change of psychologist) repeats the failed channel alone.
        """
        telegram_outcome: Literal["delivered", "no_chat", "failed", "skipped"] = "skipped"
        if telegram:
            telegram_outcome = await self._deliver_organizer_telegram(
                user=user,
                booking=booking,
                trigger_event=trigger_event,
                meeting_url=meeting_url,
            )
        email_outcome: Literal["sent", "skipped", "failed"] = "skipped"
        if email:
            email_outcome = await self._deliver_organizer_email(
                organizer=user,
                booking=booking,
                trigger_event=trigger_event,
                meeting_url=meeting_url,
            )
        return NewOrganizerDeliveryDTO(telegram=telegram_outcome, email=email_outcome)

    async def send_to_chat(
        self,
        *,
        chat_id: int | None,
        text: str,
        final_on_refusal: bool = False,
    ) -> Literal["delivered", "no_chat", "failed"]:
        """Send HTML to a known chat and report the outcome.

        A blocked bot or a missing chat is "failed" too, unless `final_on_refusal`: then it is "no_chat", an answer
        no retry can change (for messages to a psychologist that must not be repeated for ever, never for admins).
        """
        if chat_id is None:
            return "no_chat"
        try:
            await self.bot.send_message(
                chat_id=chat_id,
                text=text,
                parse_mode=ParseMode.HTML,
                link_preview_options=LinkPreviewOptions(is_disabled=True),
            )
        except Exception as error:  # noqa: BLE001 - any transport error is just an outcome
            # Class name only: the text and the chat id are personal data.
            logger.warning(f"Telegram send failed: {type(error).__name__}")
            if final_on_refusal and _is_permanent_telegram_refusal(error):
                return "no_chat"
            return "failed"
        return "delivered"

    async def notify_new_organizer(
        self,
        *,
        user: ClubUserDTO,
        booking: BookingDTO,
        meeting_url: str,
        telegram: bool = True,
        email: bool = True,
    ) -> NewOrganizerDeliveryDTO:
        """Send the "new booking" message of notify_organizer(BOOKING_CREATED), returning an outcome per channel."""
        telegram_outcome: Literal["delivered", "no_chat", "failed", "skipped"] = "skipped"
        if telegram:
            telegram_outcome = await self._send_new_organizer_telegram(
                user=user,
                booking=booking,
                meeting_url=meeting_url,
            )

        email_outcome: Literal["sent", "skipped", "failed"] = "skipped"
        if email:
            email_outcome = await self._send_new_organizer_email(user=user, booking=booking, meeting_url=meeting_url)
        return NewOrganizerDeliveryDTO(telegram=telegram_outcome, email=email_outcome)

    async def _send_new_organizer_telegram(
        self,
        *,
        user: ClubUserDTO,
        booking: BookingDTO,
        meeting_url: str,
    ) -> Literal["delivered", "no_chat", "failed"]:
        try:
            text = self._get_telegram_notification_text(
                booking=booking,
                time_zone=user.time_zone,
                meeting_url=meeting_url,
                trigger_event=TriggerEvent.BOOKING_CREATED,
            )
        except Exception as error:  # noqa: BLE001 - any building error is just an outcome
            logger.warning(
                f"New organizer telegram text failed: {type(error).__name__}",
                booking_uid=booking.uid,
                booking_user_uuid=user.uuid,
            )
            return "failed"
        if not text:
            return "failed"
        return await self.send_to_chat(chat_id=user.telegram_chat_id, text=text, final_on_refusal=True)

    async def _send_new_organizer_email(
        self,
        *,
        user: ClubUserDTO,
        booking: BookingDTO,
        meeting_url: str,
    ) -> Literal["sent", "skipped", "failed"]:
        try:
            return await self._send_email_or_raise(
                recipient_email=user.email,
                role="organizer",
                trigger_event=TriggerEvent.BOOKING_CREATED,
                context=self._organizer_email_context(
                    organizer_name=user.name,
                    booking=booking,
                    trigger_event=TriggerEvent.BOOKING_CREATED,
                    time_zone=user.time_zone,
                    meeting_url=meeting_url,
                ),
                booking_uid=booking.uid,
                log_identity={"booking_uid": booking.uid, "booking_user_uuid": user.uuid},
            )
        except BaseValidationError as error:
            # The mail service rejects this very request (400/422): it would fail again, so the answer is final.
            logger.warning(
                f"Email to new organizer is rejected for good: {type(error).__name__}",
                booking_uid=booking.uid,
                booking_user_uuid=user.uuid,
            )
            return "skipped"
        except Exception as error:  # noqa: BLE001 - any transport error is just an outcome
            logger.warning(
                f"Email to new organizer failed: {type(error).__name__}",
                booking_uid=booking.uid,
                booking_user_uuid=user.uuid,
            )
            return "failed"

    def _client_template_id(self, *, trigger_event: TriggerEvent, refund: CancellationRefund | None) -> str | None:
        """Client email template for the cases where the plain event-to-template map is not enough.

        Returns None both when no money was involved and when no template is configured
        for this outcome yet; either way the old cancellation email goes out. Staying
        silent instead would be worse - the client would not learn about the cancellation
        at all.
        """
        if trigger_event != TriggerEvent.BOOKING_CANCELLED or refund is None:
            return None

        template_id = self.CLIENT_CANCELLED_TEMPLATES.get(refund)
        if not template_id:
            logger.warning("No cancellation email template for refund outcome", refund=refund)
            return None
        return template_id

    async def notify_client_email(
        self,
        *,
        booking: BookingDTO,
        trigger_event: TriggerEvent,
        meeting_url: str | None = None,
        refund: CancellationRefund | None = None,
    ) -> None:
        context = self._prepare_email_context(
            booking=booking,
            participant_time_zone=booking.client.time_zone,
            trigger_event=trigger_event,
            meeting_url=meeting_url,
            additional_context={
                "ClientName": booking.client.name,
                "CancelLink": f"{self.settings.booking_host_url.replace('https://', '')}/booking/{booking.uid}",
                "RebookUrl": self.build_rebook_url(booking=booking, settings=self.settings),
            },
        )

        await self._send_email_notification(
            recipient_email=booking.client.email,
            role="client",
            trigger_event=trigger_event,
            context=context,
            booking_uid=booking.uid,
            template_id=self._client_template_id(trigger_event=trigger_event, refund=refund),
        )

    async def notify_client(
        self,
        booking: BookingDTO,
        trigger_event: TriggerEvent,
        meeting_url: str | None = None,
        refund: CancellationRefund | None = None,
    ) -> None:
        await self.notify_client_email(
            booking=booking,
            trigger_event=trigger_event,
            meeting_url=meeting_url,
            refund=refund,
        )

    async def notify_client_booking_rejected(
        self,
        *,
        booking: BookingDTO,
        available_from: datetime,
        previous_meeting_dates: list[datetime],
        rejection_type: str | None,
        active_booking_start: datetime | None,
    ) -> None:
        try:
            available_from_text = self._get_participant_time(booking.client.time_zone, available_from)
            previous_meeting_dates_text = [
                start_time.astimezone(pytz.timezone(booking.client.time_zone)).strftime("%d.%m.%Y")
                for start_time in previous_meeting_dates
            ]
            rejection_reason = self._build_rejection_reason(
                rejection_type=rejection_type,
                active_booking_start_text=(
                    self._get_participant_time(booking.client.time_zone, active_booking_start)
                    if active_booking_start
                    else None
                ),
                last_meeting_date=previous_meeting_dates_text[0] if previous_meeting_dates_text else None,
            )
            previous_meetings_html = self._build_previous_meetings_html(previous_meeting_dates_text)
            context = {
                "ClientName": booking.client.name,
                "RejectionReason": rejection_reason,
                "AvailableFrom": available_from_text,
                "PreviousMeetings": previous_meetings_html,
                "RebookUrl": self.build_rebook_url(booking=booking, settings=self.settings),
            }
            template_id = self.EMAIL_TEMPLATES.get("client", {}).get(TriggerEvent.BOOKING_REJECTED)
            await self.email_controller.send_email(
                to_email=booking.client.email,
                context=context,
                template_id=template_id,
                metadata=self._email_metadata(
                    booking_uid=booking.uid,
                    trigger_event=TriggerEvent.BOOKING_REJECTED,
                    role="client",
                ),
            )
        except Exception:
            logger.exception(
                "Error sending rejected booking notification to client",
                booking_uid=booking.uid,
                client_email=booking.client.email,
            )

    async def notify_admins(self, text: str) -> bool:
        """Send to every admin chat; True when at least one of them got it, so callers know to retry otherwise."""
        delivered = False
        for chat_id in self.settings.admin_chat_ids:
            try:
                await self.bot.send_message(
                    chat_id=chat_id,
                    text=text,
                    parse_mode=ParseMode.HTML,
                    link_preview_options=LinkPreviewOptions(is_disabled=True),
                )
            except Exception:
                logger.exception(f"Failed to send admin alert to chat {chat_id}", chat_id=chat_id)
                continue
            delivered = True
        return delivered
