import json
from pathlib import Path

import pytest

from app.controllers.meeting_quality import FPS, KBPS, MS, PERCENT, normalize_qos_point, parse_quantity


FIXTURES = Path(__file__).parent.parent / "fixtures" / "zoom_dashboard"
ORGANIZER = "Организатор Тест"


@pytest.mark.parametrize(
    ("value", "unit", "expected"),
    [
        ("56 ms", MS, 56.0),
        ("0.0%", PERCENT, 0.0),
        ("295 kbps", KBPS, 295.0),
        ("26 fps", FPS, 26.0),
        ("56 MS", MS, 56.0),
        ("", MS, None),
        ("-", MS, None),
        (None, MS, None),
        ("1,5 ms", MS, None),
        ("360*640", FPS, None),
        ("56 s", MS, None),
        ("2 mbps", KBPS, None),
        ("5", PERCENT, None),
        ("5 ms", PERCENT, None),
    ],
)
def test_parse_quantity(value: object, unit: str, expected: float | None) -> None:
    assert parse_quantity(value, unit=unit) == expected


def test_normalize_point_from_spike() -> None:
    data = json.loads((FIXTURES / "past_qos.json").read_text(encoding="utf-8"))
    organizer = next(p for p in data["participants"] if p["user_name"] == ORGANIZER)

    result = normalize_qos_point(organizer["user_qos"][0])

    assert result["streams"]["audio_output"]["latency_ms"] == 5.0
    assert result["streams"]["video_output"]["resolution"] == "640*360"
    assert result["streams"]["video_output"]["fps"] == 23.0
    assert "fps" not in result["streams"]["audio_output"]
    assert result["cpu"] == {"zoom_avg_pct": None, "zoom_max_pct": None, "system_max_pct": None}
    assert result["socket_breaks"] == []


def test_normalize_reads_cpu_and_socket_breaks() -> None:
    raw = {
        "date_time": "2026-11-16T20:19:00Z",
        "cpu_usage": {
            "zoom_avg_cpu_usage": "5%",
            "zoom_max_cpu_usage": "12%",
            "system_max_cpu_usage": "40%",
        },
        "video_socket_break": {"socket_break": True, "socket_recover": False},
        "audio_socket_break": {"socket_break": False, "socket_recover": False},
    }

    result = normalize_qos_point(raw)

    assert result["cpu"] == {"zoom_avg_pct": 5.0, "zoom_max_pct": 12.0, "system_max_pct": 40.0}
    assert result["socket_breaks"] == ["video"]


def test_normalize_ignores_unknown_and_empty() -> None:
    result = normalize_qos_point({"date_time": "2026-11-16T20:19:00Z", "foo": {"x": "1"}})

    assert result["streams"] == {}
    assert result["socket_breaks"] == []


def test_normalize_unit_mismatch_yields_none() -> None:
    raw = {"audio_output": {"latency": "56 s", "bitrate": "2 mbps", "jitter": "3 ms"}}

    stream = normalize_qos_point(raw)["streams"]["audio_output"]

    assert stream["latency_ms"] is None
    assert stream["bitrate_kbps"] is None
    assert stream["jitter_ms"] == 3.0


def test_normalize_malformed_shapes_never_raise() -> None:
    raw = {
        "cpu_usage": "5%",
        "audio_output": "not a dict",
        "video_input": ["x"],
        "video_socket_break": {"socket_break": "true"},
        "audio_socket_break": {"socket_break": True},
    }

    result = normalize_qos_point(raw)

    assert result["cpu"] == {"zoom_avg_pct": None, "zoom_max_pct": None, "system_max_pct": None}
    assert result["streams"] == {}
    assert result["socket_breaks"] == ["audio"]


@pytest.mark.parametrize("cpu_usage", [None, "5%", ["5%"], 5])
def test_normalize_non_dict_cpu_usage_is_empty(cpu_usage: object) -> None:
    result = normalize_qos_point({"cpu_usage": cpu_usage})

    assert result["cpu"] == {"zoom_avg_pct": None, "zoom_max_pct": None, "system_max_pct": None}


def _web_point() -> dict:
    return {
        "audio_input": {"bitrate": "", "latency": "", "jitter": "", "avg_loss": "", "max_loss": ""},
        "audio_output": "",
        "video_output": {"bitrate": "", "latency": "", "jitter": ""},
        "audio_device_to_rwg": {
            "jitter": "16 ms",
            "bitrate": "15 kbps",
            "latency": "61 ms",
            "avg_loss": "0.0%",
            "max_loss": "0.0%",
        },
        "video_device_from_rwg": {
            "jitter": "3 ms",
            "bitrate": "39 kbps",
            "latency": "51 ms",
            "avg_loss": "0.0%",
            "max_loss": "0.0%",
            "frame_rate": "",
            "resolution": "",
        },
    }


def test_normalize_web_client_falls_back_to_rwg() -> None:
    streams = normalize_qos_point(_web_point())["streams"]

    assert streams["audio_input"]["via"] == "rwg"
    assert streams["audio_input"]["latency_ms"] == 61.0
    assert streams["audio_input"]["jitter_ms"] == 16.0
    assert streams["audio_input"]["bitrate_kbps"] == 15.0
    assert streams["video_output"]["via"] == "rwg"
    assert streams["video_output"]["latency_ms"] == 51.0
    assert streams["video_output"]["resolution"] is None
    assert "audio_output" not in streams


def test_normalize_primary_with_values_wins_over_rwg() -> None:
    raw = _web_point()
    raw["audio_input"] = {"latency": "5 ms"}

    stream = normalize_qos_point(raw)["streams"]["audio_input"]

    assert stream["latency_ms"] == 5.0
    assert "via" not in stream


def test_normalize_empty_rwg_keeps_primary() -> None:
    raw = {"audio_input": {"latency": ""}, "audio_device_to_rwg": {"latency": ""}}

    stream = normalize_qos_point(raw)["streams"]["audio_input"]

    assert "via" not in stream
    assert stream["latency_ms"] is None


@pytest.mark.parametrize("rwg", [None, "x", ["a"], 5, {"latency": 5}, {"latency": None}])
def test_normalize_malformed_rwg_never_raises(rwg: object) -> None:
    result = normalize_qos_point({"audio_input": "", "audio_device_to_rwg": rwg, "video_device_from_rwg": rwg})

    assert "via" not in result["streams"].get("audio_input", {})


def test_normalize_rwg_from_real_web_client_point() -> None:
    data = json.loads((FIXTURES / "past_qos.json").read_text(encoding="utf-8"))
    organizer = next(p for p in data["participants"] if p["user_name"] == ORGANIZER)

    streams = normalize_qos_point(organizer["user_qos"][0])["streams"]

    assert streams["audio_input"]["via"] == "rwg"
    assert streams["audio_input"]["latency_ms"] == 68.0
    assert "via" not in streams["audio_output"]
    assert "via" not in streams["video_output"]
