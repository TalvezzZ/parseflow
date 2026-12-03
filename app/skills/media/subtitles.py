"""Bounded SRT cue parsing; overlaps and repeated text at different times survive."""
from __future__ import annotations

import html
import re
from pathlib import Path

from app.skills.media.process import MediaProcessError

TEXT_SUBTITLE_CODECS = {"srt", "subrip", "ass", "ssa", "webvtt", "mov_text", "text", "ttml"}
_TIMING = re.compile(r"^(\d{1,3}):(\d{2}):(\d{2})[,.](\d{3})\s*-->\s*(\d{1,3}):(\d{2}):(\d{2})[,.](\d{3})(?:\s+.*)?$")


def parse_srt(path: Path, stream_index: int, *, max_bytes: int = 8 * 1024 * 1024,
              max_cues: int = 20000) -> list[dict]:
    if path.stat().st_size > max_bytes:
        raise MediaProcessError("media_subtitle_limit", "字幕文本超过大小预算")
    try:
        text = path.read_bytes().decode("utf-8-sig", errors="strict").replace("\r\n", "\n").replace("\r", "\n")
    except UnicodeError as exc:
        raise MediaProcessError("media_subtitle_invalid", "字幕不是有效的 UTF-8 文本") from exc
    cues, seen = [], set()
    for part in re.split(r"\n\s*\n", text.strip()):
        if not part.strip():
            continue
        lines = part.strip().splitlines()
        timing_index = 1 if lines[0].strip().isdigit() else 0
        if timing_index >= len(lines):
            raise MediaProcessError("media_subtitle_invalid", "字幕缺少时间轴")
        match = _TIMING.match(lines[timing_index].strip())
        if not match:
            raise MediaProcessError("media_subtitle_invalid", "字幕时间轴格式无效")
        values = list(map(int, match.groups()))
        if any(values[index] >= 60 for index in (1, 2, 5, 6)):
            raise MediaProcessError("media_subtitle_invalid", "字幕时间轴超出范围")
        start = ((values[0] * 60 + values[1]) * 60 + values[2]) * 1000 + values[3]
        end = ((values[4] * 60 + values[5]) * 60 + values[6]) * 1000 + values[7]
        if end < start:
            raise MediaProcessError("media_subtitle_invalid", "字幕结束时间早于开始时间")
        plain = html.unescape(re.sub(r"<[^>]*>", "", "\n".join(lines[timing_index + 1:])))
        if len(plain.encode("utf-8")) > 64 * 1024:
            raise MediaProcessError("media_subtitle_limit", "单条字幕文本超过64KB预算")
        key = (start, end, plain)
        if key in seen:
            continue
        if len(cues) >= max_cues:
            raise MediaProcessError("media_subtitle_limit", "字幕条目超过20000条预算")
        seen.add(key)
        cues.append({"start_ms": start, "end_ms": end, "text": plain,
                     "source": "embedded_subtitle", "stream_index": stream_index, "cue_index": len(cues) + 1})
    return cues
