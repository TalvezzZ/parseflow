from __future__ import annotations

import asyncio
import hashlib
import json
from contextlib import asynccontextmanager
from datetime import datetime, timezone
import logging
from pathlib import Path
from shutil import disk_usage, which
from threading import Lock
from time import monotonic, perf_counter
from uuid import uuid4
from typing import Literal
from weakref import WeakKeyDictionary

from fastapi import FastAPI, File, Form, HTTPException, Path as ApiPath, Query, Request, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, Response
from mcp.server.transport_security import TransportSecuritySettings

from app.agent.executor import SkillExecutor
from app.assets import (AssetError, AssetSigner, SignedLocalProvider, asset_id_from_sha256,
                        encode_data_uri, sha256_from_asset_id)
from app.agent.pipeline import OfficeParsePipeline
from app.config import get_settings
from app.documents.models import FileInput, ParseContext, ParseOptions
from app.files import VIDEO_SUFFIXES, LocalFileStore, StoredFilePublic
from app.observability import HttpMetrics, JsonFormatter, TaskExecutionMetrics, logger
from app.planning.models import now
from app.planning.rule_planner import RuleBasedPlanner
from app.storage.process_lock import DataDirectoryLock
from app.skills.office.adapters.libreoffice import LibreOfficeProvider
from app.skills.registry import create_default_registry
from app.tasks.artifacts import ArtifactRepository
from app.tasks.events import TaskEventList
from app.tasks.exports import ExportLimitExceeded, generate_document_exports
from app.tasks.manager import PersistentTaskManager, TaskQueueFullError
from app.tasks.models import MediaTaskOptions, ArtifactListResponse, CapabilitiesResponse, TaskListResponse, TaskRecord, TaskResultEnvelope, TaskSubmitResponse
from app.tasks.repository import FileTaskRepository
from app.tasks.retention import TaskStorageReclaimer
from app.skills.excel.store import ExcelPageTooLarge, read_sheet_page
from app.skills.excel.process import export_in_worker, remove_excel_outputs
from app.tasks.result_store import (ResultStorageError, ResultPageTooLarge, ResultWriteCancelled,
    publish_result_async, load_result_manifest, read_unit_records, resolve_result_resource,
    safe_result_path, remove_file_result)
from app.tasks.result_routes import result_router
from app.version import __version__

settings = get_settings()
if settings.log_format == "json":
    handler = logging.StreamHandler()
    handler.setFormatter(JsonFormatter())
    logger.handlers = [handler]
    logger.propagate = False
logger.setLevel(settings.log_level.upper())
data_root = Path(settings.data_dir).resolve()
data_directory_lock = DataDirectoryLock(data_root)
file_store = LocalFileStore(str(data_root / "files"), settings.file_max_size_mb, settings.file_allowed_suffixes,
                            min_free_mb=settings.storage_min_free_mb, video_max_size_mb=settings.video_max_upload_size_mb)
task_repository = FileTaskRepository(data_root / "tasks")
artifact_repository = ArtifactRepository(data_root / "artifacts")
asset_signer = AssetSigner(settings.asset_signing_secret or settings.api_key, settings.asset_url_ttl_seconds)
asset_url_provider = SignedLocalProvider(asset_signer)
_asset_index_cache: dict[str, tuple[int, dict[str, dict[str, str]]]] = {}
http_metrics = HttpMetrics()
task_execution_metrics = TaskExecutionMetrics()
registry = create_default_registry()
planner = RuleBasedPlanner(registry)
executor = SkillExecutor(registry)
pipeline = OfficeParsePipeline(executor, LibreOfficeProvider(command=settings.office_converter_command, timeout_seconds=settings.office_converter_timeout_seconds))

_METRICS_CACHE_TTL_SECONDS = 15.0
_METRICS_STATES = ("queued", "planning", "running", "cancelling", "succeeded", "partial", "failed", "cancelled", "interrupted")
_metrics_cache_lock = Lock()
_metrics_cache_at = 0.0
_metrics_cache_value: tuple[dict[str, int], int] | None = None
_metrics_refresh_tasks: WeakKeyDictionary = WeakKeyDictionary()
_media_semaphores: WeakKeyDictionary = WeakKeyDictionary()


def _media_semaphore() -> asyncio.Semaphore:
    loop = asyncio.get_running_loop()
    if loop not in _media_semaphores:
        _media_semaphores[loop] = asyncio.Semaphore(settings.media_max_concurrent_executions)
    return _media_semaphores[loop]


