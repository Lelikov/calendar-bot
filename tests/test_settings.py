from datetime import UTC, datetime

import pytest
from pydantic import ValidationError

from tests.factories import make_settings


def test_zoom_host_user_ids_require_at_least_one_host() -> None:
    with pytest.raises(ValidationError, match="zoom_host_user_ids"):
        make_settings(zoom_host_user_ids=[])


def test_repair_takes_bookings_created_since_the_release_or_the_zoom_boundary() -> None:
    released_at = datetime(2025, 11, 20, tzinfo=UTC)

    assert make_settings().zoom_repair_created_since == make_settings().zoom_enabled_since
    assert make_settings(zoom_released_at=released_at).zoom_repair_created_since == released_at


def test_the_fork_timeout_has_its_own_setting_with_a_default_of_30_seconds() -> None:
    assert make_settings().booking_service_timeout_seconds == 30
    assert make_settings(club_access_timeout_seconds=2).booking_service_timeout_seconds == 30


@pytest.mark.parametrize("value", [1, 30, 120])
def test_the_fork_timeout_accepts_one_to_120_seconds(value: float) -> None:
    assert make_settings(booking_service_timeout_seconds=value).booking_service_timeout_seconds == value


@pytest.mark.parametrize("value", [0, 0.5, 121, -1])
def test_the_fork_timeout_outside_one_to_120_seconds_is_refused(value: float) -> None:
    with pytest.raises(ValidationError, match="booking_service_timeout_seconds"):
        make_settings(booking_service_timeout_seconds=value)
