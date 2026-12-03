from __future__ import annotations

import asyncio
import json
import shutil
import subprocess
from pathlib import Path

import httpx
import pytest

from app.documents.models import FileInput, ParseContext
from app.skills.media.adapters.ffmpeg import FfmpegMediaPrepareProvider
from app.tasks.result_store import publish_result, ResultStorageError
from app.skills.media.timeline import read_timeline_page


@pytest.fixture
def tools():
    ffmpeg, ffprobe = shutil.which("ffmpeg"), shutil.which("ffprobe")
    if not ffmpeg or not ffprobe:
        pytest.skip("FFmpeg/FFprobe not installed")
    return ffmpeg, ffprobe


def make_video(root: Path, ffmpeg: str, *, audio: bool = False, subtitles: bool = False) -> Path:
    path = root / "sample.mkv"
    args = [ffmpeg, "-nostdin", "-v", "error", "-y", "-f", "lavfi", "-i", "color=c=black:s=160x90:r=5:d=2"]
    if audio:
        args += ["-f", "lavfi", "-i", "sine=frequency=440:sample_rate=16000:duration=2"]
    if subtitles:
        subtitle = root / "text.srt"
        subtitle.write_text("1\n00:00:00,000 --> 00:00:01,000\n第一条字幕\n\n2\n00:00:00,000 --> 00:00:01,500\n同时出现的字幕\n\n3\n00:00:01,000 --> 00:00:02,000\n最后一条字幕\n", encoding="utf-8")
        args += ["-i", str(subtitle)]
    args += ["-map", "0:v:0"]
    if audio:
        args += ["-map", "1:a:0"]
    if subtitles:
        args += ["-map", f"{2 if audio else 1}:s:0", "-metadata:s:s:0", "language=zho", "-c:s", "srt"]
    args += ["-c:v", "mpeg4", "-threads", "1"]
    if audio:
        args += ["-c:a", "pcm_s16le"]
    args += [str(path)]
    made = subprocess.run(args, capture_output=True, text=True, timeout=15)
    assert made.returncode == 0, made.stderr
    return path


async def wait_task(client, task_id):
    for _ in range(400):
        result = await client.get(f"/api/v1/tasks/{task_id}")
        task = result.json()
        if task["status"] in {"succeeded", "partial", "failed", "cancelled", "interrupted"}:
            return task
        await asyncio.sleep(.02)
    raise AssertionError("video task did not finish")


@pytest.mark.asyncio
async def test_real_subtitle_only_video_upload_timeline_download_and_retry(tmp_path: Path, tools):
    from app import main
    source = make_video(tmp_path, tools[0], subtitles=True)
    created = []
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app), base_url="http://testserver") as client:
        try:
            response = await client.post("/api/v1/tasks/parse", files={"file": (source.name, source.read_bytes(), "video/x-matroska")},
                data={"media_audio_mode": "skip", "media_subtitle_mode": "extract", "subtitle_language": "zho"})
            assert response.status_code == 202, response.text
            task_id = response.json()["task_id"]
            created.append(task_id)
            task = await wait_task(client, task_id)
            assert task["status"] == "succeeded", task
            doc = task["result"]["document"]
            assert doc["document_type"] == "video"
            media = doc["metadata"]["media"]
            assert media["subtitle_available"] is True
            assert media["transcript_available"] is False
            assert media["content_scope"] == "subtitles"
            assert not any(item["filename"].endswith(".wav") for item in task["result"]["artifacts"])
            first = await client.get(f"/api/v1/tasks/{task_id}/timeline?limit=1")
            assert first.status_code == 200, first.text
            first = first.json()
            assert first["segments"][0]["start_ms"] == 0
            assert first["segments"][0]["source"] == "embedded_subtitle"
            cursor = first["next_cursor"]
            second = (await client.get(f"/api/v1/tasks/{task_id}/timeline", params={**cursor, "limit": 1})).json()
            assert second["segments"][0]["start_ms"] == 0
            assert second["segments"][0]["cue_index"] != first["segments"][0]["cue_index"]
            full = await client.get(task["result"]["result_ref"]["document_url"])
            assert "最后一条字幕" in full.text
            retry = await client.post(f"/api/v1/tasks/{task_id}/retry")
            assert retry.status_code == 202
            created.append(retry.json()["task_id"])
            retried = await wait_task(client, created[-1])
            assert retried["status"] == "succeeded"
            assert retried["media_options"] == task["media_options"]
        finally:
            for task_id in created:
                await client.delete(f"/api/v1/tasks/{task_id}")


