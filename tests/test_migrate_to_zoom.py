import pytest

from app.controllers.zoom_migration import MigrationReport
from scripts import migrate_to_zoom


def install_report(monkeypatch: pytest.MonkeyPatch, report: MigrationReport) -> None:
    async def fake_run(*, apply: bool) -> MigrationReport:
        assert apply is True
        return report

    monkeypatch.setattr(migrate_to_zoom, "run", fake_run)
    monkeypatch.setattr("sys.argv", ["migrate_to_zoom", "--apply"])


def test_main_exits_with_error_when_a_booking_failed(monkeypatch: pytest.MonkeyPatch) -> None:
    install_report(monkeypatch, MigrationReport(migrated=["a"], failed=[("b", "no short link")]))

    with pytest.raises(SystemExit) as exc_info:
        migrate_to_zoom.main()

    assert exc_info.value.code == 1


def test_main_succeeds_without_failures(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    install_report(monkeypatch, MigrationReport(migrated=["a"], manual=["c"]))

    migrate_to_zoom.main()

    assert "Migrated: 1" in capsys.readouterr().out
