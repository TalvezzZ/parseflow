"""Opt-in real Paddle concurrency smoke. No model downloads unless explicitly run.

Run: .venv/bin/python -m scripts.benchmark_ocr_concurrency --concurrency 8 --layout
This creates independent model instances, so ensure sufficient RAM/VRAM first.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import platform
import tempfile
import threading
import time
from contextlib import contextmanager
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

from app.documents.models import FileInput, ParseContext
from app.skills.image_ocr import PaddleOcrImageProvider
from app.skills.inference_pool import get_model_pool, close_model_pools


def warm_pool(pool, count: int):
    # Hold distinct leases until all instances exist, then return them to the pool.
    # This is setup, outside measured inference; no synthetic delay is added to inference.
    barrier = threading.Barrier(count, timeout=180)
    def occupy(_):
        try:
            with pool.lease():
                barrier.wait()
        except BaseException:
            barrier.abort()
            raise
    with ThreadPoolExecutor(max_workers=count) as executor:
        list(executor.map(occupy, range(count)))


async def run(count: int, layout: bool, threads: int):
    provider = PaddleOcrImageProvider(model_concurrency=count, cpu_threads=threads, layout_enabled=layout)
    cold = time.perf_counter()
    pool = provider._get_ocr_pool()
    await asyncio.to_thread(warm_pool, pool, count)
    layout_pool = None
    if layout:
        from paddleocr import LayoutDetection
        key = ("layout", "cpu", "PP-DocLayout-M", threads, count)
        layout_pool = get_model_pool(key, lambda: LayoutDetection(model_name="PP-DocLayout-M", device="cpu", cpu_threads=threads), count)
        await asyncio.to_thread(warm_pool, layout_pool, count)
    setup_seconds = time.perf_counter() - cold
    observations = {}
    for name, measured_pool in (("ocr", pool), ("layout", layout_pool)):
        if measured_pool is None:
            continue
        state = {"active": 0, "peak": 0, "instances": set()}
        observations[name] = state
        guard = threading.Lock()
        original_lease = measured_pool.lease
        @contextmanager
        def observed_lease(cancel=None, *, original=original_lease, counters=state, mutex=guard):
            with original(cancel=cancel) as model:
                with mutex:
                    if id(model) in counters["instances"]:
                        raise RuntimeError("predictor leased concurrently twice")
                    counters["instances"].add(id(model))
                    counters["active"] += 1
                    counters["peak"] = max(counters["peak"], counters["active"])
                try:
                    yield model
                finally:
                    with mutex:
                        counters["instances"].remove(id(model))
                        counters["active"] -= 1
        measured_pool.lease = observed_lease
    with tempfile.TemporaryDirectory(prefix="parseflow-ocr-concurrency-") as directory:
        root = Path(directory)
        paths = []
        for index in range(count):
            path = root / f"input-{index}.png"
            with Image.new("RGB", (1000, 500), "white") as image:
                draw = ImageDraw.Draw(image)
                try:
                    font = ImageFont.truetype("/System/Library/Fonts/Supplemental/Arial.ttf", 46)
                except OSError:
                    font = ImageFont.load_default(size=46)
                draw.text((50, 50), f"DOCUMENT {index} TEST PAGE", fill="black", font=font)
                draw.text((50, 150), "Concurrent OCR extraction 12345", fill="black", font=font)
                draw.rectangle((50, 260, 450, 460), fill=(45, 115, 175))
                image.save(path)
            paths.append(path)
        started = time.perf_counter()
        results = await asyncio.gather(*(provider.parse(ParseContext(file=FileInput(file_id=f"bench-{index}", path=str(path)),
            metadata={"artifact_dir": str(root / f"out-{index}")})) for index, path in enumerate(paths)))
        elapsed = time.perf_counter() - started
        correct = []
        for index, result in enumerate(results):
            text = result.document.representations.get("plain_text", "") if result.document else ""
            correct.append({"index": index, "status": result.status, "has_own_document_marker": f"DOCUMENT {index}" in text,
                            "text": text[:300], "warnings": result.warnings, "error": result.error.model_dump() if result.error else None})
        try:
            import resource
            rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
            rss_bytes = rss if platform.system() == "Darwin" else rss * 1024
        except ImportError:
            rss_bytes = None
        report = {"concurrency": count, "cpu_threads_per_instance": threads, "layout": layout,
                  "setup_seconds": round(setup_seconds, 3), "inference_seconds": round(elapsed, 3),
                  "peak_process_rss_bytes": rss_bytes, "ocr_pool": pool.snapshot(),
                  "inference_peak_active": {name: state["peak"] for name, state in observations.items()},
                  "layout_pool": layout_pool.snapshot() if layout_pool else None, "results": correct}
        print(json.dumps(report, ensure_ascii=False), flush=True)
        if any(item["status"] != "success" or not item["has_own_document_marker"] for item in correct):
            raise RuntimeError("Concurrency smoke did not produce all expected document markers")
    close_model_pools()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--concurrency", type=int, choices=range(1, 9), default=4)
    parser.add_argument("--cpu-threads", type=int, default=2)
    parser.add_argument("--layout", action="store_true")
    args = parser.parse_args()
    asyncio.run(run(args.concurrency, args.layout, args.cpu_threads))
