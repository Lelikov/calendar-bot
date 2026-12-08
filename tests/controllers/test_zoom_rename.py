from datetime import UTC, datetime
from typing import Any

from app.clients.zoom_client.exceptions import ZoomError
from app.controllers.zoom_rename import RenameReport, rename_meetings
from app.dtos import ZoomMeetingDTO, ZoomMeetingStatus
from tests.factories import make_booking, make_settings, make_user
from tests.fakes import FakeZoomClient, FakeZoomMeetingDb


START = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
SOCIAL_TOPIC = "Психолог Анна - Социальный тариф"


def booking(uid: str = "uid-1", **overrides: Any) -> Any:
    defaults: dict[str, Any] = {"uid": uid, "user": make_user(name="Анна")}
    defaults.update(overrides)
    return make_booking(**defaults)


class Env:
    def __init__(self) -> None:
        self.zoom_db = FakeZoomMeetingDb()
        self.zoom_client = FakeZoomClient()

    def add_row(self, uid: str = "uid-1", **overrides: Any) -> None:
        defaults: dict[str, Any] = {
            "id": len(self.zoom_db.rows) + 1,
            "booking_uid": uid,
            "host_user_id": "host-1",
            "window_start": START,
            "window_end": START,
            "status": ZoomMeetingStatus.SCHEDULED,
            "zoom_meeting_id": 500 + len(self.zoom_db.rows),
        }
        defaults.update(overrides)
        self.zoom_db.add(ZoomMeetingDTO(**defaults))

    async def rename(self, *bookings: Any, apply: bool = True) -> RenameReport:
        return await rename_meetings(
            bookings=list(bookings),
            zoom_db=self.zoom_db,
            zoom_client=self.zoom_client,
            settings=make_settings(),
            apply=apply,
        )


async def test_renames_social_and_commercial_meetings() -> None:
    env = Env()
    env.add_row("uid-1")
    env.add_row("uid-2", status=ZoomMeetingStatus.PENDING)
    commercial = booking("uid-2", event_type_parent_id=42, event_type_slug="consultation")

    report = await env.rename(booking("uid-1"), commercial)

    assert report == RenameReport(
        renamed=[("uid-1", SOCIAL_TOPIC), ("uid-2", "Психолог Анна - Коммерческий тариф")],
    )
    assert env.zoom_client.calls == [
        ("update_meeting_topic", {"zoom_meeting_id": 500, "topic": SOCIAL_TOPIC}),
        ("update_meeting_topic", {"zoom_meeting_id": 501, "topic": "Психолог Анна - Коммерческий тариф"}),
    ]


async def test_dry_run_reports_without_calling_zoom() -> None:
    env = Env()
    env.add_row()

    report = await env.rename(booking(), apply=False)

    assert report.renamed == [("uid-1", SOCIAL_TOPIC)]
    assert env.zoom_client.calls == []


async def test_skips_bookings_with_nothing_to_rename() -> None:
    env = Env()
    env.add_row("no-meeting", zoom_meeting_id=None, status=ZoomMeetingStatus.PENDING)
    env.add_row("cancelled", status=ZoomMeetingStatus.CANCELLED)
    env.add_row("no-organizer")

    report = await env.rename(
        booking("no-row"),
        booking("no-meeting"),
        booking("cancelled"),
        booking("no-organizer", user=None),
    )

    assert report == RenameReport(skipped=["no-row", "no-meeting", "cancelled", "no-organizer"])
    assert env.zoom_client.calls == []


async def test_zoom_failure_is_reported_and_the_rest_is_renamed() -> None:
    env = Env()
    env.add_row("uid-1")
    env.add_row("uid-2")

    async def fail_once() -> None:
        del env.zoom_client.hooks["update_meeting_topic"]
        raise ZoomError("down")

    env.zoom_client.hooks["update_meeting_topic"] = fail_once

    report = await env.rename(booking("uid-1"), booking("uid-2"))

    assert report.failed == [("uid-1", "ZoomError: down")]
    assert report.renamed == [("uid-2", SOCIAL_TOPIC)]
