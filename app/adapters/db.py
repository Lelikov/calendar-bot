import datetime
from datetime import UTC

from sqlalchemy.engine import RowMapping

from app.dtos import (
    AttendeeBookingDTO,
    BookingClientDTO,
    BookingDTO,
    BookingUserContactDTO,
    ClubUserDTO,
    EventTypeLicenseDTO,
    UserDTO,
    ZoomLicenseLimitDTO,
)
from app.interfaces import IBookingDatabaseAdapter
from app.interfaces.sql import ISqlExecutor


_CLUB_USER_SELECT = """
    SELECT id, uuid, name, email, "timeZone", telegram_chat_id, locked, "lockedByAdmin", "lockedByClub",
           "clubUnpaidFrom", "clubFreezeStart", "clubFreezeEnd",
           (
               users.role = 'ADMIN'
               OR EXISTS (
                   SELECT 1 FROM "Membership" m
                   WHERE m."userId" = users.id AND m.accepted = TRUE AND m.role IN ('ADMIN', 'OWNER')
                     AND m."teamId" = (SELECT et."teamId" FROM "EventType" et WHERE et.id = :social_event_type_id)
               )
           ) AS "isBookingAdmin"
    FROM users
"""


def _to_db(value: datetime.datetime) -> datetime.datetime:
    """Naive UTC for a `timestamp` column; a naive value would be silently read as local time, so reject it."""
    if value.tzinfo is None:
        msg = f"Expected a timezone-aware datetime, got naive {value!r}"
        raise ValueError(msg)
    return value.astimezone(UTC).replace(tzinfo=None)


def _to_db_or_none(value: datetime.datetime | None) -> datetime.datetime | None:
    return None if value is None else _to_db(value)


def _from_db_or_none(value: datetime.datetime | None) -> datetime.datetime | None:
    # The driver hands `timestamp` back naive; it always holds UTC.
    return None if value is None else value.replace(tzinfo=UTC)


def _fill_club_user_dto(row: RowMapping) -> ClubUserDTO:
    return ClubUserDTO(
        id=row["id"],
        uuid=str(row["uuid"]),
        name=row["name"],
        email=row["email"],
        time_zone=row["timeZone"],
        telegram_chat_id=row["telegram_chat_id"],
        locked=row["locked"],
        locked_by_admin=row["lockedByAdmin"],
        locked_by_club=row["lockedByClub"],
        club_unpaid_from=_from_db_or_none(row["clubUnpaidFrom"]),
        club_freeze_start=_from_db_or_none(row["clubFreezeStart"]),
        club_freeze_end=_from_db_or_none(row["clubFreezeEnd"]),
        is_booking_admin=bool(row["isBookingAdmin"]),
    )