def _scan_metrics_snapshot() -> tuple[dict[str, int], int]:
    counts = {status: 0 for status in _METRICS_STATES}
    tasks_root = data_root / "tasks"
    for path in tasks_root.glob("task_*.json"):
        if path.is_symlink():
            continue
        try:
            record = TaskRecord.model_validate_json(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if record.status in counts:
            counts[record.status] += 1

    storage_bytes = 0
    for path in data_root.rglob("*"):
        try:
            if path.is_file() and not path.is_symlink():
                storage_bytes += path.stat().st_size
        except OSError:
            continue
    return counts, storage_bytes


async def _refresh_metrics_snapshot() -> tuple[dict[str, int], int]:
    global _metrics_cache_at, _metrics_cache_value
    scanned = await asyncio.to_thread(_scan_metrics_snapshot)
    with _metrics_cache_lock:
        _metrics_cache_value = scanned
        _metrics_cache_at = monotonic()
        return dict(scanned[0]), scanned[1]


def _forget_metrics_refresh(loop: asyncio.AbstractEventLoop, task: asyncio.Task) -> None:
    if not task.cancelled():
        task.exception()
    with _metrics_cache_lock:
        if _metrics_refresh_tasks.get(loop) is task:
            del _metrics_refresh_tasks[loop]


async def _metrics_snapshot() -> tuple[dict[str, int], int]:
    now = monotonic()
    with _metrics_cache_lock:
        if _metrics_cache_value is not None and now - _metrics_cache_at < _METRICS_CACHE_TTL_SECONDS:
            counts, storage_bytes = _metrics_cache_value
            return dict(counts), storage_bytes

        loop = asyncio.get_running_loop()
        refresh_task = _metrics_refresh_tasks.get(loop)
        if refresh_task is None or refresh_task.done():
            refresh_task = loop.create_task(_refresh_metrics_snapshot(), name="parseflow-metrics-refresh")
            _metrics_refresh_tasks[loop] = refresh_task
            refresh_task.add_done_callback(lambda task, current_loop=loop: _forget_metrics_refresh(current_loop, task))

    counts, storage_bytes = await asyncio.shield(refresh_task)
    return dict(counts), storage_bytes


def _public_document(value: object) -> dict | None:
    """Recursively project an internal DocumentResult into a path-free public document."""
    # artifact_dir is an absolute server path written by the Word/Excel/PPT providers;
    # it must never reach a public response.
    forbidden = {"path", "output_dir", "source_path", "target_path", "artifact_path", "artifact_dir", "callback"}

    def sanitize(item: object) -> object:
        if isinstance(item, dict):
            return {key: sanitize(child) for key, child in item.items() if key not in forbidden}
        if isinstance(item, list):
            return [sanitize(child) for child in item]
        return item

    return sanitize(value) if isinstance(value, dict) else None


def _asset_index(workspace: Path) -> dict[str, dict[str, str]]:
    """sha256 -> {relative_path, mime_type}；按文件 mtime 缓存，避免每次请求重读大文档。"""
    path = safe_result_path(workspace, "result/document.json")
    if not path.is_file():
        return {}
    key = str(workspace)
    mtime = path.stat().st_mtime_ns
    cached = _asset_index_cache.get(key)
    if cached is not None and cached[0] == mtime:
        return cached[1]
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return {}
    index: dict[str, dict[str, str]] = {}
    for image in payload.get("images") or []:
        if not isinstance(image, dict):
            continue
        digest = image.get("sha256")
        relative = image.get("relative_path")
        if isinstance(digest, str) and len(digest) == 64 and isinstance(relative, str) and relative:
            index[digest.lower()] = {
                "relative_path": relative,
                "mime_type": str(image.get("mime_type") or "application/octet-stream"),
            }
    _asset_index_cache[key] = (mtime, index)
    return index


_asset_digest_cache: dict[tuple[str, int, int], str] = {}


def _resolve_asset_path(workspace: Path, relative_path: str, digest: str) -> Path:
    """解析图片路径：限定 images/ 前缀、禁止越界，并校验文件内容与声明摘要一致。

    图片不在 result/manifest.json 的资源清单内，因此不能用 resolve_result_resource；
    这里用"路径白名单 + 内容摘要校验"完成授权，等价于只能取到被声明的那张图。
    """
    if not relative_path.startswith("images/"):
        raise AssetError("asset_not_found", "未找到资产", status_code=404)
    try:
        path = safe_result_path(workspace, relative_path)
    except ResultStorageError as exc:
        raise AssetError("asset_not_found", "未找到资产", status_code=404) from exc
    if not path.is_file():
        raise AssetError("asset_not_found", "未找到资产", status_code=404)
    stat = path.stat()
    key = (str(path), stat.st_mtime_ns, stat.st_size)
    actual = _asset_digest_cache.get(key)
    if actual is None:
        actual = hashlib.sha256(path.read_bytes()).hexdigest()
        _asset_digest_cache[key] = actual
    if actual != digest:
        raise AssetError("asset_not_found", "未找到资产", status_code=404)
    return path


def _inject_asset_urls(document: dict | None, task_id: str, total_images: int | None = None) -> dict | None:
    """给图片补 asset_id 与签名地址；不写 base64，签名地址也不落盘。"""
    if not isinstance(document, dict):
        return document
    images = document.get("images")
    if not isinstance(images, list) or not images:
        return document
    limit = max(1, int(settings.asset_list_max))
    total = total_images if isinstance(total_images, int) and total_images > 0 else len(images)
    delivered: list[object] = []
    for image in images[:limit]:
        if not isinstance(image, dict):
            delivered.append(image)
            continue
        item = dict(image)
        digest = item.get("sha256")
        if isinstance(digest, str) and len(digest) == 64:
            asset_id = asset_id_from_sha256(digest)
            item["asset_id"] = asset_id
            if settings.asset_delivery == "url":
                try:
                    url, expires_at = asset_url_provider.url_for(task_id, asset_id)
                    inline_url, _ = asset_url_provider.url_for(task_id, asset_id, inline=True)
                    item["url"] = url
                    item["inline_url"] = inline_url
                    item["url_expires_at"] = datetime.fromtimestamp(expires_at, timezone.utc).isoformat().replace("+00:00", "Z")
                except AssetError as exc:
                    item["asset_delivery_error"] = exc.code
        delivered.append(item)
    result = dict(document)
    result["images"] = delivered
    result["images_total"] = total
    result["images_truncated"] = total > len(delivered)
    return result


def _quality_report(document: dict | None, warnings: list[str]) -> tuple[dict, dict]:
    if not document:
        return {}, {}
    raw_quality = document.get("quality") if isinstance(document.get("quality"), dict) else {}
    raw_provenance = document.get("provenance") if isinstance(document.get("provenance"), dict) else {}
    inspection = raw_provenance.get("inspection") if isinstance(raw_provenance.get("inspection"), dict) else {}
    attempts = raw_provenance.get("attempts") if isinstance(raw_provenance.get("attempts"), list) else []
    providers = [str(item.get("provider")) for item in attempts if isinstance(item, dict) and item.get("provider")]
    provider_attempts = [{"provider": str(item.get("provider")), "status": item.get("status"),
                          "error_code": (item.get("error") or {}).get("code") if isinstance(item.get("error"), dict) else None}
                         for item in attempts if isinstance(item, dict) and item.get("provider")]
    parser = document.get("parser") if isinstance(document.get("parser"), dict) else {}
    if parser.get("name") and parser["name"] not in providers:
        providers.append(str(parser["name"]))
    quality = dict(raw_quality) | {"input_classification": inspection.get("pdf_type", document.get("document_type", "unknown")),
                                  "pages": len(document.get("pages") or []), "tables": len(document.get("tables") or []),
                                  "images": len(document.get("images") or []), "warnings": len(warnings),
                                  "ocr_pages": len(inspection.get("pages_needing_ocr") or []),
                                  "ocr_recommended": bool(inspection.get("ocr_recommended", False)),
                                  "truncation_reason": raw_quality.get("truncation_reason"),
                                  "truncated": bool(raw_quality.get("truncated", False)),
                                  "confidence": raw_quality.get("confidence"),
                                  "classification_confidence": inspection.get("confidence")}
    provenance = {"provider_chain": providers, "provider_attempts": provider_attempts, "inspection": inspection,
                  "fallback_used": any(item.get("status") == "failed" for item in provider_attempts), "parser": parser}
    return quality, provenance


def _parse_strategy(goal: str | None) -> str:
    normalized = (goal or "").lower().replace("-", "_").replace(" ", "_")
    compact = normalized.replace("_", "")
    if "ocr_first" in normalized or "ocr优先" in compact:
        return "ocr_first"
    if "table_first" in normalized or "表格优先" in compact:
        return "table_first"
    if "text_first" in normalized or "文本优先" in compact:
        return "text_first"
    return "auto"


async def run_parse_intent(record: TaskRecord) -> TaskResultEnvelope:
    stored = file_store.get(record.file_id)
    source_path = file_store.source_path(record.file_id)
    if stored is None or source_path is None:
        return TaskResultEnvelope(status="failed", file_id=record.file_id, error={"code": "file_not_found", "message": "上传文件不存在", "retryable": False})
    plan = planner.create(stored.filename, record.goal, record.parse_mode)
    step = plan.steps[0]
    step.status, step.started_at = "running", now()
    def set_plan(current: TaskRecord) -> None:
        current.plan = plan.model_dump(mode="json")
    current = await task_repository.get(record.task_id)
    if current:
        await task_repository.update(current.task_id, current.revision, set_plan)
    # Enhanced parsing always requests OCR. Office inputs are normalized to PDF by the pipeline first.
    strategy = "ocr_first" if record.parse_mode == "enhanced" else _parse_strategy(record.goal)
    context = ParseContext(file=FileInput(file_id=record.file_id, path=str(source_path), filename=stored.filename, mime_type=stored.content_type),
                           goal=record.goal or "解析文件", options=ParseOptions(strategy=strategy))
    workspace = artifact_repository.workspace(record.task_id)
    context.metadata["artifact_dir"] = str(workspace)
    context.metadata["output_dir"] = str(workspace)
    context.metadata["excel_cancel_path"] = str(workspace.parent / ".excel-cancel")
    context.metadata["task_cancel_path"] = context.metadata["excel_cancel_path"]
    if record.media_options:
        context.metadata.update(record.media_options.model_dump(exclude_none=True))
    if step.skill_name in {"audio.prepare", "video.prepare"}:
        semaphore = _media_semaphore()
        acquired = False
        try:
            while not acquired:
                if Path(context.metadata["task_cancel_path"]).exists():
                    return TaskResultEnvelope(status="failed", file_id=record.file_id,
                        error={"code": "task_cancelled", "message": "媒体任务已取消", "retryable": False})
                try:
                    await asyncio.wait_for(semaphore.acquire(), timeout=0.1)
                    acquired = True
                except TimeoutError:
                    continue
            result = (await executor.execute(step.skill_name, context)).model_dump()
        finally:
            if acquired:
                semaphore.release()
    elif step.skill_name in {"office.parse_pipeline", "office.pdf_parse_pipeline"}:
        result = (await pipeline.execute(context, convert_to_pdf=step.skill_name == "office.pdf_parse_pipeline")).model_dump()
    else:
        result = (await executor.execute(step.skill_name, context)).model_dump()
    step.finished_at = now()
    step.status = "succeeded" if result["status"] == "success" else "partial" if result["status"] == "partial" else "failed"
    step.error = result.get("error")
    payload = result.get("data") or result.get("result") or {}
    document = _public_document(payload.get("document") if isinstance(payload, dict) else None)
    step.result_summary = {"document_type": (document or {}).get("document_type"), "tables": len((document or {}).get("tables", []))}
    plan.status = "completed" if step.status in {"succeeded", "partial"} else "failed"
    current = await task_repository.get(record.task_id)
    if current:
        await task_repository.update(current.task_id, current.revision, lambda item: setattr(item, "plan", plan.model_dump(mode="json")))
    warnings = list(dict.fromkeys([*(result.get("warnings") or []), *((document or {}).get("warnings") or [])]))
    disk_excel = bool(document and (document.get("metadata") or {}).get("excel_storage"))
    cancel_path = workspace.parent / ".excel-cancel"
    if document:
        try:
            export_status = await export_in_worker(document, workspace,
                max_bytes=settings.task_max_result_size_mb * 1024 * 1024, cancel_path=cancel_path)
            if export_status == "limit":
                warnings.append("可选导出超过大小限制，完整解析结果仍可下载")
            elif export_status == "failed":
                warnings.append("可选导出生成失败，完整解析结果仍可下载")
        except asyncio.CancelledError:
            if disk_excel:
                remove_excel_outputs(workspace)
            raise
        except ExportLimitExceeded:
            warnings.append("结果导出超过大小限制，已跳过导出文件")
        except Exception:
            warnings.append("结果导出生成失败，原始解析结果仍然可用")
    if disk_excel and cancel_path.exists():
        remove_excel_outputs(workspace)
        document = None
        result["status"] = "failed"
        result["error"] = {"code": "task_cancelled", "message": "Excel 解析已取消", "retryable": False}
    result_ref = None
    full_quality, full_provenance = _quality_report(document, warnings)
    # Conversion/media payloads have no DocumentResult but still require durable full output.
    extra_payload = _public_document({key: value for key, value in payload.items() if key != "document"}) if isinstance(payload, dict) else {}
    if result["status"] in {"success", "partial"} and (document is not None or extra_payload):
        try:
            document, result_ref = await publish_result_async(workspace, document, payload=extra_payload or None,
                max_bytes=settings.result_max_storage_mb * 1024 * 1024,
                preview_bytes=settings.result_preview_max_bytes, cancel_path=cancel_path)
            base = f"/api/v1/tasks/{record.task_id}/result"
            result_ref.update(manifest_url=base, document_url=base + "/document")
        except ResultWriteCancelled:
            remove_file_result(workspace)
            remove_excel_outputs(workspace)
            document = None
            result["status"] = "failed"
            result["error"] = {"code": "task_cancelled", "message": "结果写入已取消", "retryable": False}
        except ResultStorageError as exc:
            remove_file_result(workspace)
            document = None
            result["status"] = "failed"
            result["error"] = {"code": "result_storage_failed", "message": str(exc), "retryable": False}
    if cancel_path.exists():
        remove_file_result(workspace)
        remove_excel_outputs(workspace)
        result_ref, document = None, None
        result["status"] = "failed"
        result["error"] = {"code": "task_cancelled", "message": "任务已取消", "retryable": False}
    if result["status"] == "failed" and result_ref is None:
        import shutil
        task_files = workspace.resolve()
        expected_root = artifact_repository.root.resolve() / record.task_id
        if task_files.parent == expected_root and task_files.name == "files" and not workspace.is_symlink():
            shutil.rmtree(task_files, ignore_errors=True)
            workspace.mkdir(parents=True, exist_ok=True)
    artifacts = artifact_repository.collect(record.task_id)
    if result_ref is not None:
        result_ref["artifact_count"] = len(artifacts)
        result_ref["artifacts_url"] = f"/api/v1/tasks/{record.task_id}/artifacts"
    for artifact in artifacts[:100]:
        await task_manager.events.append(record.task_id, "artifact.created", message="解析产物已生成",
                                         details={"artifact_id": artifact.artifact_id, "kind": artifact.kind,
                                                  "size_bytes": artifact.size_bytes})
    public_artifacts = [item.model_dump(mode="json") | {"download_url": f"/api/v1/tasks/{record.task_id}/artifacts/{item.artifact_id}"} for item in artifacts[:100]]
    status = "succeeded" if result["status"] == "success" else "partial" if result["status"] == "partial" else "failed"
    quality, provenance = full_quality, full_provenance
    document = _inject_asset_urls(document, record.task_id, total_images=(full_quality or {}).get("images"))
    return TaskResultEnvelope(status=status, file_id=record.file_id, document=document, result_ref=result_ref, artifacts=public_artifacts,
                              steps=[step.model_dump(mode="json")], warnings=warnings,
                              metrics=dict(result.get("metrics") or {}), quality=quality, provenance=provenance,
                              error=result.get("error"))


task_manager = PersistentTaskManager(run_parse_intent, task_repository, max_concurrent_executions=settings.task_max_concurrent_executions,
                                     max_queue_size=settings.task_queue_max_size, default_timeout_seconds=settings.task_default_timeout_seconds,
                                     shutdown_grace_seconds=settings.task_shutdown_grace_seconds,
                                      shutdown_cancel_grace_seconds=settings.task_shutdown_cancel_grace_seconds,
                                     result_ttl_seconds=settings.task_result_ttl_seconds, cleanup_interval_seconds=settings.task_cleanup_interval_seconds,
                                     reclaimer=TaskStorageReclaimer(data_root, task_repository, file_store=file_store,
                                                                    orphan_min_age_seconds=settings.storage_orphan_min_age_seconds),
                                      execution_metrics=task_execution_metrics)

from app.mcp_server import mcp


@asynccontextmanager
async def lifespan(_: FastAPI):
    data_directory_lock.acquire()
    try:
        await task_manager.start()
        try:
            async with mcp.session_manager.run():
                yield
        finally:
            await task_manager.stop()
    finally:
        if task_manager.shutdown_complete:
            from app.skills.inference_pool import close_model_pools
            await asyncio.to_thread(close_model_pools)
            data_directory_lock.release()


app = FastAPI(title="Parse Agent", version=__version__, description="基于 LangChain 和 Skill 的文档解析 Agent", lifespan=lifespan)
app.include_router(result_router(task_manager, artifact_repository))
app.add_middleware(CORSMiddleware, allow_origins=["http://127.0.0.1:5173", "http://localhost:5173"], allow_credentials=False, allow_methods=["GET", "POST", "OPTIONS"], allow_headers=["*"])


@app.middleware("http")
async def observe_and_authenticate(request: Request, call_next):
    request_id, started = request.headers.get("X-Request-ID") or uuid4().hex, perf_counter()
    is_remote_mcp = request.url.path == "/mcp" or request.url.path.startswith("/mcp/")
    if is_remote_mcp and not settings.mcp_http_enabled:
        response = JSONResponse(status_code=404, content={"detail": {"code": "mcp_disabled", "message": "远程 MCP 未启用。"}})
    elif is_remote_mcp and not settings.api_key:
        response = JSONResponse(status_code=503, content={"detail": {"code": "mcp_api_key_required", "message": "远程 MCP 必须配置 API_KEY。"}})
    elif (request.url.path.startswith("/api/") or is_remote_mcp) and settings.api_key and request.headers.get("X-API-Key") != settings.api_key:
        response = JSONResponse(status_code=401, content={"detail": {"code": "unauthorized", "message": "缺少或无效的 API Key。"}})
    else:
        response = await call_next(request)
    duration_ms = int((perf_counter() - started) * 1000)
    response.headers["X-Request-ID"] = request_id
    route = getattr(request.scope.get("route"), "path", "unknown")
    http_metrics.record(response.status_code, duration_ms, method=request.method, route=route)
    logger.info("http_request", extra={"request_id": request_id, "method": request.method, "route": route,
                                       "status": response.status_code, "duration_ms": duration_ms})
    return response


mcp_allowed_hosts = [item.strip() for item in settings.mcp_allowed_hosts.split(",") if item.strip()]
app.mount("/mcp", mcp.streamable_http_app(streamable_http_path="/", stateless_http=True, transport_security=TransportSecuritySettings(allowed_hosts=mcp_allowed_hosts)), name="mcp")


@app.get("/health", tags=["系统"])
async def health() -> dict[str, str]:
    return {"status": "ok", "service": settings.app_name}


@app.get("/ready", tags=["系统"])
async def ready() -> dict[str, object]:
    """Check repositories, writable storage, registry and workers without running parsers or downloading models."""
    try:
        data_root.mkdir(parents=True, exist_ok=True)
        await task_repository.list()
        for directory in (data_root, artifact_repository.root):
            directory.mkdir(parents=True, exist_ok=True)
            probe = directory / ".ready-probe"
            probe.write_text("ok", encoding="utf-8")
            probe.unlink(missing_ok=True)
        free_bytes = disk_usage(data_root).free
        if free_bytes < settings.storage_min_free_mb * 1024 * 1024:
            raise OSError("storage capacity below safety threshold")
        if not task_manager._started or not any(not worker.done() for worker in task_manager._workers):
            raise OSError("task worker unavailable")
        if not registry.list_manifests():
            raise OSError("skill registry unavailable")
        external = {"libreoffice": which(settings.office_converter_command) is not None,
                    "ffmpeg": which(settings.media_ffmpeg_command) is not None,
                    "ffprobe": which(settings.media_ffprobe_command) is not None}
        if settings.app_env == "production" and not all(external.values()):
            raise OSError("required external parser binary unavailable")
    except OSError as exc:
        raise HTTPException(status_code=503, detail={"code": "not_ready", "message": str(exc)}) from exc
    return {"status": "ready", "service": settings.app_name, "checks": {"repository": "ok", "storage": "ok",
            "workers": "ok", "registry": "ok", "external_tools": external}, "free_bytes": free_bytes}


@app.post("/api/v1/files", response_model=StoredFilePublic, status_code=201, tags=["文件"])
async def upload_file(file: UploadFile = File(...)) -> StoredFilePublic:
    try:
        record = await file_store.save(file)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail={"code": "upload_rejected", "message": str(exc)}) from exc
    return file_store.public(record.file_id)  # type: ignore[return-value]


