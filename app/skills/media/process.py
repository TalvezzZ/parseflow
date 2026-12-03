"""Bounded, cancellable FFmpeg subprocess execution."""
from __future__ import annotations

import asyncio
import shutil
import time
from pathlib import Path


class MediaProcessError(ValueError):
    def __init__(self, code: str, message: str):
        self.code = code
        super().__init__(message)


async def _stop(process: asyncio.subprocess.Process) -> None:
    if process.returncode is not None:
        return
    try:
        process.terminate()
    except ProcessLookupError:
        pass
    try:
        await asyncio.wait_for(process.wait(), timeout=0.5)
    except TimeoutError:
        try:
            process.kill()
        except ProcessLookupError:
            pass
        await process.wait()


def check_limits(root: Path, *, max_bytes: int, min_free_bytes: int, cancel_path: Path | None,
                 deadline: float) -> None:
    if cancel_path is not None and cancel_path.exists():
        raise MediaProcessError("task_cancelled", "媒体处理已取消")
    if time.monotonic() >= deadline:
        raise MediaProcessError("media_processing_timeout", "媒体处理超过总时间预算")
    if root.exists():
        total = 0
        for path in root.rglob("*"):
            if path.is_symlink():
                raise MediaProcessError("media_unsafe_output", "媒体产物不能包含符号链接")
            if path.is_file():
                total += path.stat().st_size
            if total > max_bytes:
                raise MediaProcessError("media_output_limit", "媒体产物超过输出大小预算")
    if shutil.disk_usage(root if root.exists() else root.parent).free < min_free_bytes:
        raise MediaProcessError("media_disk_space", "媒体处理剩余磁盘空间不足")


async def run_media_process(command: list[str], *, root: Path, deadline: float,
                            max_bytes: int, min_free_bytes: int = 0,
                            cancel_path: Path | None = None,
                            stdout_limit: int = 2 * 1024 * 1024) -> bytes:
    """Drain pipes concurrently; retain bounded stdout and 64KB stderr tail."""
    check_limits(root, max_bytes=max_bytes, min_free_bytes=min_free_bytes,
                 cancel_path=cancel_path, deadline=deadline)
    process = await asyncio.create_subprocess_exec(*command, stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    stdout, stderr = bytearray(), bytearray()

    async def drain(stream, destination: bytearray, limit: int, tail: bool = False):
        while chunk := await stream.read(16384):
            if tail:
                destination.extend(chunk)
                if len(destination) > limit:
                    del destination[:-limit]
            else:
                if len(destination) + len(chunk) > limit:
                    raise MediaProcessError("media_process_output_limit", "媒体探测输出超过大小预算")
                destination.extend(chunk)

    readers = [asyncio.create_task(drain(process.stdout, stdout, stdout_limit)),
               asyncio.create_task(drain(process.stderr, stderr, 65536, True))]
    waiter = asyncio.create_task(process.wait())
    try:
        while not waiter.done() or any(not reader.done() for reader in readers):
            await asyncio.wait((waiter, *readers), timeout=0.1, return_when=asyncio.FIRST_EXCEPTION)
            for reader in readers:
                if reader.done() and not reader.cancelled() and reader.exception() is not None:
                    raise reader.exception()
            check_limits(root, max_bytes=max_bytes, min_free_bytes=min_free_bytes,
                         cancel_path=cancel_path, deadline=deadline)
        await asyncio.gather(*readers)
        check_limits(root, max_bytes=max_bytes, min_free_bytes=min_free_bytes,
                     cancel_path=cancel_path, deadline=deadline)
        if process.returncode:
            message = stderr.decode("utf-8", errors="replace").strip()[-4096:]
            raise MediaProcessError("media_process_failed", message or "媒体子进程执行失败")
        return bytes(stdout)
    finally:
        await _stop(process)
        for task in (*readers, waiter):
            if not task.done():
                task.cancel()
        await asyncio.gather(*readers, waiter, return_exceptions=True)
