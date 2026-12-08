import pytest

from app.controllers.zoom_rename import RenameReport
from scripts import rename_zoom_meetings


def install_report(monkeypatch: pytest.MonkeyPatch, report: RenameReport, *, apply: bool) -> None:
    async def fake_run(*, apply: bool) -> RenameReport:
        assert apply is expected
        return report

    expected = apply
    monkeypatch.setattr(rename_zoom_meetings, "run", fake_run)
    monkeypatch.setattr("sys.argv", ["rename_zoom_meetings", *(["--apply"] if apply else [])])


def test_main_exits_with_error_when_a_meeting_failed(monkeypatch: pytest.MonkeyPatch) -> None:
    install_report(monkeypatch, RenameReport(renamed=[("a", "T")], failed=[("b", "ZoomError: down")]), apply=True)

    with pytest.raises(SystemExit) as exc_info:
        rename_zoom_meetings.main()

    assert exc_info.value.code == 1


def test_main_is_a_dry_run_by_default(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    topic = "Психолог Анна - Социальный тариф"
    install_report(monkeypatch, RenameReport(renamed=[("a", topic)], skipped=["c"]), apply=False)

    rename_zoom_meetings.main()

    out = capsys.readouterr().out
    assert "Mode: dry run" in out
    assert "Renamed (would be): 1" in out
    assert f"  a: {topic}" in out
