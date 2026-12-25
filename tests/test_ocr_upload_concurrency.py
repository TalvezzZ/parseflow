from __future__ import annotations

import asyncio
import io
import threading
from types import SimpleNamespace

import httpx
import pytest
from PIL import Image


@pytest.mark.asyncio
async def test_eight_uploaded_images_overlap_in_both_model_pools(monkeypatch):
    """Exercise upload->task workers->providers->pools, not merely a thread helper."""
    import sys
    from app import main
    from app.skills.inference_pool import close_model_pools, get_model_pool
    from app.skills.image_ocr import PaddleOcrImageProvider

    close_model_pools()
    barriers = {kind: threading.Barrier(8, timeout=15) for kind in ("ocr", "layout")}
    lock = threading.Lock()
    counts = {kind: {"active": 0, "peak": 0, "created": 0} for kind in barriers}

    class Predictor:
        def __init__(self, kind):
            self.kind, self.busy = kind, False
            with lock:
                counts[kind]["created"] += 1
        def predict_iter(self, path, **kwargs):
            with lock:
                assert not self.busy, "one instance received overlapping calls"
                self.busy = True
                counts[self.kind]["active"] += 1
                counts[self.kind]["peak"] = max(counts[self.kind]["peak"], counts[self.kind]["active"])
            try:
                barriers[self.kind].wait()
                if self.kind == "ocr":
                    with Image.open(path) as image:
                        index = image.getpixel((0, 0))[0]
                    yield {"rec_texts": [f"document-{index}"], "rec_scores": [.99], "rec_boxes": [[0, 0, 20, 10]]}
                else:
                    yield {"boxes": [{"label": "image", "score": .99, "coordinate": [10, 10, 30, 30]}]}
            finally:
                with lock:
                    self.busy = False
                    counts[self.kind]["active"] -= 1
        def predict(self, path, **kwargs):
            return self.predict_iter(path, **kwargs)

    monkeypatch.setitem(sys.modules, "paddleocr", SimpleNamespace(
        PaddleOCR=lambda **kwargs: Predictor("ocr"), LayoutDetection=lambda **kwargs: Predictor("layout")))
    # This fixture injects fake modules into this interpreter to test pool overlap.
    provider = PaddleOcrImageProvider(model_concurrency=8, cpu_threads=2, layout_enabled=True,
                                     process_enabled=False)
    providers = main.registry.get("image.parse").providers
    monkeypatch.setitem(providers._providers, "image.ocr.paddle", provider)
    assert main.task_manager.max_concurrent_executions >= 8
    identities = []
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app), base_url="http://testserver") as client:
        try:
            for index in range(8):
                buffer = io.BytesIO()
                Image.new("RGB", (50, 50), (index, 100, 150)).save(buffer, format="PNG")
                response = await client.post("/api/v1/tasks/parse", files={"file": (f"image-{index}.png", buffer.getvalue(), "image/png")})
                assert response.status_code == 202, response.text
                identities.append(response.json()["task_id"])
            tasks = []
            for _ in range(1000):
                tasks = [(await client.get(f"/api/v1/tasks/{identity}")).json() for identity in identities]
                if all(task["status"] in {"succeeded", "partial", "failed", "cancelled"} for task in tasks):
                    break
                await asyncio.sleep(.02)
            assert all(task["status"] == "succeeded" for task in tasks), tasks
            for index, task in enumerate(tasks):
                document = task["result"]["document"]
                assert f"document-{index}" in document["representations"]["plain_text"]
                assert len(document["images"]) == 1
            assert counts["ocr"]["peak"] == counts["layout"]["peak"] == 8
            assert counts["ocr"]["created"] == counts["layout"]["created"] == 8
        finally:
            for barrier in barriers.values():
                barrier.abort()
            for identity in identities:
                await client.delete(f"/api/v1/tasks/{identity}")
            close_model_pools()