@app.get("/api/v1/files/{file_id}", response_model=StoredFilePublic, tags=["文件"])
async def get_file(file_id: str) -> StoredFilePublic:
    record = file_store.public(file_id)
    if record is None:
        raise HTTPException(status_code=404, detail={"code": "file_not_found", "message": "未找到文件"})
    return record


@app.get("/api/v1/files/{file_id}/content", tags=["文件"])
async def download_file(file_id: str) -> FileResponse:
    record, source = file_store.get(file_id), file_store.source_path(file_id)
    if record is None or source is None:
        raise HTTPException(status_code=404, detail={"code": "file_not_found", "message": "未找到文件"})
    return FileResponse(source, filename=record.filename, media_type=record.content_type)


@app.get("/api/v1/capabilities", response_model=CapabilitiesResponse, tags=["系统"])
async def capabilities() -> CapabilitiesResponse:
    return CapabilitiesResponse(
        allowed_suffixes=sorted({item.strip().lower() for item in settings.file_allowed_suffixes.split(",") if item.strip()}),
        max_upload_bytes=settings.file_max_size_mb * 1024 * 1024,
        max_upload_bytes_by_suffix={suffix: settings.video_max_upload_size_mb * 1024 * 1024 for suffix in sorted(VIDEO_SUFFIXES)},
        max_result_bytes=settings.task_max_result_size_mb * 1024 * 1024,
        task_filters=["status", "file_type", "created_after", "created_before", "provider", "error_code", "query"],
        parse_modes=["auto", "standard", "enhanced"],
    )