class BookingDatabaseAdapter(IBookingDatabaseAdapter):
    def __init__(self, sql: ISqlExecutor, *, social_event_type_id: int = 30) -> None:
        self.sql = sql
        # Its team is the club's team: only a membership there makes a booking admin (see `_CLUB_USER_SELECT`).
        self.social_event_type_id = social_event_type_id

    @staticmethod
    def _normalize_email(email: str) -> str:
        local_part, _, domain = email.strip().lower().partition("@")
        normalized_local = local_part.split("+", maxsplit=1)[0]
        return f"{normalized_local}@{domain}" if domain else normalized_local

    async def get_attendee_bookings_by_email(self, *, email: str) -> list[AttendeeBookingDTO]:
        normalized_email = self._normalize_email(email)
        query = """
                SELECT b.id,
                       b.uid,
                       b.status,
                       b."startTime",
                       b."endTime",
                       a.name,
                       a.email,
                       COALESCE(a."badConnection", FALSE) AS "badConnection"
                FROM public."Booking" b
                         LEFT JOIN "Attendee" a ON a."bookingId" = b.id
                WHERE regexp_replace(lower(a.email), '[+][^@]*@', '@') = :normalized_email
                  AND (b.rescheduled IS NULL or b.rescheduled = FALSE)
                """
        rows = await self.sql.fetch_all(query, {"normalized_email": normalized_email})
        return [
            AttendeeBookingDTO(
                booking_id=row["id"],
                booking_uid=row["uid"],
                name=row["name"],
                email=row["email"],
                start_time=row["startTime"].replace(tzinfo=UTC),
                end_time=row["endTime"].replace(tzinfo=UTC),
                status=row["status"],
                bad_connection=row["badConnection"],
            )
            for row in rows
        ]

    async def delete_booking_and_attendee_by_booking_id(self, *, booking_id: int) -> None:
        statements = [
            ('DELETE FROM "Attendee" WHERE "bookingId" = :booking_id', {"booking_id": booking_id}),
            ('DELETE FROM public."Booking" WHERE id = :booking_id', {"booking_id": booking_id}),
        ]
        await self.sql.execute_in_transaction(statements)

    async def get_user_by_email(self, email: str) -> UserDTO | None:
        row = await self.sql.fetch_one("SELECT * FROM users WHERE email = :email", {"email": email})
        if not row:
            return None
        return UserDTO(
            id=row["id"],
            name=row["name"],
            email=row["email"],
            locked=row["locked"],
            time_zone=row["timeZone"],
            telegram_chat_id=row["telegram_chat_id"],
            telegram_token=row["telegram_token"],
        )

    async def get_user_by_id(self, user_id: int) -> UserDTO | None:
        row = await self.sql.fetch_one(
            "SELECT * FROM users WHERE id = :user_id",
            {"user_id": user_id},
        )
        if not row:
            return None
        return UserDTO(
            id=row["id"],
            name=row["name"],
            email=row["email"],
            locked=row["locked"],
            time_zone=row["timeZone"],
            telegram_chat_id=row["telegram_chat_id"],
            telegram_token=row["telegram_token"],
        )

    async def get_organizer_chat_id(self, email: str) -> int | None:
        query = (
            "SELECT telegram_chat_id FROM users "
            "WHERE locked = FALSE "
            "AND email = :email "
            "AND telegram_chat_id IS NOT NULL"
        )
        row = await self.sql.fetch_one(query, {"email": email})
        if row:
            return row["telegram_chat_id"]
        return None

    async def get_booking(self, booking_uid: str) -> BookingDTO | None:
        query = """
            SELECT
                b.*,
                u.id as user_id_val, u.name as user_name, u.email as user_email, u.locked as user_locked,
                u."timeZone" as user_time_zone, u.telegram_chat_id as user_telegram_chat_id,
                u.telegram_token as user_telegram_token, u.username as user_username,
                et.slug as event_type_slug, et."parentId" as event_type_parent_id,
                a.name as client_name, a.email as client_email, a."timeZone" as client_time_zone
            FROM public."Booking" b
            LEFT JOIN users u ON b."userId" = u.id
            LEFT JOIN "EventType" et ON et.id = b."eventTypeId"
            LEFT JOIN "Attendee" a ON a."bookingId" = b.id
            WHERE b.uid = :booking_uid
        """
        row = await self.sql.fetch_one(query, {"booking_uid": booking_uid})
        if row:
            return self._fill_booking_dto(row)
        return None

    async def get_booking_starts(self, *, booking_uids: list[str]) -> dict[str, tuple[datetime.datetime, str]]:
        if not booking_uids:
            return {}
        query = """
            SELECT uid, "startTime", status
            FROM public."Booking"
            WHERE uid = ANY(CAST(:uids AS text[]))
        """
        rows = await self.sql.fetch_all(query, {"uids": list(booking_uids)})
        return {row["uid"]: (row["startTime"].replace(tzinfo=UTC), row["status"]) for row in rows}

    async def update_booking_meeting_url(self, booking_uid: str, url: str, metadata_key: str) -> None:
        query = """
            UPDATE public."Booking"
            SET metadata = COALESCE(metadata, '{}'::jsonb) ||
                           jsonb_build_object(CAST(:metadata_key AS text), CAST(:url AS text))
            WHERE uid = :booking_uid
        """
        await self.sql.execute(query, {"booking_uid": booking_uid, "url": url, "metadata_key": metadata_key})

    async def get_zoom_license_limits(self) -> list[ZoomLicenseLimitDTO]:
        """Teams Cal.com counts Zoom licenses for: those with a limit or with an event type that uses a license.

        A copy of a managed event type has no team of its own: Cal.com takes its team from the parent.
        """
        query = """
            SELECT t.slug AS team_slug, t."zoomLicenseLimit" AS license_limit
            FROM "Team" t
            WHERE t."zoomLicenseLimit" IS NOT NULL
               OR EXISTS (SELECT 1
                          FROM "EventType" et
                                   LEFT JOIN "EventType" parent ON parent.id = et."parentId"
                          WHERE COALESCE(et."teamId", parent."teamId") = t.id
                            AND (et."usesZoomLicense" OR COALESCE(parent."usesZoomLicense", FALSE)))
            ORDER BY t.slug
        """
        rows = await self.sql.fetch_all(query, {})
        return [ZoomLicenseLimitDTO(team_slug=row["team_slug"], limit=row["license_limit"]) for row in rows]

    async def get_event_type_license(self, event_type_id: int) -> EventTypeLicenseDTO | None:
        """Read how Cal.com limits the event type by Zoom licenses.

        A copy of a managed event type belongs to a user, not to a team: Cal.com counts it by the team of its
        parent and takes the parent's mark as its own, so both are read the same way here.
        """
        query = """
            SELECT et.id, et.slug,
                   (et."usesZoomLicense" OR COALESCE(parent."usesZoomLicense", FALSE)) AS uses_zoom_license,
                   t.slug AS team_slug, t."zoomLicenseLimit" AS team_limit
            FROM "EventType" et
            LEFT JOIN "EventType" parent ON parent.id = et."parentId"
            LEFT JOIN "Team" t ON t.id = COALESCE(et."teamId", parent."teamId")
            WHERE et.id = :event_type_id
        """
        row = await self.sql.fetch_one(query, {"event_type_id": event_type_id})
        if not row:
            return None
        return EventTypeLicenseDTO(
            event_type_id=row["id"],
            slug=row["slug"],
            uses_zoom_license=row["uses_zoom_license"],
            team_slug=row["team_slug"],
            team_limit=row["team_limit"],
        )

    async def get_club_users(self, *, uuids: list[str]) -> list[ClubUserDTO]:
        if not uuids:
            return []
        query = f"""
            {_CLUB_USER_SELECT}
            WHERE lower(CAST(uuid AS text)) = ANY(CAST(:uuids AS text[]))
            ORDER BY id
        """
        rows = await self.sql.fetch_all(
            query,
            {"uuids": [uuid.lower() for uuid in uuids], "social_event_type_id": self.social_event_type_id},
        )
        return [_fill_club_user_dto(row) for row in rows]

    async def get_unlocked_booking_users(self) -> list[ClubUserDTO]:
        """Every unlocked Cal.com user: the table has no flag for who can host, so none is applied."""
        query = f"""
            {_CLUB_USER_SELECT}
            WHERE locked = FALSE
            ORDER BY id
        """
        rows = await self.sql.fetch_all(query, {"social_event_type_id": self.social_event_type_id})
        return [_fill_club_user_dto(row) for row in rows]

    async def get_unlocked_user_contacts(self) -> list[BookingUserContactDTO]:
        """Read id, uuid, e-mail and name only: the export of users runs before the fork's club migration."""
        query = """
            SELECT id, uuid, email, name
            FROM users
            WHERE locked = FALSE
            ORDER BY id
        """
        rows = await self.sql.fetch_all(query, {})
        return [
            BookingUserContactDTO(id=row["id"], uuid=str(row["uuid"]), email=row["email"], name=row["name"])
            for row in rows
        ]

    async def set_club_windows(
        self,
        *,
        user_id: int,
        unpaid_from: datetime.datetime | None,
        freeze_start: datetime.datetime | None,
        freeze_end: datetime.datetime | None,
    ) -> None:
        values = {
            "user_id": user_id,
            "unpaid_from": _to_db_or_none(unpaid_from),
            "freeze_start": _to_db_or_none(freeze_start),
            "freeze_end": _to_db_or_none(freeze_end),
        }
        query = """
            UPDATE users
            SET "clubUnpaidFrom" = :unpaid_from,
                "clubFreezeStart" = :freeze_start,
                "clubFreezeEnd" = :freeze_end
            WHERE id = :user_id
        """
        await self.sql.execute(query, values)

    async def set_locked_by_club(self, *, user_id: int, value: bool) -> None:
        # `locked` is derived by database triggers from "lockedByAdmin" OR "lockedByClub": never written here.
        query = """
            UPDATE users
            SET "lockedByClub" = :value
            WHERE id = :user_id
        """
        await self.sql.execute(query, {"user_id": user_id, "value": value})

    async def get_organizer_bookings(self, *, user_id: int, ends_after: datetime.datetime) -> list[BookingDTO]:
        query = """
            SELECT
                b.*,
                u.id as user_id_val, u.name as user_name, u.email as user_email, u.locked as user_locked,
                u."timeZone" as user_time_zone, u.telegram_chat_id as user_telegram_chat_id,
                u.telegram_token as user_telegram_token, u.username as user_username,
                et.slug as event_type_slug, et."parentId" as event_type_parent_id,
                a.name as client_name, a.email as client_email, a."timeZone" as client_time_zone
            FROM public."Booking" b
            LEFT JOIN users u ON b."userId" = u.id
            LEFT JOIN "EventType" et ON et.id = b."eventTypeId"
            LEFT JOIN "Attendee" a ON a."bookingId" = b.id
            WHERE b.status = 'accepted'
                AND b."userId" = :user_id
                AND b."endTime" > :ends_after
            ORDER BY b."startTime" ASC, b.id ASC, a.id ASC
        """
        rows = await self.sql.fetch_all(query, {"user_id": user_id, "ends_after": _to_db(ends_after)})
        # The Attendee join gives one row per attendee; the club step decides per booking, so keep the first row.
        first_rows: dict[str, RowMapping] = {}
        for row in rows:
            first_rows.setdefault(row["uid"], row)
        return [self._fill_booking_dto(row) for row in first_rows.values()]

    async def get_bookings(
        self,
        start_time_from: datetime.datetime,
        start_time_to: datetime.datetime,
    ) -> list[BookingDTO]:
        query = """
            SELECT
                b.*,
                u.id as user_id_val, u.name as user_name, u.email as user_email, u.locked as user_locked,
                u."timeZone" as user_time_zone, u.telegram_chat_id as user_telegram_chat_id,
                u.telegram_token as user_telegram_token, u.username as user_username,
                et.slug as event_type_slug, et."parentId" as event_type_parent_id,
                a.name as client_name, a.email as client_email, a."timeZone" as client_time_zone
            FROM public."Booking" b
            LEFT JOIN users u ON b."userId" = u.id
            LEFT JOIN "EventType" et ON et.id = b."eventTypeId"
            LEFT JOIN "Attendee" a ON a."bookingId" = b.id
            WHERE b.status = 'accepted'
                AND b."startTime" BETWEEN
            :start_time_from
            AND
            :start_time_to
        """
        rows = await self.sql.fetch_all(
            query,
            {
                "start_time_from": start_time_from.astimezone(UTC).replace(tzinfo=None),
                "start_time_to": start_time_to.astimezone(UTC).replace(tzinfo=None),
            },
        )
        return [self._fill_booking_dto(row) for row in rows]

    @staticmethod
    def _fill_booking_dto(row: RowMapping) -> BookingDTO:
        user = UserDTO(
            id=row["user_id_val"],
            name=row["user_name"],
            email=row["user_email"],
            locked=row["user_locked"],
            time_zone=row["user_time_zone"],
            telegram_chat_id=row["user_telegram_chat_id"],
            telegram_token=row["user_telegram_token"],
            username=row["user_username"],
        )

        client = BookingClientDTO(
            name=row["client_name"],
            email=row["client_email"],
            time_zone=row["client_time_zone"],
        )

        return BookingDTO(
            id=row["id"],
            uid=row["uid"],
            # Absent until the fork's club migration is applied: the bot's ordinary work must not depend on it.
            assignment_version=row.get("assignmentVersion", None),
            user_id=row["userId"],
            event_type_id=row["eventTypeId"],
            title=row["title"],
            description=row["description"],
            start_time=row["startTime"].replace(tzinfo=UTC),
            end_time=row["endTime"].replace(tzinfo=UTC),
            created_at=row["createdAt"],
            updated_at=row["updatedAt"],
            location=row["location"],
            paid=row["paid"],
            status=row["status"],
            cancellation_reason=row["cancellationReason"],
            rejection_reason=row["rejectionReason"],
            from_reschedule=row["fromReschedule"],
            rescheduled=row["rescheduled"],
            dynamic_event_slug_ref=row["dynamicEventSlugRef"],
            dynamic_group_slug_ref=row["dynamicGroupSlugRef"],
            recurring_event_id=row["recurringEventId"],
            custom_inputs=row["customInputs"],
            sms_reminder_number=row["smsReminderNumber"],
            destination_calendar_id=row["destinationCalendarId"],
            scheduled_jobs=row["scheduledJobs"],
            metadata=row["metadata"],
            responses=row["responses"],
            is_recorded=row["isRecorded"],
            ical_sequence=row["iCalSequence"],
            ical_uid=row["iCalUID"],
            user_primary_email=row["userPrimaryEmail"],
            idempotency_key=row["idempotencyKey"],
            no_show_host=row["noShowHost"],
            rating=row["rating"],
            rating_feedback=row["ratingFeedback"],
            cancelled_by=row["cancelledBy"],
            rescheduled_by=row["rescheduledBy"],
            one_time_password=row["oneTimePassword"],
            reassign_reason=row["reassignReason"],
            reassign_by_id=row["reassignById"],
            event_type_slug=row["event_type_slug"],
            event_type_parent_id=row["event_type_parent_id"],
            user=user,
            client=client,
        )