@pytest.mark.asyncio
async def test_video_default_skips_wav_but_explicit_normalize_preserves_audio(tmp_path: Path, tools):
    source = make_video(tmp_path, tools[0], audio=True)
    provider = FfmpegMediaPrepareProvider(min_free_mb=0)
    for mode in ("auto", "normalize"):
        output = tmp_path / mode
        ctx = ParseContext(file=FileInput(file_id="test", path=str(source)), metadata={
            "media_kind": "video", "output_dir": str(output), "media_audio_mode": mode})
        result = await provider.parse(ctx)
        assert result.status == "success", result.error
        assert (output / "media/audio.normalized.wav").exists() == (mode == "normalize")
        assert result.document.metadata["media"]["transcript_available"] is False


@pytest.mark.asyncio
async def test_nonzero_container_start_preserves_player_relative_subtitle(tmp_path: Path, tools):
    ffmpeg = tools[0]
    source = make_video(tmp_path, ffmpeg, subtitles=True)
    shifted = tmp_path / "shifted.mkv"
    remux = subprocess.run([ffmpeg, "-nostdin", "-v", "error", "-y", "-i", str(source), "-map", "0", "-c", "copy",
        "-output_ts_offset", "10", str(shifted)], capture_output=True, timeout=10)
    assert remux.returncode == 0, remux.stderr
    result = await FfmpegMediaPrepareProvider(min_free_mb=0).parse(ParseContext(
        file=FileInput(file_id="offset", path=str(shifted)), metadata={"media_kind": "video", "output_dir": str(tmp_path / "shifted-out")}))
    assert result.status == "success", result.error
    summary = result.document.metadata["media"]
    assert float(summary["source_start_time"]) >= 10
    assert summary["timeline_time_base"] == "playback_relative"
    assert result.document.blocks[0].metadata["start_ms"] == 0


def test_timeline_integrity_and_original_time_composite_cursor(tmp_path: Path):
    media = tmp_path / "media"
    media.mkdir()
    cues = [{"start_ms": start, "end_ms": start+1000, "text": text, "source": "embedded_subtitle", "stream_index": 2, "cue_index": i}
            for i, (start, text) in enumerate([(0, "A"), (0, "B"), (5000, "C")], 1)]
    path = media / "timeline.jsonl"
    path.write_text("".join(json.dumps(cue) + "\n" for cue in cues))
    publish_result(tmp_path, {"document_type": "video", "metadata": {"media": {"subtitle_available": True}}})
    first = read_timeline_page(tmp_path, limit=1)
    second = read_timeline_page(tmp_path, **first["next_cursor"], limit=1)
    assert second["segments"][0]["text"] == "B"
    third = read_timeline_page(tmp_path, **second["next_cursor"], limit=1)
    assert third["segments"][0]["start_ms"] == 5000
    assert third["next_cursor"] is None
    path.write_text(path.read_text().replace('"C"', '"D"'))
    with pytest.raises(ResultStorageError):
        read_timeline_page(tmp_path)


@pytest.mark.asyncio
async def test_public_media_options_are_validated_and_ignored_for_non_media():
    from app import main
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app), base_url="http://testserver") as client:
        for options in ({"media_audio_mode": "shell"}, {"audio_stream_index": "-1"}, {"subtitle_language": "../../"}):
            response = await client.post("/api/v1/tasks/parse", files={"file": ("test.mp4", b"invalid", "video/mp4")}, data=options)
            assert response.status_code == 422, response.text
        response = await client.post("/api/v1/tasks/parse", files={"file": ("test.txt", b"hello", "text/plain")}, data={"media_audio_mode": "normalize"})
        assert response.status_code == 202
        identity = response.json()["task_id"]
        try:
            task = await wait_task(client, identity)
            assert task["status"] == "succeeded"
            assert task["media_options"] is None
            assert (await client.get(f"/api/v1/tasks/{identity}/timeline")).status_code == 404
        finally:
            await client.delete(f"/api/v1/tasks/{identity}")