@app.post("/api/v1/tasks/parse", response_model=TaskSubmitResponse, status_code=202, tags=["任务"])
async def submit_parse_task(file: UploadFile = File(...), goal: str | None = Form(default=None),
                            parse_mode: Literal["auto", "standard", "enhanced"] = Form(default="auto"),
                            data_id: str | None = Form(default=None, max_length=128),
                            media_audio_mode: Literal["auto", "skip", "normalize"] = Form(default="auto"),
                            media_subtitle_mode: Literal["auto", "skip", "extract"] = Form(default="auto"),
                            audio_stream_index: int | None = Form(default=None, ge=0, le=10000),
                            subtitle_stream_index: int | None = Form(default=None, ge=0, le=10000),
                            subtitle_language: str | None = Form(default=None, max_length=32, pattern=r"^[A-Za-z0-9_-]*$")) -> TaskSubmitResponse:
    try:
        options = MediaTaskOptions(media_audio_mode=media_audio_mode, media_subtitle_mode=media_subtitle_mode,
            audio_stream_index=audio_stream_index, subtitle_stream_index=subtitle_stream_index,
            subtitle_language=subtitle_language)
        stored = await file_store.save(file)
        is_media = Path(stored.filename).suffix.lower() in {".mp3", ".wav", ".m4a", ".aac", ".flac", ".ogg", ".mp4", ".mov", ".mkv", ".avi", ".webm"}
        return await task_manager.submit_parse(stored.file_id, goal or None, data_id, parse_mode, stored.filename[:255],
            (stored.content_type or "")[:255] or None, media_options=options.model_dump(exclude_none=True) if is_media else None)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail={"code": "upload_rejected", "message": str(exc)}) from exc
    except TaskQueueFullError as exc:
        file_store.delete(stored.file_id)
        raise HTTPException(status_code=429, detail={"code": "task_queue_full", "message": str(exc)}) from exc
    except Exception:
        # The file was persisted before durable task validation/creation; never orphan it on submission failure.
        if "stored" in locals():
            file_store.delete(stored.file_id)
        raise


