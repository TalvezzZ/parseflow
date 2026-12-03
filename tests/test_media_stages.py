from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from app.documents.models import ParseContext, FileInput
from app.skills.media.adapters.ffmpeg import FfmpegMediaPrepareProvider
from app.skills.media.process import MediaProcessError
from app.skills.media.subtitles import parse_srt


def context(source, output, **metadata):
    return ParseContext(file=FileInput(file_id="media-test", path=str(source)),
        metadata={"media_kind": "video", "output_dir": str(output), **metadata})


def test_srt_retains_overlaps_repeats_and_cleans_markup(tmp_path):
    path = tmp_path / "test.srt"
    path.write_text("1\n00:00:00,000 --> 00:00:02,000\n<b>same</b> &amp; text\n\n2\n00:00:01,000 --> 00:00:03,000\nsame &amp; text\n\n3\n00:00:00,000 --> 00:00:02,000\n<b>same</b> &amp; text\n", encoding="utf-8")
    cues = parse_srt(path, 4)
    assert len(cues) == 2
    assert cues[0]["text"] == "same & text"
    assert cues[1]["start_ms"] == 1000
    assert all(cue["source"] == "embedded_subtitle" for cue in cues)
    with pytest.raises(MediaProcessError):
        parse_srt(path, 4, max_cues=1)


@pytest.fixture
def fake_media(tmp_path, monkeypatch):
    import app.skills.media.adapters.ffmpeg as module
    source = tmp_path / "source.mp4"
    source.write_bytes(b"video")
    probe = {"format": {"duration": "2", "format_name": "matroska"}, "streams": [
        {"index": 0, "codec_type": "video", "width": 320, "height": 240, "avg_frame_rate": "25/1"}]}
    calls = []
    monkeypatch.setattr(module.shutil, "which", lambda command: command)
    async def run(command, **kwargs):
        calls.append(command)
        if command[0] == "ffprobe":
            return json.dumps(probe).encode()
        output = Path(command[-1])
        if output.suffix == ".srt":
            output.write_text("1\n00:00:00,000 --> 00:00:01,000\n字幕内容\n", encoding="utf-8")
        else:
            output.write_bytes(b"WAV")
        return b""
    monkeypatch.setattr(module, "run_media_process", run)
    return source, probe, calls


@pytest.mark.asyncio
async def test_video_without_audio_returns_metadata_and_auto_skips_wav(tmp_path, fake_media):
    source, probe, calls = fake_media
    result = await FfmpegMediaPrepareProvider(min_free_mb=0).parse(context(source, tmp_path / "out"))
    assert result.status == "success", result.error
    assert len(calls) == 1
    media = result.data["media"]
    assert media["transcript_available"] is False
    assert media["subtitle_available"] is False
    assert media["video_streams"][0]["width"] == 320
    assert result.document.document_type == "video"
    assert {stage["name"] for stage in media["stages"]} == {"probe", "audio", "subtitles"}
    assert not list((tmp_path / "out").rglob("*.wav"))


@pytest.mark.asyncio
async def test_subtitle_only_video_generates_timeline_without_wav(tmp_path, fake_media):
    source, probe, calls = fake_media
    probe["streams"].append({"index": 1, "codec_type": "subtitle", "codec_name": "subrip"})
    result = await FfmpegMediaPrepareProvider(min_free_mb=0).parse(context(source, tmp_path / "out"))
    assert result.status == "success", result.error
    assert len(calls) == 2
    assert result.document.blocks[0].metadata["start_ms"] == 0
    assert result.document.blocks[0].text == "字幕内容"
    assert result.data["media"]["subtitle_available"]
    assert result.data["media"]["timeline_file"] == "media/timeline.jsonl"
    timeline = [json.loads(line) for line in (tmp_path / "out/media/timeline.jsonl").read_text().splitlines()]
    assert timeline[0]["text"] == "字幕内容"
    assert timeline[0]["cue_index"] == 1
    assert not list((tmp_path / "out").rglob("*.wav"))


@pytest.mark.asyncio
async def test_audio_auto_normalizes_and_requested_budget_keeps_metadata(tmp_path, fake_media):
    source, probe, calls = fake_media
    probe["streams"].append({"index": 2, "codec_type": "audio", "codec_name": "aac"})
    result = await FfmpegMediaPrepareProvider(min_free_mb=0).parse(context(source, tmp_path / "out", media_kind="audio"))
    assert result.status == "success", result.error
    assert result.data["media"]["artifacts"][0]["kind"] == "normalized_audio"
    result = await FfmpegMediaPrepareProvider(min_free_mb=0, max_output_size_mb=0).parse(context(source, tmp_path / "limited", media_audio_mode="normalize"))
    assert result.status == "failed"  # zero budget cannot publish even stage metadata


@pytest.mark.asyncio
async def test_normalization_estimate_and_output_fs_are_bounded(tmp_path, fake_media):
    source, probe, calls = fake_media
    probe["streams"].append({"index": 1, "codec_type": "audio", "codec_name": "aac"})
    probe["format"]["duration"] = "100"
    result = await FfmpegMediaPrepareProvider(min_free_mb=0, max_output_size_mb=1).parse(
        context(source, tmp_path / "limited", media_audio_mode="normalize"))
    assert result.status == "partial", result.error
    assert result.document is not None
    assert len(calls) == 1  # Reject WAV expansion before launching FFmpeg.
    assert result.data["media"]["stages"][-1]["reason"] == "media_output_limit"
    probe["format"]["duration"] = "2"
    result = await FfmpegMediaPrepareProvider(min_free_mb=0, max_output_size_mb=1).parse(
        context(source, tmp_path / "fits", media_audio_mode="normalize"))
    assert result.status == "success", result.error
    command = calls[-1]
    assert int(command[command.index("-fs") + 1]) <= 1024 * 1024
    assert command[command.index("-threads") + 1] == "2"


