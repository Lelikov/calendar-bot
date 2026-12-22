"""Print booking users as CSV for the club admin page's import: `email,booking_user_uuid,name`.

Read-only: nothing is written anywhere but stdout. It reads only id, uuid, e-mail and name, so it runs before the
Cal.com fork's club migration is applied. Logs and messages go to stderr and never carry e-mails or names.
Usage: `python -m scripts.export_booking_users > booking_users.csv`.
"""

import asyncio
import csv
import io
import logging
import sys

import structlog
from dishka import Scope, make_async_container

from app.dtos import BookingUserContactDTO
from app.interfaces import IBookingDatabaseAdapter
from app.ioc import AppProvider
from app.settings import Settings


HEADER = ("email", "booking_user_uuid", "name")
# A spreadsheet runs a cell that starts with one of these as a formula.
FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")


def safe_name(name: str) -> str:
    return f"'{name}" if name.startswith(FORMULA_PREFIXES) else name


def render_csv(users: list[BookingUserContactDTO], *, service_user_id: int | None) -> tuple[str, int]:
    """Return the CSV text and the count of users skipped for a missing e-mail or uuid."""
    out = io.StringIO()
    writer = csv.writer(out, lineterminator="\n")
    writer.writerow(HEADER)
    skipped = 0
    for user in users:
        if service_user_id is not None and user.id == service_user_id:
            continue
        if not user.email or not user.uuid:
            skipped += 1
            continue
        writer.writerow((user.email, user.uuid.lower(), safe_name(user.name or "")))
    return out.getvalue(), skipped


async def export_users(db: IBookingDatabaseAdapter, *, service_user_id: int | None) -> tuple[str, int]:
    return render_csv(await db.get_unlocked_user_contacts(), service_user_id=service_user_id)


async def run() -> tuple[str, int]:
    container = make_async_container(AppProvider())
    try:
        settings = await container.get(Settings)
        async with container(scope=Scope.REQUEST) as request_container:
            db = await request_container.get(IBookingDatabaseAdapter)
            return await export_users(db, service_user_id=settings.booking_service_user_id)
    finally:
        await container.close()


def main() -> None:
    # stdout carries the CSV only; structlog prints to stdout by default.
    structlog.configure(
        wrapper_class=structlog.make_filtering_bound_logger(logging.ERROR),
        logger_factory=structlog.PrintLoggerFactory(file=sys.stderr),
    )
    try:
        text, skipped = asyncio.run(run())
    except Exception as error:  # noqa: BLE001
        # The type only: the message of a database error may carry data.
        print(f"export failed: {type(error).__name__}", file=sys.stderr)  # noqa: T201
        sys.exit(1)
    # The CSV is built whole before the first byte is written, so a failure never leaves a partial file.
    sys.stdout.buffer.write(text.encode("utf-8"))
    sys.stdout.flush()
    if skipped:
        print(f"skipped {skipped} users without email or uuid", file=sys.stderr)  # noqa: T201


if __name__ == "__main__":
    main()
