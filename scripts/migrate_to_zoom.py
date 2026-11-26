"""One-off migration of future bookings from Jitsi to Zoom: dry run by default, `--apply` to do it."""

import argparse
import asyncio
import sys
from datetime import UTC, datetime, timedelta
from logging import getLevelNamesMapping

from dishka import Scope, make_async_container

from app.config.logger import setup_logger
from app.controllers.zoom_migration import MigrationReport, migrate_bookings
from app.interfaces import IBookingDatabaseAdapter, IMeetingController, IUrlShortener, IZoomMeetingDatabaseAdapter
from app.ioc import AppProvider
from app.settings import Settings


HORIZON = timedelta(days=365)


def format_report(report: MigrationReport, *, apply: bool) -> str:
    lines = [f"Mode: {'APPLY' if apply else 'dry run'}"]
    lines.append(f"Migrated{'' if apply else ' (would be)'}: {len(report.migrated)}")
    lines.extend(f"  {uid}" for uid in report.migrated)
    lines.append(f"Skipped (already published): {len(report.skipped)}")
    lines.extend(f"  {uid}" for uid in report.skipped)
    lines.append(f"Failed: {len(report.failed)}")
    lines.extend(f"  {uid}: {reason}" for uid, reason in report.failed)
    marked = "marked 'manual' in zoom_meeting" if apply else "would be marked 'manual'"
    lines.append(f"Manual (window already open or organizer reassigned, {marked}): {len(report.manual)}")
    lines.extend(f"  {uid}" for uid in report.manual)
    return "\n".join(lines)


async def run(*, apply: bool) -> MigrationReport:
    container = make_async_container(AppProvider())
    try:
        settings = await container.get(Settings)
        setup_logger(log_level=getLevelNamesMapping().get(settings.log_level), console_render=settings.debug)
        now = datetime.now(UTC)
        async with container(scope=Scope.REQUEST) as request_container:
            booking_db = await request_container.get(IBookingDatabaseAdapter)
            bookings = await booking_db.get_bookings(
                start_time_from=settings.zoom_enabled_since,
                start_time_to=now + HORIZON,
            )
            return await migrate_bookings(
                bookings=bookings,
                meeting_controller=await request_container.get(IMeetingController),
                zoom_db=await request_container.get(IZoomMeetingDatabaseAdapter),
                shortener=await request_container.get(IUrlShortener),
                now=now,
                apply=apply,
            )
    finally:
        await container.close()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true", help="create Zoom meetings and update short links")
    args = parser.parse_args()
    report = asyncio.run(run(apply=args.apply))
    print(format_report(report, apply=args.apply))  # noqa: T201
    if report.failed:
        sys.exit(1)


if __name__ == "__main__":
    main()
