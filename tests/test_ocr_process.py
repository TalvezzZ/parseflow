from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

import pytest

from app.documents.models import FileInput, ParseContext
from app.skills.providers import ProviderResult
from app.skills import process_ocr


PROVIDER = "image.ocr.paddle"


def context(tmp_path: Path, **metadata: str) -> ParseContext:
    source = tmp_path / "source.png"
    source.write_bytes(b"input")
    workspace = tmp_path / "artifacts"
    values = {"artifact_dir": str(workspace), **metadata}
    return ParseContext(file=FileInput(file_id="ocr-test", path=str(source), filename="source.png"), metadata=values)


def child_script(mode: str) -> str:
    return f'''\
import json
import pathlib
import sys
import tempfile
import time

request_path = pathlib.Path(sys.argv[1])
response_path = pathlib.Path(sys.argv[2])
request = json.loads(request_path.read_text())
output = pathlib.Path(request["context"]["metadata"]["artifact_dir"])
mode = {mode!r}
marker = request["config"].get("marker")

if mode == "hang":
    image = output / "images" / "partial.png"
    image.parent.mkdir(parents=True, exist_ok=True)
    image.write_bytes(b"partial")
    temporary_output = pathlib.Path(tempfile.gettempdir()) / "native-page.tmp"
    temporary_output.write_bytes(b"native temporary image")
    pathlib.Path(marker).write_text(str(temporary_output))
    while True:
        time.sleep(.02)
if mode == "busy":
    deadline = time.monotonic() + .6
    value = 0
    while time.monotonic() < deadline:
        value = (value + 1) % 1000003
if mode == "crash":
    image = output / "images" / "partial.png"
    image.parent.mkdir(parents=True, exist_ok=True)
    image.write_bytes(b"partial")
    raise SystemExit(19)
if mode == "oversized":
    response_path.write_text("x" * 4096)
    raise SystemExit(0)

image = output / "images" / "crop.png"
image.parent.mkdir(parents=True, exist_ok=True)
image.write_bytes(b"png-data")
response = {{
    "status": "success",
    "provider_name": request["provider"],
    "data": {{"image_path": str(image), "page": 1}},
    "metrics": {{"child_pid": str(__import__("os").getpid())}},
}}
response_path.write_text(json.dumps(response))
'''


@pytest.fixture
def child_launcher(monkeypatch):
    original = asyncio.create_subprocess_exec
    children: list[asyncio.subprocess.Process] = []

    async def install(mode: str):
        async def launch(*args, **kwargs):
            request_path, response_path = map(str, args[-2:])
            child = await original(
                sys.executable,
                "-c",
                child_script(mode),
                request_path,
                response_path,
                **kwargs,
            )
            children.append(child)
            return child

        monkeypatch.setattr(process_ocr.asyncio, "create_subprocess_exec", launch)

    return install, children


async def wait_for_file(path: Path, timeout: float = 3.0) -> None:
    async with asyncio.timeout(timeout):
        while not path.exists():
            await asyncio.sleep(.01)


@pytest.mark.asyncio
async def test_python_bound_work_in_child_keeps_api_event_loop_responsive(tmp_path: Path, child_launcher):
    install, children = child_launcher
    await install("busy")
    context_value = context(tmp_path)
    ticks = 0
    finished = False

    async def heartbeat():
        nonlocal ticks
        while not finished:
            ticks += 1
            await asyncio.sleep(.005)

    heartbeat_task = asyncio.create_task(heartbeat())
    try:
        result = await asyncio.wait_for(
            process_ocr.parse_in_worker(context_value, PROVIDER, {}, process_concurrency=1),
            timeout=5,
        )
    finally:
        finished = True
        await heartbeat_task

    assert result.status == "success"
    assert ticks >= 20
    assert children and children[0].returncode == 0


@pytest.mark.asyncio
async def test_child_outputs_publish_atomically_and_paths_are_remapped(tmp_path: Path, child_launcher):
    install, children = child_launcher
    await install("success")
    context_value = context(tmp_path)
    workspace = Path(context_value.metadata["artifact_dir"])
    result = await process_ocr.parse_in_worker(context_value, PROVIDER, {"input": "image"})

    published_image = workspace / "images" / "crop.png"
    assert result.status == "success"
    assert result.data["image_path"] == str(published_image)
    assert published_image.read_bytes() == b"png-data"
    assert result.metrics["child_pid"] == str(children[0].pid)
    assert int(result.metrics["child_pid"]) != __import__("os").getpid()
    assert not (workspace / "request.json").exists()
    assert not (workspace / "response.json").exists()
    assert not list(tmp_path.glob(".ocr-worker-*"))
    assert context_value.metadata["artifact_dir"] == str(workspace)


@pytest.mark.asyncio
async def test_child_crash_returns_provider_error_and_discards_staging(tmp_path: Path, child_launcher):
    install, children = child_launcher
    await install("crash")
    context_value = context(tmp_path)
    workspace = Path(context_value.metadata["artifact_dir"])
    result = await process_ocr.parse_in_worker(context_value, PROVIDER, {})

    assert result.status == "failed"
    assert result.error is not None
    assert result.error.code == "ocr_worker_failed"
    assert children[0].returncode == 19
    assert not (workspace / "images").exists()
    assert not list(tmp_path.glob(".ocr-worker-*"))


