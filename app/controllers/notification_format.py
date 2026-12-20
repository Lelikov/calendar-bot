"""Pure text helpers shared by the organizer notifications and the club access messages."""

from datetime import datetime

import pytz
from babel.dates import get_timezone_location


TIME_FORMAT = "%d-%m-%Y, %H:%M"


def format_participant_time(*, time_zone: str, moment: datetime) -> str:
    """Show a moment in the participant's zone; an unknown zone raises, as it always did."""
    return moment.astimezone(pytz.timezone(time_zone)).strftime(TIME_FORMAT)


def time_zone_city(*, time_zone: str) -> str:
    return get_timezone_location(time_zone, locale="ru", return_city=True)


def client_info_link(*, booking_host_url: str, booking_uid: str) -> str:
    return f'👤 <a href="{booking_host_url}/booking/{booking_uid}">Информация o клиенте</a>'
