import csv
import io
from collections.abc import Iterator
from unittest.mock import AsyncMock

import pytest
import structlog

from app.dtos import ClubUserDTO
from scripts import export_booking_users
from scripts.export_booking_users import export_users, render_csv


UUID = "AAAAAAAA-0000-4000-8000-00000000000A"


@pytest.fixture(autouse=True)
def restore_structlog() -> Iterator[None]:
    # main() points structlog at stderr for the whole process; keep that out of the other tests.
    yield
    structlog.reset_defaults()


def make_club_user(**overrides: object) -> ClubUserDTO:
    defaults: dict[str, object] = {
        "id": 1,
        "uuid": UUID,
        "name": "Anna Petrova",
        "email": "anna@example.test",
        "time_zone": "Europe/Moscow",
        "telegram_chat_id": None,
        "locked": False,
        "locked_by_admin": False,
        "locked_by_club": False,
        "club_unpaid_from": None,
        "club_freeze_start": None,
        "club_freeze_end": None,
    }
    defaults.update(overrides)
    return ClubUserDTO(**defaults)  # type: ignore[arg-type]


def parse(text: str) -> list[list[str]]:
    return list(csv.reader(io.StringIO(text)))


def test_header_and_rows_with_lowercase_uuid() -> None:
    text, skipped = render_csv([make_club_user()], service_user_id=None)

    assert text == f"email,booking_user_uuid,name\nanna@example.test,{UUID.lower()},Anna Petrova\n"
    assert skipped == 0


def test_empty_list_gives_header_only() -> None:
    text, skipped = render_csv([], service_user_id=None)

    assert text == "email,booking_user_uuid,name\n"
    assert skipped == 0


def test_name_with_comma_and_quote_is_escaped() -> None:
    text, _ = render_csv([make_club_user(name='Petrova, "Anna"')], service_user_id=None)

    assert parse(text)[1] == ["anna@example.test", UUID.lower(), 'Petrova, "Anna"']
    assert '"Petrova, ""Anna"""' in text


@pytest.mark.parametrize("prefix", ["=", "+", "-", "@", "\t", "\r"])
def test_name_that_looks_like_a_formula_is_prefixed(prefix: str) -> None:
    text, _ = render_csv([make_club_user(name=f"{prefix}HYPERLINK(1)")], service_user_id=None)

    assert parse(text)[1][2] == f"'{prefix}HYPERLINK(1)"


def test_ordinary_name_and_email_are_untouched() -> None:
    text, _ = render_csv([make_club_user(name="Ann-Marie", email="-a@example.test")], service_user_id=None)

    assert parse(text)[1] == ["-a@example.test", UUID.lower(), "Ann-Marie"]


def test_service_user_is_excluded() -> None:
    users = [make_club_user(id=1), make_club_user(id=2, email="service@example.test", uuid="b" * 8 + "-1")]

    text, skipped = render_csv(users, service_user_id=2)

    assert [row[0] for row in parse(text)[1:]] == ["anna@example.test"]
    assert skipped == 0


def test_user_without_email_or_uuid_is_skipped_and_counted() -> None:
    users = [make_club_user(email=""), make_club_user(uuid=""), make_club_user(id=3, email="ok@example.test")]

    text, skipped = render_csv(users, service_user_id=None)

    assert [row[0] for row in parse(text)[1:]] == ["ok@example.test"]
    assert skipped == 2


async def test_export_users_reads_unlocked_users_only() -> None:
    db = AsyncMock()
    db.get_unlocked_booking_users.return_value = [make_club_user()]

    text, skipped = await export_users(db, service_user_id=None)

    db.get_unlocked_booking_users.assert_awaited_once_with()
    assert text.startswith("email,booking_user_uuid,name\n")
    assert skipped == 0


def test_main_prints_csv_and_reports_skipped_without_identifiers(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    async def fake_run() -> tuple[str, int]:
        return "email,booking_user_uuid,name\nsecret@example.test,u,Secret Name\n", 2

    monkeypatch.setattr(export_booking_users, "run", fake_run)

    export_booking_users.main()

    captured = capsys.readouterr()
    assert captured.out == "email,booking_user_uuid,name\nsecret@example.test,u,Secret Name\n"
    assert captured.err.strip() == "skipped 2 users without email or uuid"


def test_main_stays_silent_on_stderr_when_nothing_is_skipped(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    async def fake_run() -> tuple[str, int]:
        return "email,booking_user_uuid,name\n", 0

    monkeypatch.setattr(export_booking_users, "run", fake_run)

    export_booking_users.main()

    assert capsys.readouterr().err == ""


def test_main_exits_non_zero_with_exception_type_only_when_database_is_unreachable(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    async def fake_run() -> tuple[str, int]:
        message = "connection to secret@example.test refused"
        raise ConnectionRefusedError(message)

    monkeypatch.setattr(export_booking_users, "run", fake_run)

    with pytest.raises(SystemExit) as exc_info:
        export_booking_users.main()

    captured = capsys.readouterr()
    assert exc_info.value.code == 1
    assert captured.out == ""
    assert captured.err.strip() == "export failed: ConnectionRefusedError"
