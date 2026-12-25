"""Isolate native OCR from the API interpreter and publish joined worker output."""
from __future__ import annotations

import asyncio
import json
import os
import shutil
import sys
import tempfile
import weakref
from pathlib import Path
from typing import Any

from app.documents.models import ParseContext, ProviderError
from app.skills.providers import ProviderResult


# Image and PDF providers share a budget. Event-loop ownership avoids retaining
# asyncio primitives across app lifetimes or independent test loops.
_gates: weakref.WeakKeyDictionary = weakref.WeakKeyDictionary()
_RESPONSE_LIMIT = 128 * 1024 * 1024


def _gate(capacity: int) -> asyncio.Semaphore:
    loop = asyncio.get_running_loop()
    if loop not in _gates:
        _gates[loop] = asyncio.Semaphore(capacity)
    return _gates[loop]


def _failure(provider: str, code: str, message: str) -> ProviderResult:
    return ProviderResult(status="failed", provider_name=provider,
                          error=ProviderError(code=code, message=message,
                                              retryable=code != "task_cancelled"))


def _cancelled(context: ParseContext) -> bool:
    marker = context.metadata.get("task_cancel_path") or context.metadata.get("excel_cancel_path")
    return bool(marker and Path(str(marker)).exists())


async def _kill_and_join(process: asyncio.subprocess.Process) -> None:
    if process.returncode is None:
        try:
            process.kill()
        except ProcessLookupError:
            pass
    # Repeated task cancellation cannot detach a process still writing files.
    waiter = asyncio.create_task(process.wait())
    while not waiter.done():
        try:
            await asyncio.shield(waiter)
        except asyncio.CancelledError:
            continue
    waiter.result()


def _rewrite_paths(value: Any, source: Path, destination: Path) -> Any:
    if isinstance(value, dict):
        return {key: _rewrite_paths(item, source, destination) for key, item in value.items()}
    if isinstance(value, list):
        return [_rewrite_paths(item, source, destination) for item in value]
    if isinstance(value, str) and (value == str(source) or value.startswith(str(source) + os.sep)):
        return str(destination) + value[len(str(source)):]
    return value


def _publish(output: Path, workspace: Path) -> None:
    """Check every destination before moving any output into the task workspace."""
    entries = list(output.rglob("*"))
    for source in entries:
        if source.is_symlink():
            raise ValueError("OCR worker output must not contain symlinks")
        destination = workspace / source.relative_to(output)
        if destination.resolve() != destination.absolute():
            raise ValueError("OCR output destination escapes its workspace")
        if destination.exists() and (source.is_file() or not destination.is_dir()):
            raise FileExistsError(destination)
    moved: list[Path] = []
    created_directories: list[Path] = []
    try:
        for source in sorted(entries, key=lambda path: len(path.parts)):
            destination = workspace / source.relative_to(output)
            if source.is_dir():
                if not destination.exists():
                    destination.mkdir()
                    created_directories.append(destination)
            else:
                os.replace(source, destination)
                moved.append(destination)
    except BaseException:
        for destination in reversed(moved):
            destination.unlink(missing_ok=True)
        for destination in reversed(created_directories):
            destination.rmdir()
        raise