@app.get("/api/v1/tasks", response_model=TaskListResponse, tags=["任务"])
async def list_tasks(status: str | None = Query(default=None, pattern="^(queued|planning|running|cancelling|succeeded|partial|failed|cancelled|interrupted)$"),
                     query: str | None = Query(default=None, max_length=256), cursor: str | None = Query(default=None, max_length=64),
                     sort: str = Query(default="created_desc", pattern="^(created_desc|created_asc)$"), limit: int = Query(default=50, ge=1, le=100),
                     file_type: str | None = Query(default=None, max_length=32), provider: str | None = Query(default=None, max_length=128),
                     error_code: str | None = Query(default=None, max_length=128),
                     created_after: datetime | None = None, created_before: datetime | None = None) -> TaskListResponse:
    items, next_cursor = await task_manager.list(status=status, query=query, cursor=cursor, sort=sort, limit=limit,
                                                  file_type=file_type, provider=provider, error_code=error_code,
                                                  created_after=created_after, created_before=created_before)
    return TaskListResponse(items=items, next_cursor=next_cursor)


@app.get("/api/v1/tasks/{task_id}", response_model=TaskRecord, tags=["任务"])
async def get_task(task_id: str) -> TaskRecord:
    task = await task_manager.get(task_id)
    if task is None:
        raise HTTPException(status_code=404, detail={"code": "task_not_found", "message": "未找到任务"})
    return task