@pytest.mark.asyncio
async def test_response_limit_rejects_oversized_worker_result(tmp_path: Path, child_launcher, monkeypatch):
    install, children = child_launcher
    await install("oversized")
    monkeypatch.setattr(process_ocr, "_RESPONSE_LIMIT", 256)
    context_value = context(tmp_path)
    workspace = Path(context_value.metadata["artifact_dir"])

    result = await process_ocr.parse_in_worker(context_value, PROVIDER, {})

    assert result.status == "failed"
    assert result.error is not None
    assert result.error.code == "ocr_result_limit_exceeded"
    assert children[0].returncode == 0
    assert not (workspace / "images").exists()
    assert not list(tmp_path.glob(".ocr-worker-*"))


@pytest.mark.asyncio
async def test_task_cancellation_kills_joins_child_before_cleanup(tmp_path: Path, child_launcher):
    install, children = child_launcher
    await install("hang")
    started = tmp_path / "started"
    cancelled = tmp_path / "cancel-task"
    context_value = context(tmp_path, task_cancel_path=str(cancelled))
    other_task_workspace = tmp_path / "other-task-artifacts"
    other_task_workspace.mkdir()
    other_task_file = other_task_workspace / "keep.txt"
    other_task_file.write_text("belongs to another task", encoding="utf-8")
    worker_task = asyncio.create_task(
        process_ocr.parse_in_worker(context_value, PROVIDER, {"marker": str(started)})
    )
    await wait_for_file(started)
    staging = next(tmp_path.glob(".ocr-worker-*"))
    temporary_output = Path(started.read_text(encoding="utf-8"))
    assert temporary_output.parent == staging / "tmp"
    assert temporary_output.is_file()

    worker_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await worker_task

    assert children[0].returncode is not None
    assert not (tmp_path / "artifacts" / "images").exists()
    assert other_task_file.read_text(encoding="utf-8") == "belongs to another task"
    assert not temporary_output.exists()
    assert not staging.exists()


@pytest.mark.asyncio
async def test_cancellation_during_spawn_waits_for_process_handle_before_cleanup(tmp_path: Path, monkeypatch):
    original = asyncio.create_subprocess_exec
    child: asyncio.subprocess.Process | None = None
    spawned = asyncio.Event()
    return_handle = asyncio.Event()
    started = tmp_path / "started"
    workspace = tmp_path / "artifacts"
    context_value = context(tmp_path, task_cancel_path=str(tmp_path / "cancel"))

    async def launch(*args, **kwargs):
        nonlocal child
        child = await original(
            sys.executable, "-c", child_script("hang"), str(args[-2]), str(args[-1]), **kwargs
        )
        spawned.set()
        await return_handle.wait()
        return child

    monkeypatch.setattr(process_ocr.asyncio, "create_subprocess_exec", launch)
    worker_task = asyncio.create_task(process_ocr.parse_in_worker(
        context_value, PROVIDER, {"marker": str(started)}
    ))
    await asyncio.wait_for(spawned.wait(), timeout=3)
    assert child is not None
    staging = next(tmp_path.glob(".ocr-worker-*"))
    worker_task.cancel()
    await asyncio.sleep(.05)
    assert not worker_task.done()
    assert child.returncode is None
    assert staging.exists()

    return_handle.set()
    with pytest.raises(asyncio.CancelledError):
        await worker_task
    assert child.returncode is not None
    assert not staging.exists()
    assert not (workspace / "images").exists()


@pytest.mark.asyncio
async def test_cancelled_while_waiting_for_capacity_does_not_spawn_another_child(tmp_path: Path, child_launcher):
    install, children = child_launcher
    await install("hang")
    first_started = tmp_path / "first-started"
    first_root = tmp_path / "first"
    first_root.mkdir()
    first_cancel = first_root / "cancel-first"
    first_context = context(first_root, task_cancel_path=str(first_cancel))
    first = asyncio.create_task(
        process_ocr.parse_in_worker(first_context, PROVIDER, {"marker": str(first_started)}, process_concurrency=1)
    )
    await wait_for_file(first_started)

    second_root = tmp_path / "second"
    second_root.mkdir()
    second_started = second_root / "should-not-start"
    second_cancel = second_root / "cancel-second"
    second_context = context(second_root, task_cancel_path=str(second_cancel))
    second = asyncio.create_task(
        process_ocr.parse_in_worker(second_context, PROVIDER, {"marker": str(second_started)}, process_concurrency=1)
    )
    await asyncio.sleep(.1)
    assert len(children) == 1
    second_cancel.touch()
    result = await asyncio.wait_for(second, timeout=2)

    assert result.status == "failed"
    assert result.error is not None and result.error.code == "task_cancelled"
    assert len(children) == 1
    assert not second_started.exists()
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first
    assert children[0].returncode is not None