async def parse_in_worker(context: ParseContext, provider: str, config: dict[str, Any],
                          *, process_concurrency: int = 1) -> ProviderResult:
    if process_concurrency < 1:
        raise ValueError("OCR process concurrency must be positive")
    gate = _gate(process_concurrency)
    acquired = False
    staging: Path | None = None
    process: asyncio.subprocess.Process | None = None
    try:
        while not acquired:
            if _cancelled(context):
                return _failure(provider, "task_cancelled", "OCR 解析已取消")
            try:
                await asyncio.wait_for(gate.acquire(), timeout=0.25)
                acquired = True
            except TimeoutError:
                continue
        if _cancelled(context):
            return _failure(provider, "task_cancelled", "OCR 解析已取消")
        workspace_value = context.metadata.get("artifact_dir")
        workspace = Path(str(workspace_value)).resolve() if workspace_value else Path(tempfile.mkdtemp(prefix="parseflow-ocr-result-")).resolve()
        workspace.mkdir(parents=True, exist_ok=True)
        staging = Path(tempfile.mkdtemp(prefix=".ocr-worker-", dir=workspace.parent)).resolve()
        output = staging / "output"
        output.mkdir()
        temporary = staging / "tmp"
        temporary.mkdir()
        child_context = context.model_copy(deep=True)
        child_context.file.path = str(Path(child_context.file.path).resolve())
        child_context.metadata["artifact_dir"] = str(output)
        for key in ("task_cancel_path", "excel_cancel_path"):
            if child_context.metadata.get(key):
                child_context.metadata[key] = str(Path(str(child_context.metadata[key])).resolve())
        request = staging / "request.json"
        response = staging / "response.json"
        request.write_text(json.dumps({"provider": provider, "config": config,
                                       "context": child_context.model_dump(mode="json")}), encoding="utf-8")
        launcher = asyncio.create_task(asyncio.create_subprocess_exec(
            sys.executable, "-m", "app.skills.process_ocr", str(request), str(response),
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
            env={**os.environ, "TMPDIR": str(temporary), "TEMP": str(temporary), "TMP": str(temporary)},
        ))
        try:
            process = await asyncio.shield(launcher)
        except asyncio.CancelledError:
            # Cancellation can arrive after OS spawn but before asyncio returns
            # its Process handle. Obtain that handle before the finally cleanup.
            while not launcher.done():
                try:
                    await asyncio.shield(launcher)
                except asyncio.CancelledError:
                    continue
            process = launcher.result()
            raise
        while process.returncode is None:
            try:
                await asyncio.wait_for(process.wait(), timeout=0.25)
            except TimeoutError:
                if _cancelled(context):
                    await _kill_and_join(process)
                    return _failure(provider, "task_cancelled", "OCR 解析已取消")
        if _cancelled(context):
            return _failure(provider, "task_cancelled", "OCR 解析已取消")
        if process.returncode != 0 or not response.is_file():
            return _failure(provider, "ocr_worker_failed", f"OCR 解析进程异常退出（退出码 {process.returncode}）")
        if response.stat().st_size > _RESPONSE_LIMIT:
            return _failure(provider, "ocr_result_limit_exceeded", "OCR 解析结果超过进程传输上限")
        result = ProviderResult.model_validate_json(response.read_text(encoding="utf-8"))
        if result.status == "failed":
            return result
        remapped = ProviderResult.model_validate(_rewrite_paths(result.model_dump(mode="json"), output, workspace))
        _publish(output, workspace)
        context.metadata["artifact_dir"] = str(workspace)
        return remapped
    except Exception as exc:
        return _failure(provider, "ocr_worker_failed", f"OCR 解析进程执行失败: {str(exc)[:512]}")
    finally:
        if process is not None:
            await _kill_and_join(process)
        if staging is not None:
            shutil.rmtree(staging, ignore_errors=True)
        if acquired:
            gate.release()


def _worker(request: Path, response: Path) -> None:
    payload = json.loads(request.read_text(encoding="utf-8"))
    provider_name = payload["provider"]
    if provider_name == "image.ocr.paddle":
        from app.skills.image_ocr import PaddleOcrImageProvider
        provider_class = PaddleOcrImageProvider
    elif provider_name == "pdf.ocr.paddle":
        from app.skills.pdf.adapters.paddle_ocr import PaddleOcrPdfProvider
        provider_class = PaddleOcrPdfProvider
    else:
        raise ValueError("Unknown OCR worker provider")
    provider = provider_class(**payload["config"], process_enabled=False)
    context = ParseContext.model_validate(payload["context"])
    try:
        result = provider._parse_sync(context)
    except Exception as exc:
        result = _failure(provider_name, "ocr_worker_failed", f"OCR 解析进程执行失败: {exc}")
    response.write_text(result.model_dump_json(), encoding="utf-8")


if __name__ == "__main__":
    _worker(Path(sys.argv[1]), Path(sys.argv[2]))