@app.get("/api/v1/tasks/{task_id}/sheets/{sheet_id}/rows", tags=["任务"])
async def get_excel_sheet_rows(task_id: str, sheet_id: int = ApiPath(ge=0, le=2**31-1),
                               after_row: int = Query(default=0, ge=0, le=1_048_576),
                               limit: int = Query(default=100, ge=1, le=200)) -> dict:
    task = await task_manager.get(task_id)
    if task is None:
        raise HTTPException(status_code=404, detail={"code": "task_not_found", "message": "未找到任务"})
    document = task.result.document if task.result else None
    storage = ((document or {}).get("metadata") or {}).get("excel_storage")
    if task.status not in {"succeeded", "partial"} or not isinstance(storage, dict) or storage.get("filename") not in {"workbook.sqlite", "workbook/manifest.json"}:
        raise HTTPException(status_code=404, detail={"code": "excel_data_not_found", "message": "此任务没有可分页的 Excel 数据"})
    try:
        return await asyncio.to_thread(read_sheet_page, safe_result_path(artifact_repository.workspace(task_id), storage["filename"]),
                                       sheet_id, after_row=after_row, limit=limit)
    except (KeyError, FileNotFoundError):
        raise HTTPException(status_code=404, detail={"code": "excel_sheet_not_found", "message": "未找到工作表数据"}) from None
    except ExcelPageTooLarge as exc:
        raise HTTPException(status_code=413, detail={"code": "excel_row_too_large", "message": str(exc)}) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail={"code": "invalid_excel_page", "message": str(exc)}) from exc


