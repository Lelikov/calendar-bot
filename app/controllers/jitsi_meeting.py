"""JITSI-FALLBACK: the meeting path used before Zoom, kept as a way back while Zoom is being rolled out.

`Settings.meeting_provider` picks the path for a created or rescheduled booking that has no meeting yet. A booking
made here is marked in Cal.com's metadata, and every later event (a repeated webhook, reassignment, cancellation,
reminder) follows that mark, not the setting: switching the setting never moves an existing booking from one path
to the other.

To leave only Zoom, see "Removing the Jitsi fallback" in PROJECT_CONTEXT.md.
"""

import json
import time
from asyncio import sleep
from datetime import datetime

import jwt
import structlog

from app.controllers.locks import hold_booking_locks
from app.controllers.meet_notification_state import meeting_link_ttl_seconds
from app.dtos import BookingDTO, TriggerEvent, ZoomMeetingStatus
from app.interfaces.booking import IBookingDatabaseAdapter
from app.interfaces.cache import ICacheController
from app.interfaces.chat import IChatController
from app.interfaces.jitsi import IJitsiMeetingController
from app.interfaces.meeting import IMeetingController
from app.interfaces.notification import INotificationController
from app.interfaces.url_shortener import IUrlShortener, UrlShortenerError
from app.interfaces.zoom import IZoomMeetingDatabaseAdapter
from app.settings import Settings


logger = structlog.get_logger(__name__)

JITSI_PROVIDER = "jitsi"
# Holds the uid of the booking itself: Cal.com copies metadata to the booking a reschedule makes, and a copied
# mark must not count for the new booking.
JITSI_MARKER_METADATA_KEY = "jitsiMeetingFor"

ORGANIZER_URL_METADATA_KEY = "videoCallUrl"
CLIENT_URL_METADATA_KEY = "clientVideoCallUrl"
CLIENT_EXTERNAL_ID_PREFIX = "client_"
METADATA_WAIT_ATTEMPTS = 1
METADATA_WAIT_DELAY = 5
LINK_TIMESHIFT_SECONDS = 5 * 60
ZOOM_ACTIVE_STATUSES = frozenset({ZoomMeetingStatus.PENDING, ZoomMeetingStatus.SCHEDULED})
ACCEPTED_BOOKING_STATUS = "accepted"
CANCELLED_CACHE_KEY = "jitsi:cancelled:{booking_uid}"


def _metadata(booking: BookingDTO) -> dict:
    metadata = booking.metadata
    if isinstance(metadata, str):
        try:
            metadata = json.loads(metadata)
        except ValueError:
            return {}
    return metadata if isinstance(metadata, dict) else {}


def is_jitsi_booking(booking: BookingDTO | None) -> bool:
    return booking is not None and _metadata(booking).get(JITSI_MARKER_METADATA_KEY) == booking.uid


