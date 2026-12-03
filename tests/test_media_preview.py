from __future__ import annotations

import json

from app.tasks.result_store import bounded_preview


def test_large_media_track_metadata_does_not_remove_timeline_identity():
    summary = {"audio_streams": [{"title": "长音轨" * 1000, "index": index} for index in range(100)],
        "media_type": "video", "duration_ms": 2000, "subtitle_available": True,
        "transcript_available": False, "asr_status": "not_requested", "subtitle_count": 2,
        "content_scope": "subtitles", "timeline_file": "media/timeline.jsonl",
        "stages": [{"name": "probe", "status": "success"}, {"name": "subtitles", "status": "success"},
                   {"name": "audio", "status": "skipped", "reason": "not_requested"}]}
    preview, shortened = bounded_preview({"document_type": "video", "metadata": {"media": summary}}, max_bytes=16384)
    assert shortened
    media = preview["metadata"]["media"]
    assert media["subtitle_available"] is True
    assert media["timeline_file"] == "media/timeline.jsonl"
    assert media["content_scope"] == "subtitles"
    assert media["transcript_available"] is False
    assert len(json.dumps(preview).encode()) <= 16384
