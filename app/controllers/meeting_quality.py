import re
from typing import Any


STREAM_NAMES = ("audio_input", "audio_output", "video_input", "video_output", "as_input", "as_output")
VIDEO_STREAM_NAMES = frozenset({"video_input", "video_output", "as_input", "as_output"})
CPU_SOURCE_KEYS = {
    "zoom_avg_pct": "zoom_avg_cpu_usage",
    "zoom_max_pct": "zoom_max_cpu_usage",
    "system_max_pct": "system_max_cpu_usage",
}
RWG_SOURCE_KEYS = {"_input": "_device_to_rwg", "_output": "_device_from_rwg"}
SOCKET_BREAK_SUFFIX = "_socket_break"
MS = "ms"
PERCENT = "%"
KBPS = "kbps"
FPS = "fps"
_QUANTITY_RE = re.compile(r"^(-?\d+(?:\.\d+)?)\s*([a-zA-Z%]*)$")


def parse_quantity(value: object, *, unit: str) -> float | None:
    if not isinstance(value, str):
        return None
    match = _QUANTITY_RE.match(value.strip())
    if not match or match.group(2).lower() != unit.lower():
        return None
    return float(match.group(1))


def normalize_qos_point(raw: dict) -> dict:
    streams = {}
    for name in STREAM_NAMES:
        stream = _resolve_stream(name, raw)
        if stream is not None:
            streams[name] = stream
    cpu_usage = raw.get("cpu_usage")
    cpu_values = cpu_usage if isinstance(cpu_usage, dict) else {}
    cpu = {target: parse_quantity(cpu_values.get(source), unit=PERCENT) for target, source in CPU_SOURCE_KEYS.items()}
    socket_breaks = [
        key.removesuffix(SOCKET_BREAK_SUFFIX)
        for key, value in raw.items()
        if key.endswith(SOCKET_BREAK_SUFFIX) and isinstance(value, dict) and value.get("socket_break") is True
    ]
    return {"streams": streams, "cpu": cpu, "socket_breaks": socket_breaks}


def _resolve_stream(name: str, raw: dict) -> dict[str, Any] | None:
    primary = _normalize_stream(name, raw[name]) if isinstance(raw.get(name), dict) else None
    if primary is not None and _has_numbers(primary):
        return primary
    base, _, direction = name.rpartition("_")
    rwg_raw = raw.get(f"{base}{RWG_SOURCE_KEYS[f'_{direction}']}")
    if not isinstance(rwg_raw, dict):
        return primary
    rwg = _normalize_stream(name, rwg_raw)
    if not any(value is not None for value in rwg.values()):
        return primary
    # Web client reports quality towards the Zoom web gateway instead of the usual keys.
    return {**rwg, "via": "rwg"}


def _has_numbers(stream: dict[str, Any]) -> bool:
    return any(isinstance(value, float) for value in stream.values())


def _normalize_stream(name: str, raw: dict) -> dict[str, Any]:
    stream: dict[str, Any] = {
        "bitrate_kbps": parse_quantity(raw.get("bitrate"), unit=KBPS),
        "latency_ms": parse_quantity(raw.get("latency"), unit=MS),
        "jitter_ms": parse_quantity(raw.get("jitter"), unit=MS),
        "avg_loss_pct": parse_quantity(raw.get("avg_loss"), unit=PERCENT),
        "max_loss_pct": parse_quantity(raw.get("max_loss"), unit=PERCENT),
    }
    if name in VIDEO_STREAM_NAMES:
        stream["resolution"] = _parse_text(raw.get("resolution"))
        stream["fps"] = parse_quantity(raw.get("frame_rate"), unit=FPS)
    return stream


def _parse_text(value: object) -> str | None:
    text = value.strip() if isinstance(value, str) else ""
    if text in ("", "-"):
        return None
    return text
