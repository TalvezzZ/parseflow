from io import BytesIO

import pytest
from starlette.datastructures import UploadFile

from app.config import Settings
from app.files import LocalFileStore, VIDEO_SUFFIXES


@pytest.mark.asyncio
async def test_video_upload_has_independent_streaming_budget(tmp_path):
    store = LocalFileStore(str(tmp_path), 1, ".mp4,.mkv,.pdf,.mp3", video_max_size_mb=2)
    # Scale budgets in test: exercise format policy and exact boundary without writing500MB.
    accepted = await store.save(UploadFile(BytesIO(b"x" * (2 * 1024 * 1024)), filename="sample.MP4"))
    assert accepted.size_bytes == 2 * 1024 * 1024
    with pytest.raises(ValueError, match="2 MB"):
        await store.save(UploadFile(BytesIO(b"x" * (2 * 1024 * 1024 + 1)), filename="large.mkv"))
    for filename in ("other.pdf", "other.mp3"):
        with pytest.raises(ValueError, match="1 MB"):
            await store.save(UploadFile(BytesIO(b"x" * (1024 * 1024 + 1)), filename=filename))
    assert len(list(tmp_path.iterdir())) == 1


def test_video_default_is_500mb_without_raising_other_file_limits():
    settings = Settings(_env_file=None)
    assert settings.video_max_upload_size_mb == 500
    assert settings.file_max_size_mb == 100
    assert VIDEO_SUFFIXES == {".mp4", ".mov", ".mkv", ".avi", ".webm"}
