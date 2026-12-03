from __future__ import annotations

import asyncio
import sys
import time
from pathlib import Path

import pytest

from app.skills.media.process import MediaProcessError, run_media_process


@pytest.mark.asyncio
async def test_process_cancellation_kills_and_reaps(tmp_path: Path, monkeypatch):
    original = asyncio.create_subprocess_exec
    child = None
    async def launch(*args, **kwargs):
        nonlocal child
        child = await original(*args, **kwargs)
        return child
    monkeypatch.setattr(asyncio, "create_subprocess_exec", launch)
    task = asyncio.create_task(run_media_process([sys.executable, "-c", "import time; time.sleep(60)"],
        root=tmp_path, deadline=time.monotonic()+30, max_bytes=100000))
    for _ in range(100):
        if child:
            break
        await asyncio.sleep(.01)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert child.returncode is not None


@pytest.mark.asyncio
async def test_process_marker_cancel_and_timeout(tmp_path: Path):
    marker = tmp_path / "cancel"
    task = asyncio.create_task(run_media_process([sys.executable, "-c", "import time; time.sleep(60)"],
        root=tmp_path, deadline=time.monotonic()+30, max_bytes=100000, cancel_path=marker))
    await asyncio.sleep(.05)
    marker.touch()
    with pytest.raises(MediaProcessError) as failure:
        await task
    assert failure.value.code == "task_cancelled"
    marker.unlink()
    with pytest.raises(MediaProcessError) as failure:
        await run_media_process([sys.executable, "-c", "import time; time.sleep(60)"], root=tmp_path,
            deadline=time.monotonic()+.1, max_bytes=100000)
    assert failure.value.code == "media_processing_timeout"


@pytest.mark.asyncio
async def test_process_bounds_stdout_and_stderr(tmp_path: Path):
    with pytest.raises(MediaProcessError) as failure:
        await run_media_process([sys.executable, "-c", "import sys; sys.stdout.write('x'*10000)"],
            root=tmp_path, deadline=time.monotonic()+5, max_bytes=100000, stdout_limit=1024)
    assert failure.value.code == "media_process_output_limit"
    with pytest.raises(MediaProcessError) as failure:
        await run_media_process([sys.executable, "-c", "import sys; sys.stderr.write('x'*1000000+'TAIL'); sys.exit(1)"],
            root=tmp_path, deadline=time.monotonic()+5, max_bytes=100000)
    assert str(failure.value).endswith("TAIL")
    assert len(str(failure.value)) <= 4096


@pytest.mark.asyncio
async def test_process_monitors_output_and_disk(tmp_path: Path):
    script = "import pathlib,time; pathlib.Path('large').write_bytes(b'x'*10000); time.sleep(60)"
    script = script.replace("'large'", repr(str(tmp_path / "large")))
    with pytest.raises(MediaProcessError) as failure:
        await run_media_process([sys.executable, "-c", script], root=tmp_path,
            deadline=time.monotonic()+5, max_bytes=1024)
    assert failure.value.code == "media_output_limit"
    with pytest.raises(MediaProcessError) as failure:
        await run_media_process([sys.executable, "-c", "pass"], root=tmp_path,
            deadline=time.monotonic()+5, max_bytes=100000, min_free_bytes=10**30)
    assert failure.value.code == "media_disk_space"