@app.get("/api/v1/tasks/{task_id}/events", response_model=TaskEventList, tags=["任务"])
async def list_task_events(task_id: str, after: int = Query(default=0, ge=0),
                           limit: int = Query(default=100, ge=1, le=500)) -> TaskEventList:
    if await task_manager.get(task_id) is None:
        raise HTTPException(status_code=404, detail={"code": "task_not_found", "message": "未找到任务"})
    return await task_manager.events.list(task_id, after=after, limit=limit)


@app.post("/api/v1/tasks/{task_id}/cancel", response_model=TaskRecord, tags=["任务"])
async def cancel_task(task_id: str) -> TaskRecord:
    task = await task_manager.cancel(task_id)
    if task is None:
        raise HTTPException(status_code=404, detail={"code": "task_not_found", "message": "未找到任务"})
    return task


@app.post("/api/v1/tasks/{task_id}/retry", response_model=TaskSubmitResponse, status_code=202, tags=["任务"])
async def retry_task(task_id: str) -> TaskSubmitResponse:
    try:
        task = await task_manager.retry(task_id)
    except TaskQueueFullError as exc:
        raise HTTPException(status_code=429, detail={"code": "task_queue_full", "message": str(exc)}) from exc
    if task is None:
        raise HTTPException(status_code=409, detail={"code": "task_not_retryable", "message": "任务不存在或尚未结束"})
    return task


