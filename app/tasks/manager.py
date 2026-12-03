from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta, timezone
from pathlib import Path

from app.documents.models import ProviderError
from app.observability import TaskExecutionMetrics, logger
from app.storage.ids import new_id
from app.tasks.events import FileTaskEventRepository
from app.tasks.models import TERMINAL_STATUSES, TaskMetrics, TaskRecord, TaskResultEnvelope, TaskSubmitResponse, utc_now
from app.tasks.repository import FileTaskRepository, TaskRevisionConflictError
from app.tasks.retention import TaskStorageReclaimer


TaskRunner = Callable[[TaskRecord], Awaitable[TaskResultEnvelope]]


class TaskQueueFullError(Exception):
    def __init__(self, queued_tasks: int, max_queue_size: int) -> None:
        self.queued_tasks = queued_tasks
        self.max_queue_size = max_queue_size
        super().__init__("当前待处理任务较多，请稍后重试。")


class TaskShutdownTimeoutError(RuntimeError):
    """Raised when a task runner does not finish its cancellation cleanup in time."""


class PersistentTaskManager:
    """Single-process persistent queue; disk records are the source of truth."""

    def __init__(self, runner: TaskRunner, repository: FileTaskRepository, *, max_concurrent_executions: int = 2,
                 max_queue_size: int = 100, default_timeout_seconds: int = 1800,
                 shutdown_grace_seconds: int = 30, shutdown_cancel_grace_seconds: int = 2,
                 result_ttl_seconds: int = 86400, cleanup_interval_seconds: int = 300,
                 event_repository: FileTaskEventRepository | None = None,
                 reclaimer: TaskStorageReclaimer | None = None,
                 execution_metrics: TaskExecutionMetrics | None = None) -> None:
        if max_concurrent_executions < 1:
            raise ValueError("max_concurrent_executions must be at least 1")
        if max_queue_size < 1:
            raise ValueError("max_queue_size must be at least 1")
        if default_timeout_seconds <= 0 or cleanup_interval_seconds <= 0 or result_ttl_seconds < 0:
            raise ValueError("timeout, cleanup interval, and result retention values are invalid")
        if shutdown_grace_seconds < 0 or shutdown_cancel_grace_seconds < 0:
            raise ValueError("shutdown grace periods cannot be negative")
        self.runner = runner
        self.repository = repository
        self.events = event_repository or FileTaskEventRepository(repository.root.parent / "events")
        # repository.root is <data>/tasks; storage lives alongside it under <data>.
        self.reclaimer = reclaimer or TaskStorageReclaimer(repository.root.parent, repository)
        self.execution_metrics = execution_metrics or TaskExecutionMetrics()
        self.max_concurrent_executions = max_concurrent_executions
        self.max_queue_size = max_queue_size
        self.default_timeout_seconds = default_timeout_seconds
        self.shutdown_grace_seconds = shutdown_grace_seconds
        self.shutdown_cancel_grace_seconds = shutdown_cancel_grace_seconds
        self.result_ttl_seconds = result_ttl_seconds
        self.cleanup_interval_seconds = cleanup_interval_seconds
        self._queue: asyncio.Queue[str | None] = asyncio.Queue()
        self._start_lock = asyncio.Lock()
        self._admission_lock = asyncio.Lock()
        self._dispatch_lock = asyncio.Lock()
        self._active_task_ids: set[str] = set()
        self._stopping = False
        self._workers: list[asyncio.Task[None]] = []
        self._cleanup_worker: asyncio.Task[None] | None = None
        self._started = False
        self._accepting = False
        self._shutdown_failed = False
        self._loop: asyncio.AbstractEventLoop | None = None

    async def start(self) -> None:
        loop = asyncio.get_running_loop()
        if self._loop is not None and self._loop is not loop:
            self._start_lock = asyncio.Lock()
        async with self._start_lock:
            if self._shutdown_failed:
                if not self.shutdown_complete:
                    raise TaskShutdownTimeoutError("cannot restart while a task worker is still shutting down")
                # A previous lifespan may have failed closed while a Runner ignored
                # cancellation. Recover only after every old task is actually done.
                await self._stop_locked()
            if self._started and self._loop is loop and any(not worker.done() for worker in self._workers):
                return
            # The filesystem is authoritative across shutdowns and test event loops.
            if self._cleanup_worker and not self._cleanup_worker.done():
                self._cleanup_worker.cancel()
                await asyncio.gather(self._cleanup_worker, return_exceptions=True)
            self._workers = []
            self._cleanup_worker = None
            self._queue = asyncio.Queue()
            self._admission_lock = asyncio.Lock()
            self._dispatch_lock = asyncio.Lock()
            self._active_task_ids = set()
            self._stopping = False
            self._loop = loop
            self._started = True
            self._accepting = True
            recovered = await self.repository.recover()
            for record in recovered:
                if record.status == "queued":
                    self.execution_metrics.record_recovery("queued")
                    self._queue.put_nowait(record.task_id)
                elif record.status == "interrupted":
                    self.execution_metrics.record_recovery("interrupted")
                    timeline = await self.events.list(record.task_id)
                    if not timeline.items or timeline.items[-1].type != "interrupted":
                        await self.events.append(record.task_id, "interrupted", message="服务重启中断了任务")
            self._workers = [asyncio.create_task(self._worker(index), name=f"parseflow-task-worker-{index}")
                             for index in range(self.max_concurrent_executions)]
            self._cleanup_worker = asyncio.create_task(self._cleanup_loop(), name="parseflow-task-cleanup")

    async def stop(self) -> None:
        loop = asyncio.get_running_loop()
        if self._loop is not None and self._loop is not loop:
            self._start_lock = asyncio.Lock()
        async with self._start_lock:
            await self._stop_locked()

    async def _stop_locked(self) -> None:
        async with self._admission_lock:
            self._accepting = False

        # Preserve queued records on disk, but prevent idle workers from starting
        # another task once shutdown has begun.
        async with self._dispatch_lock:
            self._stopping = True
            while True:
                try:
                    self._queue.get_nowait()
                except asyncio.QueueEmpty:
                    break
                else:
                    self._queue.task_done()
            active_workers = [worker for worker in self._workers if not worker.done()]
            for _ in active_workers:
                self._queue.put_nowait(None)

        if self._cleanup_worker:
            self._cleanup_worker.cancel()
            await asyncio.gather(self._cleanup_worker, return_exceptions=True)
        if self._workers:
            _, pending = await asyncio.wait(self._workers, timeout=self.shutdown_grace_seconds)
            if pending:
                active_task_ids = set(self._active_task_ids)
                for worker in pending:
                    worker.cancel()
                _, still_pending = await asyncio.wait(pending, timeout=self.shutdown_cancel_grace_seconds)
                if still_pending:
                    self._shutdown_failed = True
                for task_id in active_task_ids:
                    await self._mark_interrupted_after_shutdown(task_id)
                if still_pending:
                    raise TaskShutdownTimeoutError(
                        f"{len(still_pending)} task worker(s) ignored cancellation after the cleanup grace period"
                    )
            await asyncio.gather(*self._workers, return_exceptions=True)
        self._workers = []
        self._cleanup_worker = None
        self._started = False
        self._shutdown_failed = False

    @property
    def shutdown_complete(self) -> bool:
        workers_done = all(worker.done() for worker in self._workers)
        cleanup_done = self._cleanup_worker is None or self._cleanup_worker.done()
        return workers_done and cleanup_done

    async def _mark_interrupted_after_shutdown(self, task_id: str) -> None:
        current = await self.get(task_id)
        if current is None or current.status not in {"planning", "running", "cancelling"}:
            return

        def interrupt(record: TaskRecord) -> None:
            record.status = "interrupted"
            record.finished_at = utc_now()
            record.duration_ms = int((record.finished_at - (record.started_at or record.created_at)).total_seconds() * 1000)
            record.error = {"code": "task_interrupted", "message": "服务关闭超出宽限期，任务被中断", "retryable": True}

        try:
            updated = await self.repository.update(task_id, current.revision, interrupt)
        except (FileNotFoundError, TaskRevisionConflictError):
            return
        self.execution_metrics.observe_duration((updated.duration_ms or 0) / 1000, updated.status)
        await self.events.append(updated.task_id, "interrupted", message="服务关闭超出宽限期，任务被中断")

    async def submit_parse(self, file_id: str, goal: str | None, data_id: str | None,
                           parse_mode: str = "auto",
                           filename: str | None = None, content_type: str | None = None,
                           media_options: dict | None = None) -> TaskSubmitResponse:
        await self.start()
        async with self._admission_lock:
            if not self._accepting:
                raise RuntimeError("任务服务正在关闭")
            queue_depth = self._queue.qsize()
            if queue_depth >= self.max_queue_size:
                self.execution_metrics.record_queue_rejection("full")
                raise TaskQueueFullError(queue_depth, self.max_queue_size)
            record = TaskRecord(task_id=new_id("task"), file_id=file_id, filename=filename, content_type=content_type,
                                goal=goal, parse_mode=parse_mode, data_id=data_id, media_options=media_options)
            persisted = False
            try:
                await self.repository.create(record)
                persisted = True
                await self.events.append(record.task_id, "created", message="任务已创建")
                await self.events.append(record.task_id, "queued", message="任务已进入队列")
                self._queue.put_nowait(record.task_id)
            except BaseException:
                if persisted:
                    try:
                        await self.repository.delete(record.task_id)
                    except Exception:
                        logger.warning("Failed to roll back task record %s", record.task_id, exc_info=True)
                    try:
                        await self.events.delete(record.task_id)
                    except Exception:
                        logger.warning("Failed to roll back task events %s", record.task_id, exc_info=True)
                raise
            return TaskSubmitResponse(
                task_id=record.task_id, file_id=file_id, status="queued", queue_position=self._queue.qsize(),
                created_at=record.created_at,
                links={"self": f"/api/v1/tasks/{record.task_id}", "file": f"/api/v1/files/{file_id}/content"},
            )

    async def get(self, task_id: str) -> TaskRecord | None:
        return await self.repository.get(task_id)

    async def list(self, status: str | None = None, query: str | None = None, limit: int = 50, cursor: str | None = None,
                   sort: str = "created_desc", file_type: str | None = None, provider: str | None = None,
                   error_code: str | None = None, created_after: datetime | None = None,
                   created_before: datetime | None = None) -> tuple[list[TaskRecord], str | None]:
        records = await self.repository.list()
        if status:
            records = [record for record in records if record.status == status]
        if file_type:
            suffix = file_type.casefold().lstrip(".")
            records = [record for record in records if self._file_type(record) == suffix]
        if provider:
            needle = provider.casefold()
            records = [record for record in records if any(needle in item.casefold() for item in self._providers(record))]
        if error_code:
            records = [record for record in records if self._error_code(record) == error_code]
        if created_after:
            lower = created_after.replace(tzinfo=timezone.utc) if created_after.tzinfo is None else created_after
            records = [record for record in records if record.created_at >= lower]
        if created_before:
            upper = created_before.replace(tzinfo=timezone.utc) if created_before.tzinfo is None else created_before
            records = [record for record in records if record.created_at <= upper]
        if query:
            needle = query.casefold()
            records = [record for record in records if needle in record.task_id.casefold() or needle in record.file_id.casefold() or needle in (record.data_id or "").casefold()
                       or needle in self._filename(record).casefold()]
        records.sort(key=lambda item: (item.created_at, item.task_id), reverse=sort != "created_asc")
        if cursor:
            position = next((index for index, record in enumerate(records) if record.task_id == cursor), None)
            # A cursor must refer to an item in this exact filtered sequence; never fall back to page one.
            records = records[position + 1:] if position is not None else []
        items = records[:limit]
        return items, items[-1].task_id if len(records) > len(items) else None

    @staticmethod
    def _document(record: TaskRecord) -> dict:
        return record.result.document if record.result and isinstance(record.result.document, dict) else {}

    @classmethod
    def _filename(cls, record: TaskRecord) -> str:
        if record.filename:
            return record.filename
        source = cls._document(record).get("source_file")
        return str(source.get("filename") or "") if isinstance(source, dict) else ""

    @classmethod
    def _file_type(cls, record: TaskRecord) -> str:
        filename = cls._filename(record)
        return filename.rsplit(".", 1)[-1].casefold() if "." in filename else str(cls._document(record).get("document_type") or "").casefold()

    @staticmethod
    def _providers(record: TaskRecord) -> list[str]:
        provenance = record.result.provenance if record.result else {}
        chain = provenance.get("provider_chain") if isinstance(provenance, dict) else []
        return [str(item) for item in chain] if isinstance(chain, list) else []

    @staticmethod
    def _error_code(record: TaskRecord) -> str | None:
        error = record.error or (record.result.error if record.result else None)
        return str(error.get("code")) if isinstance(error, dict) and error.get("code") else None

    async def retry(self, task_id: str) -> TaskSubmitResponse | None:
        record = await self.get(task_id)
        if record is None or record.status not in TERMINAL_STATUSES:
            return None
        submitted = await self.submit_parse(record.file_id, record.goal, record.data_id, record.parse_mode,
                                            record.filename, record.content_type,
                                            media_options=record.media_options.model_dump() if record.media_options else None)
        created = await self.get(submitted.task_id)
        if created:
            await self.repository.update(created.task_id, created.revision, lambda item: setattr(item, "retry_of", task_id))
        return submitted

    async def delete(self, task_id: str) -> bool:
        record = await self.get(task_id)
        if record is None:
            return False
        if record.status not in TERMINAL_STATUSES:
            raise ValueError("active_task_cannot_delete")
        await self.repository.delete(task_id)
        await self.events.delete(task_id)
        # Storage reclamation must not fail the delete: the task record is already
        # gone, so a leftover directory is a janitor concern, not a client error.
        try:
            await self.reclaimer.reclaim_task(record)
        except Exception:
            logger.warning("Failed to reclaim storage for deleted task %s", task_id, exc_info=True)
        return True

    async def cancel(self, task_id: str) -> TaskRecord | None:
        record = await self.get(task_id)
        if record is None:
            return None
        if record.status == "queued":
            updated = await self.repository.update(task_id, record.revision, self._cancel_now)
            await self.events.append(task_id, "cancelled", message="任务已取消")
            return updated
        if record.status in {"planning", "running"}:
            updated = await self.repository.update(task_id, record.revision, self._request_cancel)
            marker = self.repository.root.parent / "artifacts" / task_id / ".excel-cancel"
            marker.parent.mkdir(parents=True, exist_ok=True)
            marker.touch()
            await self.events.append(task_id, "cancel.requested", message="已请求取消任务")
            return updated
        return record

    @staticmethod
    def _cancel_now(record: TaskRecord) -> None:
        record.status = "cancelled"
        record.cancel_requested = True
        record.finished_at = utc_now()
        record.duration_ms = int((record.finished_at - record.created_at).total_seconds() * 1000)

    @staticmethod
    def _request_cancel(record: TaskRecord) -> None:
        record.status = "cancelling"
        record.cancel_requested = True

    async def metrics(self) -> TaskMetrics:
        records = await self.repository.list()
        return TaskMetrics(
            queued_tasks=sum(record.status == "queued" for record in records),
            running_tasks=sum(record.status in {"planning", "running", "cancelling"} for record in records),
            completed_tasks=sum(record.status in TERMINAL_STATUSES for record in records),
            max_concurrent_executions=self.max_concurrent_executions,
            max_queue_size=self.max_queue_size,
        )

    async def _worker(self, _: int) -> None:
        while True:
            task_id = await self._queue.get()
            record: TaskRecord | None = None
            try:
                if task_id is None:
                    return
                async with self._dispatch_lock:
                    if not self._stopping:
                        record = await self.get(task_id)
                        if record is not None and record.status == "queued":
                            self._active_task_ids.add(task_id)
                if record is not None and record.status == "queued" and task_id in self._active_task_ids:
                    await self._execute(record)
            finally:
                if task_id is not None:
                    self._active_task_ids.discard(task_id)
                self._queue.task_done()

    async def _transition(self, record: TaskRecord, status: str) -> TaskRecord:
        def mutate(current: TaskRecord) -> None:
            current.status = status  # type: ignore[assignment]
            if status == "planning":
                current.started_at = utc_now()
        updated = await self.repository.update(record.task_id, record.revision, mutate)
        if status == "planning":
            await self.events.append(record.task_id, "planning.started", message="开始规划解析任务")
            if updated.started_at is not None:
                self.execution_metrics.observe_queue_wait((updated.started_at - updated.created_at).total_seconds())
        elif status == "running":
            await self.events.append(record.task_id, "step.started", message="开始执行解析", step="parse")
        return updated

    async def _execute(self, record: TaskRecord) -> None:
        try:
            record = await self._transition(record, "planning")
            if record.cancel_requested:
                await self.repository.update(record.task_id, record.revision, self._cancel_now)
                return
            record = await self._transition(record, "running")
            started = time.perf_counter()
            envelope = await asyncio.wait_for(self.runner(record), timeout=self.default_timeout_seconds)
            current = await self.get(record.task_id)
            if current is None or current.status in TERMINAL_STATUSES:
                return
            def complete(value: TaskRecord) -> None:
                if value.cancel_requested:
                    self._cancel_now(value)
                    self._discard_excel_outputs(value)
                    return
                value.result = envelope
                value.warnings = envelope.warnings
                value.error = envelope.error
                value.status = envelope.status
                value.finished_at = utc_now()
                value.duration_ms = int((time.perf_counter() - started) * 1000)
            completed = await self.repository.update(current.task_id, current.revision, complete)
            self.execution_metrics.observe_duration((completed.duration_ms or 0) / 1000, completed.status)
            await self.events.append(completed.task_id, "step.finished", message="解析执行结束", step="parse",
                                     details={"status": completed.status})
            for warning in completed.warnings:
                await self.events.append(completed.task_id, "warning", message=warning)
            await self.events.append(completed.task_id, completed.status, message="任务已结束")
        except TimeoutError:
            await self._fail(record.task_id, "task_timeout", f"任务超过 {self.default_timeout_seconds} 秒")
        except Exception as exc:
            await self._fail(record.task_id, "task_execution_failed", str(exc))

    def _discard_excel_outputs(self, record: TaskRecord) -> None:
        """Legacy name retained; cleanup now covers every file-backed result."""
        task_root = self.repository.root.parent / "artifacts" / record.task_id
        from app.skills.excel.process import remove_excel_outputs
        from app.tasks.result_store import remove_file_result
        remove_excel_outputs(task_root / "files")
        remove_file_result(task_root / "files")
        workspace = task_root / "files"
        if workspace.resolve().parent == task_root.resolve() and workspace.is_dir() and not workspace.is_symlink():
            # Every file in this directory is task-owned; uploads live in a separate root.
            import shutil
            shutil.rmtree(workspace)
        manifest = task_root / "manifest.json"
        if manifest.resolve().parent == task_root.resolve():
            manifest.unlink(missing_ok=True)

    async def _fail(self, task_id: str, code: str, message: str) -> None:
        current = await self.get(task_id)
        if current is None or current.status in TERMINAL_STATUSES:
            return
        self._discard_excel_outputs(current)
        def fail(record: TaskRecord) -> None:
            record.status = "failed"
            record.error = ProviderError(code=code, message=message, retryable=False).model_dump()
            record.finished_at = utc_now()
            record.duration_ms = int((record.finished_at - (record.started_at or record.created_at)).total_seconds() * 1000)
        failed = await self.repository.update(current.task_id, current.revision, fail)
        self.execution_metrics.observe_duration((failed.duration_ms or 0) / 1000, failed.status)
        await self.events.append(task_id, "failed", message=message, details={"error_code": code})

    async def _cleanup_loop(self) -> None:
        while True:
            await asyncio.sleep(self.cleanup_interval_seconds)
            cutoff = utc_now() - timedelta(seconds=self.result_ttl_seconds)
            for record in await self.repository.list():
                if record.status in TERMINAL_STATUSES and record.finished_at and record.finished_at < cutoff:
                    await self.repository.delete(record.task_id)
                    await self.events.delete(record.task_id)
                    try:
                        await self.reclaimer.reclaim_task(record)
                    except Exception:
                        logger.warning("Failed to reclaim expired task %s", record.task_id, exc_info=True)
            # Recover directories left behind by interrupted deletes or crashes.
            try:
                await self.reclaimer.sweep_orphans()
            except Exception:
                logger.warning("Orphan storage sweep failed", exc_info=True)


# v0.8.0 intentionally removes the in-memory/callback implementation.
InMemoryTaskManager = PersistentTaskManager
