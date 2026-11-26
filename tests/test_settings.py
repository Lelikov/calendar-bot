import pytest
from pydantic import ValidationError

from tests.factories import make_settings


def test_zoom_host_user_ids_require_at_least_one_host() -> None:
    with pytest.raises(ValidationError, match="zoom_host_user_ids"):
        make_settings(zoom_host_user_ids=[])