class JitsiMeetingController(IJitsiMeetingController):
    def __init__(
        self,
        *,
        db: IBookingDatabaseAdapter,
        zoom_db: IZoomMeetingDatabaseAdapter,
        shortener: IUrlShortener,
        chat_controller: IChatController,
        meeting_controller: IMeetingController,
        notification_controller: INotificationController,
        cache: ICacheController,
        settings: Settings,
    ) -> None:
        self.db = db
        self.zoom_db = zoom_db
        self.shortener = shortener
        self.chat_controller = chat_controller
        self.meeting_controller = meeting_controller
        self.notification_controller = notification_controller
        self.cache = cache
        self.settings = settings

    async def handles(self, *, booking: BookingDTO) -> bool:
        # A booking that already has a meeting keeps its path: Cal.com may deliver the same event again after
        # the setting was switched.
        if is_jitsi_booking(booking):
            return True
        if self.settings.meeting_provider != JITSI_PROVIDER:
            return False
        return await self.zoom_db.get_by_booking_uid(booking.uid) is None

    async def process_booking(self, *, booking: BookingDTO, trigger_event: TriggerEvent, is_reschedule: bool) -> None:
        # The lock is the one the Zoom path and the cancellation take, so a late event cannot bring back the
        # links of a booking cancelled meanwhile.
        async with hold_booking_locks(self.cache, booking_uids=[booking.uid]):
            if not await self._is_accepted(booking.uid):
                return
            # In memory first: the notifications below pick their email templates by the mark.
            booking.metadata = {**_metadata(booking), JITSI_MARKER_METADATA_KEY: booking.uid}
            await self._create_new_chat(booking=booking)
            previous_external_ids = [booking.from_reschedule or booking.uid] if is_reschedule else []
            # A Zoom meeting takes its short links with it, so there is nothing left to repoint.
            if booking.previous_booking is not None and await self._leave_previous(previous=booking.previous_booking):
                previous_external_ids = []
            # The booking's own links come last: a repeated event finds them made by the first one.
            organizer_url = await self._create_meeting_url(
                booking=booking,
                participant_id=booking.user.email,
                participant_name=booking.user.name,
                reused_booking_uids=[*previous_external_ids, booking.uid],
            )
            client_url = await self._create_meeting_url(
                booking=booking,
                participant_id=booking.client.email,
                participant_name=booking.client.name,
                reused_booking_uids=[*previous_external_ids, booking.uid],
                external_id_prefix=CLIENT_EXTERNAL_ID_PREFIX,
            )
        await self.notification_controller.notify_organizer(
            user=booking.user,
            booking=booking,
            trigger_event=trigger_event,
            meeting_url=organizer_url,
        )
        await self.notification_controller.notify_client(
            booking=booking,
            trigger_event=trigger_event,
            meeting_url=client_url,
        )

    async def _is_accepted(self, booking_uid: str) -> bool:
        """Tell whether the booking still stands. Caller holds the booking lock.

        Cal.com sends the cancellation webhook before it writes the status, so for a while the database still
        says "accepted" about a booking we have already cancelled; our own note covers that gap.
        """
        if await self.cache.get(CANCELLED_CACHE_KEY.format(booking_uid=booking_uid)):
            logger.info(f"Booking {booking_uid} was cancelled, its Jitsi meeting is not made again")
            return False
        current = await self.db.get_booking(booking_uid)
        if current is not None and current.status == ACCEPTED_BOOKING_STATUS:
            return True
        logger.info(f"Booking {booking_uid} is not accepted any more, its Jitsi meeting is left as it is")
        return False

    async def _leave_previous(self, *, previous: BookingDTO) -> bool:
        """Drop what the booking this one was rescheduled from had; True when that was a Zoom meeting."""
        zoom_row = await self.zoom_db.get_by_booking_uid(previous.uid)
        if zoom_row is None or zoom_row.status not in ZOOM_ACTIVE_STATUSES:
            await self.delete_chat(booking=previous)
            return False
        try:
            await self.meeting_controller.cancel_meeting(booking=previous)
        except Exception:
            logger.exception(f"Error while cancelling Zoom meeting of previous booking {previous.uid}")
        return True

    async def reassign_organizer(self, *, booking: BookingDTO) -> None:
        async with hold_booking_locks(self.cache, booking_uids=[booking.uid]):
            if not await self._is_accepted(booking.uid):
                return
            await self.delete_chat(booking=booking)
            await self._create_new_chat(booking=booking)
            await self._revoke_organizer_link(booking=booking)
            meeting_url = await self._create_meeting_url(
                booking=booking,
                participant_id=booking.user.email,
                participant_name=booking.user.name,
                reused_booking_uids=[],
            )
        await self.notification_controller.notify_organizer(
            user=booking.user,
            booking=booking,
            trigger_event=TriggerEvent.BOOKING_CREATED,
            meeting_url=meeting_url,
        )

    async def _revoke_organizer_link(self, *, booking: BookingDTO) -> None:
        """Take the short link away from the organizer the booking was reassigned from.

        Repointing it would let them in with the new organizer's token: they still have the same short url. What
        cannot be taken back is the token itself: Jitsi has no way to revoke one, and the room is the booking uid
        (the chat and the Jitsi webhook rely on that). They have it when the link they were sent was the long one
        (Shortify failed) or when the short link could already be opened; the admins are told then.
        """
        previous_url = _metadata(booking).get(ORGANIZER_URL_METADATA_KEY) or ""
        await self.shortener.delete_url(external_id=booking.uid)
        problem = None
        if time.time() >= booking.start_time.timestamp() - LINK_TIMESHIFT_SECONDS:
            problem = "его ссылка уже открывалась, токен из неё отозвать нельзя"
        if previous_url.startswith(self.settings.meeting_host_url):
            problem = "у него осталась прямая ссылка с токеном, отозвать её нельзя"
        if not await self._link_is_gone(booking.uid):
            problem = "его короткую ссылку не удалось удалить"
        if problem is None:
            return
        logger.error(f"Previous organizer of booking {booking.uid} may still enter its Jitsi meeting")
        await self.notification_controller.notify_admins(
            f"Бронь {booking.uid} переназначена, но прежний организатор может войти во встречу Jitsi: {problem}",
        )

    async def _link_is_gone(self, external_id: str) -> bool:
        try:
            return await self.shortener.get_url(external_id=external_id) is None
        except UrlShortenerError:
            logger.exception(f"Could not check short link {external_id}")
            return False

    async def cancel_meeting(self, *, booking: BookingDTO) -> None:
        async with hold_booking_locks(self.cache, booking_uids=[booking.uid]):
            await self.cache.set(
                CANCELLED_CACHE_KEY.format(booking_uid=booking.uid),
                "1",
                ttl_seconds=meeting_link_ttl_seconds(booking),
            )
            await self.delete_chat(booking=booking)
            await self.shortener.delete_url(external_id=booking.uid)
            await self.shortener.delete_url(external_id=f"{CLIENT_EXTERNAL_ID_PREFIX}{booking.uid}")

    async def delete_chat(self, *, booking: BookingDTO) -> None:
        try:
            await self.chat_controller.delete_chat(channel_id=booking.uid)
        except Exception:
            logger.exception(f"Error while deleting chat for booking {booking.uid}")

    async def _create_new_chat(self, *, booking: BookingDTO) -> None:
        try:
            await self.chat_controller.create_chat(
                channel_id=booking.uid,
                organizer_id=booking.user.email,
                client_id=booking.client.email,
            )
            await self.chat_controller.send_message(
                channel_id=booking.uid,
                user_id=booking.user.email,
                message={
                    "text": f"Добрый день! Меня зовут {booking.user.name}. Сегодня я буду вашим психологом.",
                },
            )
            await self.chat_controller.send_message(
                channel_id=booking.uid,
                user_id=booking.user.email,
                message={
                    "text": "Программа попросит дать разрешение к микрофону и видеокамере вашего компьютера - "
                    "РАЗРЕШИТЕ, так мы сможем говорить и видеть друг друга. "
                    "Чтобы подключиться к встрече нажмите на кнопку “Присоединиться к вызову”",
                },
            )
        except Exception:
            logger.exception("Error while creating chat")

    async def _create_meeting_url(
        self,
        *,
        booking: BookingDTO,
        participant_id: str,
        participant_name: str,
        reused_booking_uids: list[str],
        external_id_prefix: str = "",
    ) -> str:
        video_token = self._create_jitsi_token(
            booking=booking,
            participant_name=participant_name,
            external_id_prefix=external_id_prefix,
        )
        chat_token = self.chat_controller.create_token(
            user_id=participant_id,
            name=participant_name,
            expires_at=int(self._expiration(booking.end_time)),
        )
        meeting_url = await self._generate_url(
            booking=booking,
            long_url=f"{self.settings.meeting_host_url}/{booking.uid}?jwt_video={video_token}&jwt_chat={chat_token}",
            reused_external_ids=[external_id_prefix + uid for uid in reused_booking_uids],
            external_id_prefix=external_id_prefix,
        )
        await self._ensure_metadata_sync(booking.uid)
        await self.db.update_booking_meeting_url(
            booking_uid=booking.uid,
            url=booking.uid,
            metadata_key=JITSI_MARKER_METADATA_KEY,
        )
        await self.db.update_booking_meeting_url(
            booking_uid=booking.uid,
            url=meeting_url,
            metadata_key=CLIENT_URL_METADATA_KEY if external_id_prefix else ORGANIZER_URL_METADATA_KEY,
        )
        return meeting_url

    @staticmethod
    def _expiration(end_time: datetime) -> float:
        return end_time.timestamp() + LINK_TIMESHIFT_SECONDS

    def _create_jitsi_token(self, *, booking: BookingDTO, participant_name: str, external_id_prefix: str) -> str:
        payload = {
            "aud": self.settings.meeting_jwt_aud,
            "iss": self.settings.meeting_jwt_iss,
            "sub": "*",
            "room": booking.uid,
            "iat": int(time.time()),
            "nbf": booking.start_time.timestamp() - LINK_TIMESHIFT_SECONDS,
            "exp": self._expiration(booking.end_time),
            "context": {"user": {"name": participant_name, "role": "client" if external_id_prefix else "organizer"}},
        }
        return jwt.encode(payload, self.settings.jitsi_jwt_token, algorithm="HS256")

    async def _generate_url(
        self,
        *,
        booking: BookingDTO,
        long_url: str,
        reused_external_ids: list[str],
        external_id_prefix: str,
    ) -> str:
        """Point a short link at the long one: the first existing of the given links, otherwise a new one."""
        expires_at = self._expiration(booking.end_time)
        not_before = booking.start_time.timestamp() - LINK_TIMESHIFT_SECONDS
        external_id = external_id_prefix + booking.uid
        try:
            short_url = None
            for reused_external_id in dict.fromkeys(reused_external_ids):
                if await self.shortener.get_url(external_id=reused_external_id) is None:
                    continue
                short_url = await self.shortener.update_url_data(
                    long_url=long_url,
                    expires_at=expires_at,
                    not_before=not_before,
                    new_external_id=external_id,
                    old_external_id=reused_external_id,
                )
                break
            if short_url is None:
                short_url = await self.shortener.create_url(
                    long_url=long_url,
                    expires_at=expires_at,
                    not_before=not_before,
                    external_id=external_id,
                )
        except Exception:
            logger.exception("Error generating URL")
            return long_url
        return short_url or long_url

    async def _ensure_metadata_sync(self, uid: str) -> None:
        """Wait until Cal.com has written its own metadata, so our merge is not overwritten."""
        if await self._has_metadata(uid):
            return
        for _ in range(METADATA_WAIT_ATTEMPTS):
            await sleep(METADATA_WAIT_DELAY)
            if await self._has_metadata(uid):
                return

    async def _has_metadata(self, uid: str) -> bool:
        booking = await self.db.get_booking(uid)
        return bool(booking and booking.metadata and str(booking.metadata) != "{}")
