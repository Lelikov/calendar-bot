"""One-off rename of future Zoom meetings to "psychologist - tariff": dry run by default, `--apply` to do it."""

import argparse
import asyncio
import sys
from datetime import UTC, datetime, timedelta
from logging import getLevelNamesMapping

from dishka import Scope, make_async_container

from app.config.logger import setup_logger
from app.controllers.zoom_rename import RenameReport, rename_meetings
from app.interfaces import IBookingDatabaseAdapter, IZoomClient, IZoomMeetingDatabaseAdapter
from app.ioc import AppProvider
from app.settings import Settings


HORIZON = timedelta(days=365)


def format_report(report: RenameReport, *, apply: bool) -> str:
    lines = [f"Mode: {'APPLY' if apply else 'dry run'}"]
    lines.append(f"Renamed{'' if apply else ' (would be)'}: {len(report.renamed)}")
    lines.extend(f"  {uid}: {topic}" for uid, topic in report.renamed)
    lines.append(f"Skipped (no Zoom meeting, no organizer, or the meeting is over): {len(report.skipped)}")
    lines.extend(f"  {uid}" for uid in report.skipped)
    lines.append(f"Failed: {len(report.failed)}")
    lines.extend(f"  {uid}: {reason}" for uid, reason in report.failed)
    return "\n".join(lines)


async def run(*, apply: bool) -> RenameReport:
    container = make_async_container(AppProvider())
    try:
        settings = await container.get(Settings)
        setup_logger(log_level=getLevelNamesMapping().get(settings.log_level), console_render=settings.debug)
        now = datetime.now(UTC)
        async with container(scope=Scope.REQUEST) as request_container:
            booking_db = await request_container.get(IBookingDatabaseAdapter)
            bookings = await booking_db.get_bookings(start_time_from=now, start_time_to=now + HORIZON)
            return await rename_meetings(
                bookings=bookings,
                zoom_db=await request_container.get(IZoomMeetingDatabaseAdapter),
                zoom_client=await request_container.get(IZoomClient),
                settings=settings,
                apply=apply,
            )
    finally:
        await container.close()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true", help="rename the meetings in Zoom")
    args = parser.parse_args()
    report = asyncio.run(run(apply=args.apply))
    print(format_report(report, apply=args.apply))  # noqa: T201
    if report.failed:
        sys.exit(1)


if __name__ == "__main__":
    main()
