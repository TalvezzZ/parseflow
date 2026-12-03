from __future__ import annotations

import json
import math
import os
import shutil
import tempfile
import time
from pathlib import Path
from typing import Any

from app.documents.models import DocumentBlock, DocumentResult, ParseContext, ProviderError
from app.skills.media.process import MediaProcessError, check_limits, run_media_process
from app.skills.media.subtitles import TEXT_SUBTITLE_CODECS, parse_srt
from app.skills.providers import Provider, ProviderManifest, ProviderResult


class FfmpegMediaPrepareProvider(Provider):
    """Independent metadata/subtitle/audio stages; no ASR or visual inference."""
    manifest = ProviderManifest(name="media.prepare.ffmpeg", version="0.6.0", kind="media_preprocessor",
        modes=["prepare"], capabilities=["media_probe", "audio_normalization", "video_audio_extraction",
                                         "subtitle_export", "subtitle_timeline", "cancellable_stages"])

    def __init__(self, ffmpeg_command: str = "ffmpeg", ffprobe_command: str = "ffprobe",
                 timeout_seconds: int = 300, max_duration_seconds: int = 14400,
                 max_file_size_mb: int = 2048, max_output_size_mb: int = 512,
                 min_free_mb: int = 128, num_threads: int = 2) -> None:
        self.ffmpeg_command, self.ffprobe_command = ffmpeg_command, ffprobe_command
        self.timeout_seconds, self.max_duration_seconds = timeout_seconds, max_duration_seconds
        self.max_file_size_mb, self.max_output_size_mb = max_file_size_mb, max_output_size_mb
        self.min_free_mb, self.num_threads = min_free_mb, max(1, num_threads)

    async def parse(self, context: ParseContext) -> ProviderResult:
        source = Path(context.file.path)
        kind = str(context.metadata.get("media_kind", ""))
        started = time.monotonic()
        stages: list[dict] = []
        staging: Path | None = None
        try:
            if kind not in {"audio", "video"}:
                raise MediaProcessError("unsupported_media_kind", "不支持的媒体类型")
            if source.stat().st_size > self.max_file_size_mb * 1024 * 1024:
                raise MediaProcessError("media_file_too_large", "媒体文件超过大小预算")
            audio_mode = context.metadata.get("media_audio_mode", "auto")
            subtitle_mode = context.metadata.get("media_subtitle_mode", "auto")
            if audio_mode not in {"auto", "skip", "normalize"} or subtitle_mode not in {"auto", "skip", "extract"}:
                raise MediaProcessError("invalid_media_options", "不支持的媒体处理模式")
            if audio_mode == "skip" and context.metadata.get("audio_stream_index") is not None:
                raise MediaProcessError("invalid_media_options", "跳过音轨时不能指定音轨")
            if subtitle_mode == "skip" and context.metadata.get("subtitle_stream_index") is not None:
                raise MediaProcessError("invalid_media_options", "跳过字幕时不能指定字幕轨")
            ffprobe, ffmpeg = shutil.which(self.ffprobe_command), shutil.which(self.ffmpeg_command)
            if not ffprobe:
                raise MediaProcessError("provider_unavailable", "未找到 FFprobe")
            timeout = float(context.metadata.get("timeout_seconds", self.timeout_seconds))
            if not math.isfinite(timeout) or timeout <= 0:
                raise MediaProcessError("invalid_media_options", "无效的媒体处理超时")
            deadline = started + timeout
            max_bytes = self.max_output_size_mb * 1024 * 1024
            output_dir = self._output_dir(context)
            output_dir.mkdir(parents=True, exist_ok=True)
            staging = Path(tempfile.mkdtemp(prefix=".media-", dir=output_dir))
            cancel_value = context.metadata.get("task_cancel_path") or context.metadata.get("excel_cancel_path")
            cancel_path = Path(str(cancel_value)) if cancel_value else None
            options = dict(root=staging, deadline=deadline, max_bytes=max_bytes,
                           min_free_bytes=self.min_free_mb * 1024 * 1024, cancel_path=cancel_path)
            raw = await run_media_process([ffprobe, "-v", "error", "-show_format", "-show_streams", "-of", "json", str(source)], **options)
            probe = json.loads(raw)
            if not isinstance(probe, dict) or not isinstance(probe.get("streams"), list) or len(probe["streams"]) > 256:
                raise MediaProcessError("media_probe_failed", "媒体探测结果无效或轨道过多")
            duration = self._duration(probe)
            if duration is None:
                raise MediaProcessError("media_duration_unknown", "媒体时长缺失、非有限或无效，无法验证资源预算")
            if duration > self.max_duration_seconds:
                raise MediaProcessError("media_duration_exceeded", f"媒体时长超过 {self.max_duration_seconds} 秒限制")
            stages.append({"name": "probe", "status": "success"})
            audio_streams = [stream for stream in probe["streams"] if stream.get("codec_type") == "audio"]
            subtitle_streams = [stream for stream in probe["streams"] if stream.get("codec_type") == "subtitle"]
            video_streams = [stream for stream in probe["streams"] if stream.get("codec_type") == "video"]
            requested_audio = context.metadata.get("audio_stream_index")
            requested_subtitle = context.metadata.get("subtitle_stream_index")
            # Invalid explicit selection is never silently replaced by another track.
            selected_audio = self._select_stream(audio_streams, requested_audio) if audio_streams or requested_audio is not None else None
            selected_subtitle = self._subtitle_track(subtitle_streams, requested_subtitle,
                context.metadata.get("subtitle_language")) if subtitle_mode != "skip" else None
            if kind == "audio" and selected_audio is None:
                raise MediaProcessError("no_audio_stream", "音频文件不包含可读取的音轨")
            warnings = ["尚未执行 ASR，结果不包含语音转写文本。"]
            artifacts, cues = [], []
            partial = False
            effective_audio = "normalize" if audio_mode == "auto" and kind == "audio" else "skip" if audio_mode == "auto" else audio_mode
            subtitle_requested = subtitle_mode == "extract" or requested_subtitle is not None or bool(context.metadata.get("subtitle_language"))
            if subtitle_mode == "skip":
                stages.append({"name": "subtitles", "status": "skipped", "reason": "not_requested"})
            elif selected_subtitle is None:
                partial = subtitle_requested
                reason = "requested_subtitle_unavailable" if subtitle_requested else "no_text_subtitle"
                stages.append({"name": "subtitles", "status": "failed" if subtitle_requested else "skipped", "reason": reason})
                if subtitle_requested:
                    warnings.append("未找到符合条件的文本字幕轨")
            elif selected_subtitle.get("codec_name") not in TEXT_SUBTITLE_CODECS:
                partial = subtitle_requested
                stages.append({"name": "subtitles", "status": "failed" if subtitle_requested else "skipped", "reason": "bitmap_subtitle_unsupported"})
                warnings.append("字幕轨为图片或不支持的编码，本阶段未执行字幕 OCR")
            else:
                path = staging / f"subtitle-{selected_subtitle['index']}.srt"
                try:
                    if not ffmpeg:
                        raise MediaProcessError("provider_unavailable", "未找到 FFmpeg")
                    await run_media_process([ffmpeg, "-nostdin", "-v", "error", "-y", "-threads", str(self.num_threads),
                        "-i", str(source), "-filter_threads", str(self.num_threads), "-map", f"0:{selected_subtitle['index']}", "-t", str(self.max_duration_seconds),
                        "-c:s", "srt", "-fs", str(min(max_bytes, 8 * 1024 * 1024)), str(path)], **options)
                    if not path.is_file():
                        raise MediaProcessError("media_subtitle_missing", "未生成字幕文件")
                    if path.stat().st_size >= min(max_bytes, 8 * 1024 * 1024):
                        raise MediaProcessError("media_subtitle_limit", "字幕导出达到大小上限，不能视为完整结果")
                    cues = parse_srt(path, int(selected_subtitle["index"]), max_bytes=min(max_bytes, 8 * 1024 * 1024))
                    if not cues:
                        raise MediaProcessError("media_subtitle_empty", "字幕轨没有可提取内容")
                    artifacts.append(self._artifact(path, "subtitle"))
                    stages.append({"name": "subtitles", "status": "success", "cue_count": len(cues)})
                except MediaProcessError as exc:
                    if exc.code in {"task_cancelled", "media_processing_timeout", "media_disk_space", "media_output_limit"}:
                        raise
                    path.unlink(missing_ok=True)
                    partial = True
                    stages.append({"name": "subtitles", "status": "failed", "reason": exc.code})
                    warnings.append(str(exc))
            if effective_audio == "skip":
                stages.append({"name": "audio", "status": "skipped", "reason": "not_requested"})
            elif selected_audio is None:
                stages.append({"name": "audio", "status": "failed", "reason": "no_audio_stream"})
                warnings.append("请求标准音频但视频不包含音轨")
                partial = True
            else:
                path = staging / "audio.normalized.wav"
                try:
                    if not ffmpeg:
                        raise MediaProcessError("provider_unavailable", "未找到 FFmpeg")
                    occupied = sum(item.stat().st_size for item in staging.iterdir() if item.is_file())
                    remaining = max_bytes - occupied
                    if duration * 32000 + 4096 > remaining:
                        raise MediaProcessError("media_output_limit", "预计标准音频超过输出预算")
                    await run_media_process([ffmpeg, "-nostdin", "-v", "error", "-y", "-threads", str(self.num_threads),
                        "-i", str(source), "-filter_threads", str(self.num_threads), "-map", f"0:{selected_audio['index']}", "-vn", "-ac", "1", "-ar", "16000",
                        "-c:a", "pcm_s16le", "-threads", str(self.num_threads), "-t", str(self.max_duration_seconds),
                        "-fs", str(remaining), str(path)], **options)
                    if not path.is_file() or path.stat().st_size >= remaining - 4096:
                        raise MediaProcessError("media_output_limit", "标准音频达到输出预算，不能视为完整结果")
                    artifacts.append(self._artifact(path, "normalized_audio"))
                    stages.append({"name": "audio", "status": "success"})
                except MediaProcessError as exc:
                    if exc.code in {"task_cancelled", "media_processing_timeout", "media_disk_space"}:
                        raise
                    path.unlink(missing_ok=True)
                    partial = True
                    stages.append({"name": "audio", "status": "failed", "reason": exc.code})
                    warnings.append(str(exc))
            check_limits(**options)
            if cues:
                timeline = staging / "timeline.jsonl"
                timeline_bytes = 0
                with timeline.open("wb") as handle:
                    for cue in sorted(cues, key=lambda item: (item["start_ms"], item["cue_index"])):
                        line = (json.dumps(cue, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
                        if len(line) > 128 * 1024:
                            raise MediaProcessError("media_subtitle_limit", "单条结构化字幕超过128KB预算")
                        timeline_bytes += len(line)
                        if timeline_bytes > 8 * 1024 * 1024:
                            raise MediaProcessError("media_subtitle_limit", "结构化字幕时间轴超过8MB预算")
                        handle.write(line)
                artifacts.append(self._artifact(timeline, "subtitle_timeline"))
                check_limits(**options)
            destination = output_dir / "media"
            if destination.exists():
                raise MediaProcessError("output_exists", "媒体结果目录已存在，不覆盖原有结果")
            # Single atomic directory publication; metadata-only tasks also have a bounded marker.
            (staging / "stages.json").write_text(json.dumps(stages, ensure_ascii=False), encoding="utf-8")
            check_limits(**options)
            os.replace(staging, destination)
            staging = None
            for artifact in artifacts:
                artifact["path"] = str(destination / artifact["filename"])
                artifact["relative_path"] = f"media/{artifact['filename']}"
            subtitle_available = bool(cues)
            summary = {"media_type": kind, "duration_ms": round(duration * 1000),
                "format": str((probe.get("format") or {}).get("format_name") or "")[:256],
                "audio_streams": [self._stream_summary(stream) for stream in audio_streams],
                "subtitle_streams": [self._stream_summary(stream) for stream in subtitle_streams],
                "video_streams": [self._video_summary(stream) for stream in video_streams],
                "selected_audio_stream_index": selected_audio["index"] if selected_audio else None,
                "selected_subtitle_stream_index": selected_subtitle["index"] if selected_subtitle else None,
                "audio_mode": effective_audio, "subtitle_mode": subtitle_mode, "stages": stages,
                "artifacts": artifacts, "transcript_available": False, "asr_status": "not_requested",
                "subtitle_available": subtitle_available, "subtitle_cue_count": len(cues), "subtitle_count": len(cues),
                "content_scope": ("subtitles_and_audio" if cues and any(item["kind"] == "normalized_audio" for item in artifacts)
                    else "subtitles" if cues else "audio_preparation" if any(item["kind"] == "normalized_audio" for item in artifacts)
                    else "metadata_only"),
                "estimated_audio_bytes": math.ceil(duration * 32000) + 4096 if effective_audio == "normalize" else 0,
                "output_size_bytes": sum(path.stat().st_size for path in destination.iterdir() if path.is_file()),

                "timeline_source": "embedded_subtitle" if cues else None,
                "timeline_time_base": "playback_relative",
                "source_start_time": str((probe.get("format") or {}).get("start_time") or "0")[:64],
                "duration_basis": "ffprobe_format_duration",
                "timeline_file": "media/timeline.jsonl" if cues else None,
                "timeline_schema_version": 1 if cues else None,
                "coverage": {"start_ms": min(cue["start_ms"] for cue in cues), "end_ms": max(cue["end_ms"] for cue in cues),
                             "kind": "subtitle_extent", "full_audio_transcript": False} if cues else None}
            blocks = [DocumentBlock(kind="text", text=cue["text"], metadata={key: value for key, value in cue.items() if key != "text"}) for cue in cues]
            document = DocumentResult(document_id=context.file.file_id, source_file=context.file, document_type=kind,
                blocks=blocks, metadata={"media": summary}, extensions={"media": {"stages": stages}},
                representations={"plain_text": "\n".join(cue["text"] for cue in cues),
                                 "markdown": "\n\n".join(f"[{cue['start_ms']/1000:.3f}–{cue['end_ms']/1000:.3f}] {cue['text']}" for cue in cues)},
                parser={"name": self.manifest.name, "version": self.manifest.version}, warnings=warnings,
                quality={"duration_ms": summary["duration_ms"], "subtitle_cues": len(cues), "truncated": 0})
            return ProviderResult(status="partial" if partial else "success", provider_name=self.manifest.name,
                document=document, data={"media": summary}, warnings=warnings,
                metrics={"duration_ms": summary["duration_ms"], "processing_duration_ms": int((time.monotonic()-started)*1000),
                         "artifact_count": len(artifacts), "subtitle_cues": len(cues)})
        except MediaProcessError as exc:
            return self._failed(exc.code, str(exc), stages)
        except (ValueError, TypeError, OSError, KeyError) as exc:
            return self._failed("media_processing_failed", str(exc)[:4096], stages)
        finally:
            if staging is not None:
                parent = staging.parent.resolve()
                if staging.resolve().parent == parent and staging.name.startswith(".media-"):
                    shutil.rmtree(staging, ignore_errors=True)

    @staticmethod
    def _duration(probe: dict[str, Any]) -> float | None:
        try:
            duration = float((probe.get("format") or {}).get("duration"))
            return duration if math.isfinite(duration) and duration > 0 else None
        except (ValueError, TypeError):
            return None

    @staticmethod
    def _select_stream(streams: list[dict[str, Any]], requested_index: Any) -> dict[str, Any]:
        if requested_index is not None:
            try:
                requested = int(requested_index)
            except (TypeError, ValueError) as exc:
                raise MediaProcessError("invalid_media_track", "指定轨道索引无效") from exc
            for stream in streams:
                if stream.get("index") == requested:
                    return stream
            raise MediaProcessError("invalid_media_track", f"未找到指定轨道: {requested}")
        if not streams:
            raise MediaProcessError("no_audio_stream", "不存在可用音轨")
        return next((stream for stream in streams if stream.get("disposition", {}).get("default") == 1), streams[0])

    @classmethod
    def _subtitle_track(cls, streams, requested_index=None, language=None):
        if requested_index is not None:
            return cls._select_stream(streams, requested_index)
        candidates = [stream for stream in streams if stream.get("codec_name") in TEXT_SUBTITLE_CODECS]
        if language:
            candidates = [stream for stream in candidates if str(stream.get("tags", {}).get("language", "")).lower() == str(language).lower()]
        if not candidates:
            # Preserve bitmap reason rather than reporting an absent subtitle.
            return streams[0] if streams and not language else None
        return min(candidates, key=lambda stream: (bool(stream.get("disposition", {}).get("forced")),
            not bool(stream.get("disposition", {}).get("default"))))

    @classmethod
    def _select_subtitle(cls, streams, requested_index=None):
        return cls._subtitle_track(streams, requested_index)

    @staticmethod
    def _stream_summary(stream):
        tags = stream.get("tags") or {}
        return {"index": stream.get("index"), "codec": str(stream.get("codec_name") or "")[:64],
            "language": str(tags.get("language") or "")[:64], "title": str(tags.get("title") or "")[:256],
            "channels": stream.get("channels"), "sample_rate": stream.get("sample_rate"),
            "disposition": {key: int(bool((stream.get("disposition") or {}).get(key))) for key in ("default", "forced")}}

    @classmethod
    def _video_summary(cls, stream):
        item = cls._stream_summary(stream)
        item.update(width=stream.get("width"), height=stream.get("height"), fps=stream.get("avg_frame_rate"),
                    rotation=(stream.get("tags") or {}).get("rotate"))
        for side in stream.get("side_data_list") or []:
            if "rotation" in side:
                item["rotation"] = side["rotation"]
        return item

    @staticmethod
    def _artifact(path: Path, kind: str):
        return {"kind": kind, "path": str(path), "filename": path.name, "size_bytes": path.stat().st_size}

    @staticmethod
    def _output_dir(context):
        value = context.metadata.get("output_dir") or context.metadata.get("artifact_dir")
        return Path(str(value)) if value else Path(tempfile.mkdtemp(prefix="parse-agent-media-"))

    def _failed(self, code: str, message: str, stages=None):
        return ProviderResult(status="failed", provider_name=self.manifest.name,
            data={"media": {"stages": stages or []}}, error=ProviderError(code=code, message=message, retryable=False))