def test_single_subtitle_cue_budget(tmp_path):
    path = tmp_path / "large.srt"
    path.write_text("1\n00:00:00,000 --> 00:00:01,000\n" + "x" * (65536 + 1))
    with pytest.raises(MediaProcessError, match="64KB"):
        parse_srt(path, 1)


@pytest.mark.asyncio
async def test_near_fs_audio_limit_is_not_published_as_complete(tmp_path, fake_media, monkeypatch):
    import app.skills.media.adapters.ffmpeg as module
    source, probe, _ = fake_media
    probe["streams"].append({"index": 1, "codec_type": "audio", "codec_name": "aac"})
    original = module.run_media_process
    async def run(command, **kwargs):
        if command[0] == "ffprobe":
            return await original(command, **kwargs)
        limit = int(command[command.index("-fs") + 1])
        Path(command[-1]).write_bytes(b"x" * (limit - 1024))
        return b""
    monkeypatch.setattr(module, "run_media_process", run)
    result = await FfmpegMediaPrepareProvider(min_free_mb=0, max_output_size_mb=1).parse(
        context(source, tmp_path / "out", media_audio_mode="normalize"))
    assert result.status == "partial"
    assert not list((tmp_path / "out").rglob("*.wav"))
    assert result.data["media"]["stages"][-1]["reason"] == "media_output_limit"


@pytest.mark.asyncio
async def test_bitmap_and_explicit_invalid_track(tmp_path, fake_media):
    source, probe, calls = fake_media
    probe["streams"].append({"index": 3, "codec_type": "subtitle", "codec_name": "hdmv_pgs_subtitle"})
    provider = FfmpegMediaPrepareProvider(min_free_mb=0)
    result = await provider.parse(context(source, tmp_path / "bitmap"))
    assert result.status == "success"
    assert "bitmap_subtitle_unsupported" in str(result.data["media"]["stages"])
    result = await provider.parse(context(source, tmp_path / "requested", media_subtitle_mode="extract"))
    assert result.status == "partial"
    result = await provider.parse(context(source, tmp_path / "invalid", subtitle_stream_index=999))
    assert result.status == "failed" and result.error.code == "invalid_media_track"
    assert not list((tmp_path / "invalid").glob(".media-*"))


@pytest.mark.asyncio
@pytest.mark.parametrize("duration", [None, "NaN", "inf", "-1", "invalid"])
async def test_unknown_duration_rejected(tmp_path, fake_media, duration):
    source, probe, _ = fake_media
    probe["format"]["duration"] = duration
    result = await FfmpegMediaPrepareProvider(min_free_mb=0).parse(context(source, tmp_path / "out"))
    assert result.status == "failed" and result.error.code == "media_duration_unknown"
    assert not (tmp_path / "out" / "media").exists()


@pytest.mark.asyncio
async def test_explicit_subtitle_language_missing_is_partial(tmp_path, fake_media):
    source, probe, calls = fake_media
    probe["streams"].append({"index": 1, "codec_type": "subtitle", "codec_name": "subrip", "tags": {"language": "eng"}})
    result = await FfmpegMediaPrepareProvider(min_free_mb=0).parse(context(source, tmp_path / "language", subtitle_language="fra"))
    assert result.status == "partial"
    assert result.data["media"]["stages"][1]["reason"] == "requested_subtitle_unavailable"
    assert len(calls) == 1


def test_subtitle_selection_prefers_text_language_and_nonforced():
    streams = [
        {"index": 0, "codec_name": "subrip", "tags": {"language": "eng"}, "disposition": {"forced": 1, "default": 1}},
        {"index": 1, "codec_name": "subrip", "tags": {"language": "zho"}},
        {"index": 2, "codec_name": "hdmv_pgs_subtitle", "disposition": {"default": 1}},
    ]
    assert FfmpegMediaPrepareProvider._subtitle_track(streams, language="zho")["index"] == 1
    assert FfmpegMediaPrepareProvider._subtitle_track(streams)["index"] == 1


@pytest.mark.asyncio
async def test_real_video_no_audio_subtitle_fixture(tmp_path):
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg or not shutil.which("ffprobe"):
        pytest.skip("ffmpeg unavailable")
    subtitle = tmp_path / "input.srt"
    subtitle.write_text("1\n00:00:00,000 --> 00:00:00,800\n真实字幕\n", encoding="utf-8")
    source = tmp_path / "video.mkv"
    created = subprocess.run([ffmpeg, "-v", "error", "-y", "-f", "lavfi", "-i", "color=c=black:s=160x120:d=1",
        "-i", str(subtitle), "-c:v", "mpeg4", "-c:s", "srt", str(source)], capture_output=True, timeout=10)
    assert created.returncode == 0, created.stderr
    result = await FfmpegMediaPrepareProvider(min_free_mb=0).parse(context(source, tmp_path / "out"))
    assert result.status == "success", result.error
    assert result.document.blocks[0].text == "真实字幕"
    assert result.data["media"]["selected_audio_stream_index"] is None
    assert (tmp_path / "out/media/subtitle-1.srt").is_file()
