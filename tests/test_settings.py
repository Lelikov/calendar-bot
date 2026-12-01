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


def test_meetings_are_made_in_zoom_unless_switched_to_jitsi() -> None:
    assert make_settings().meeting_provider == "zoom"
    assert make_settings(meeting_provider="jitsi").meeting_provider == "jitsi"
    with pytest.raises(ValidationError, match="meeting_provider"):
        make_settings(meeting_provider="meet")
