"""Bounded subtitle timeline reads in the original media time base."""
from __future__ import annotations

import json
from pathlib import Path

from app.tasks.result_store import ResultStorageError, ResultPageTooLarge, resolve_result_resource


MAX_TIMELINE_BYTES = 8 * 1024 * 1024
MAX_CUES = 20000


def _segment(value: dict) -> dict:
    if not isinstance(value, dict):
        raise ResultStorageError("字幕片段结构损坏")
    start, end, index = value.get("start_ms"), value.get("end_ms"), value.get("cue_index")
    if not all(isinstance(item, int) and not isinstance(item, bool) for item in (start, end, index)) or start < 0 or end < start or index < 0:
        raise ResultStorageError("字幕时间轴无效")
    text = value.get("text")
    if not isinstance(text, str) or value.get("source") != "embedded_subtitle":
        raise ResultStorageError("字幕来源或文本无效")
    return {key: value[key] for key in ("start_ms", "end_ms", "text", "source", "stream_index", "cue_index") if key in value}


def read_timeline_page(workspace: Path, *, after_ms: int = 0, after_index: int = -1,
                       limit: int = 100, max_bytes: int = 1024 * 1024) -> dict:
    if not 0 <= after_ms <= 2**53 - 1 or not -1 <= after_index <= 2**31 - 1 or not 1 <= limit <= 200:
        raise ResultStorageError("无效的时间轴分页参数")
    path = resolve_result_resource(workspace, "media/timeline.jsonl")
    if path.stat().st_size > MAX_TIMELINE_BYTES:
        raise ResultStorageError("字幕时间轴超过读取预算")
    segments, used, previous, count = [], 0, None, 0
    try:
        with path.open("rb") as source:
            while line := source.readline(128 * 1024 + 1):
                if len(line) > 128 * 1024:
                    raise ResultStorageError("字幕片段超过读取预算")
                count += 1
                if count > MAX_CUES:
                    raise ResultStorageError("字幕片段数量超过读取预算")
                value = _segment(json.loads(line))
                key = (value["start_ms"], value["cue_index"])
                if previous is not None and key <= previous:
                    raise ResultStorageError("字幕时间轴顺序损坏")
                previous = key
                if key <= (after_ms, after_index):
                    continue
                size = len(line)
                if len(segments) >= limit or used + size > max_bytes:
                    if not segments:
                        raise ResultPageTooLarge("字幕片段超过预览预算，请下载完整时间轴")
                    last = segments[-1]
                    return {"segments": segments, "next_cursor": {"after_ms": last["start_ms"], "after_index": last["cue_index"]}}
                segments.append(value)
                used += size
    except (json.JSONDecodeError, UnicodeError) as exc:
        raise ResultStorageError("字幕时间轴损坏") from exc
    return {"segments": segments, "next_cursor": None}