@app.delete("/api/v1/tasks/{task_id}", status_code=204, tags=["任务"])
async def delete_task(task_id: str) -> None:
    try:
        deleted = await task_manager.delete(task_id)
    except ValueError as exc:
        raise HTTPException(status_code=409, detail={"code": str(exc), "message": "运行中的任务不能删除"}) from exc
    if not deleted:
        raise HTTPException(status_code=404, detail={"code": "task_not_found", "message": "未找到任务"})


@app.get("/api/v1/tasks/{task_id}/artifacts", response_model=ArtifactListResponse, tags=["任务"])
async def list_artifacts(task_id: str, offset: int = Query(default=0, ge=0, le=2**63-1),
                         limit: int = Query(default=100, ge=1, le=500)) -> ArtifactListResponse:
    if await task_manager.get(task_id) is None:
        raise HTTPException(status_code=404, detail={"code": "task_not_found", "message": "未找到任务"})
    items = await asyncio.to_thread(artifact_repository.list, task_id)
    end = offset + limit
    return ArtifactListResponse(task_id=task_id, artifacts=items[offset:end], next_offset=end if end < len(items) else None)


@app.get("/api/v1/tasks/{task_id}/artifacts/{artifact_id}", tags=["任务"])
async def download_artifact(task_id: str, artifact_id: str) -> FileResponse:
    path = artifact_repository.download_path(task_id, artifact_id)
    if path is None:
        raise HTTPException(status_code=404, detail={"code": "artifact_not_found", "message": "未找到 artifact"})
    return FileResponse(path, filename=path.name)


@app.get("/api/v1/tasks/{task_id}/assets/{asset_id}", tags=["任务"])
async def get_task_asset(task_id: str, asset_id: str, exp: int = Query(...), sig: str = Query(...),
                         format: str = Query(default="binary")) -> Response:
    """签名资产地址：返回图片二进制，或按 format=data-uri 返回内联数据。"""
    try:
        digest = sha256_from_asset_id(asset_id)
        asset_signer.verify(task_id, asset_id, exp, sig)
        if settings.asset_delivery == "none":
            raise AssetError("asset_delivery_disabled", "资产投递已关闭")
        workspace = artifact_repository.root / task_id / "files"
        if not workspace.is_dir():
            raise AssetError("asset_not_found", "未找到资产", status_code=404)
        entry = (await asyncio.to_thread(_asset_index, workspace)).get(digest)
        if entry is None:
            raise AssetError("asset_not_found", "未找到资产", status_code=404)
        path = await asyncio.to_thread(_resolve_asset_path, workspace, entry["relative_path"], digest)
        if format == "data-uri":
            payload = await asyncio.to_thread(encode_data_uri, path, entry["mime_type"], settings.asset_inline_max_bytes)
            return JSONResponse(payload)
        max_age = max(1, exp - int(datetime.now().timestamp()))
        return FileResponse(path, media_type=entry["mime_type"], headers={"Cache-Control": f"private, max-age={max_age}"})
    except AssetError as exc:
        raise HTTPException(status_code=exc.status_code, detail={"code": exc.code, "message": exc.message}) from exc


@app.get("/api/v1/metrics", tags=["系统"])
async def metrics() -> dict:
    return {"http": http_metrics.snapshot(), "tasks": (await task_manager.metrics()).model_dump(),
            "execution": task_execution_metrics.snapshot()}


@app.get("/metrics", include_in_schema=False)
async def prometheus_metrics() -> Response:
    counts, storage_bytes = await _metrics_snapshot()
    body = http_metrics.prometheus(task_counts=counts, queue_depth=counts["queued"], storage_bytes=storage_bytes)
    body += task_execution_metrics.prometheus()
    return Response(body, media_type="text/plain; version=0.0.4; charset=utf-8")


@app.get("/api/v1/skills", tags=["Skill"])
async def list_skills() -> list[dict]:
    return registry.list_manifests()
