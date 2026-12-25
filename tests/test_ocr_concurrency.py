from __future__ import annotations

import asyncio
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from PIL import Image

from app.documents.models import FileInput, ParseContext
from app.skills.image_ocr import PaddleOcrImageProvider
from app.skills.pdf.adapters.paddle_ocr import PaddleOcrPdfProvider
from app.skills.inference_pool import ModelPool


def context(source: Path, output: Path | None = None):
    return ParseContext(file=FileInput(file_id="pool-test", path=str(source)),
                        metadata={"artifact_dir": str(output)} if output else {})


class TrackingFactory:
    def __init__(self, capacity: int, *, barrier: bool = True):
        self.lock = threading.Lock()
        self.barrier = threading.Barrier(capacity) if barrier else None
        self.active = 0
        self.peak = 0
        self.created = 0
        self.instance_active = set()
        self.finished = 0

    def __call__(self):
        owner = self
        with owner.lock:
            owner.created += 1
            identity = owner.created

        class Recognizer:
            def predict(self, path):
                with owner.lock:
                    assert identity not in owner.instance_active
                    owner.instance_active.add(identity)
                    owner.active += 1
                    owner.peak = max(owner.peak, owner.active)
                try:
                    if owner.barrier:
                        owner.barrier.wait(timeout=4)
                    # A lazy generator's inference stays protected until consumed.
                    time.sleep(.025)
                    with Image.open(path) as page:
                        value = str(page.getpixel((0, 0))[0])
                    yield {"rec_texts": [value], "rec_scores": [.99], "rec_boxes": [[0, 0, 2, 2]]}
                    time.sleep(.01)
                finally:
                    with owner.lock:
                        owner.instance_active.remove(identity)
                        owner.active -= 1
                        owner.finished += 1
        return Recognizer()


@pytest.mark.asyncio
async def test_eight_image_requests_use_exclusive_independent_models(tmp_path):
    source = tmp_path / "image.png"
    Image.new("RGB", (10, 10), (77, 0, 0)).save(source)
    factory = TrackingFactory(8)
    pool = ModelPool(factory, capacity=8)
    provider = PaddleOcrImageProvider(model_pool=pool, model_concurrency=8)
    results = await asyncio.gather(*(provider.parse(context(source)) for _ in range(8)))
    assert all(result.status == "success" for result in results)
    assert factory.peak == factory.created == 8
    assert factory.finished == 8 and not factory.instance_active
    assert pool.snapshot()["idle"] == 8
    factory.barrier = None
    await provider.parse(context(source))
    assert factory.created == 8


def test_pdf_pages_run_concurrently_but_results_stay_in_source_order(tmp_path):
    source = tmp_path / "source.pdf"
    source.write_bytes(b"fake")
    factory = TrackingFactory(8)
    pool = ModelPool(factory, capacity=8)
    rendered = 0
    maximum_lead = 0
    deleted = []

    def renderer(*args):
        nonlocal rendered, maximum_lead
        reused = tmp_path / "renderer-reuses.png"
        for page in range(1, 9):
            Image.new("RGB", (10 + page, 12), (page, 0, 0)).save(reused)
            rendered += 1
            maximum_lead = max(maximum_lead, rendered - factory.finished)
            try:
                yield page, reused
            finally:
                reused.unlink(missing_ok=True)
                deleted.append(page)

    provider = PaddleOcrPdfProvider(model_pool=pool, model_concurrency=8, page_concurrency=8, renderer=renderer)
    result = provider._parse_sync(context(source, tmp_path / "out"))
    assert result.status == "success", result.error
    assert factory.peak == 8
    assert [page.text for page in result.document.pages] == [str(page) for page in range(1, 9)]
    assert [page.width for page in result.document.pages] == list(range(11, 19))
    assert maximum_lead <= 8
    assert deleted == list(range(1, 9))
    for number in range(1, 9):
        with Image.open(tmp_path / "out" / "ocr-pages" / f"ocr-page-{number:04d}.png") as preview:
            assert preview.getpixel((0, 0))[0] == number


def test_pdf_renderer_never_spools_more_than_bounded_pending_pages(tmp_path):
    source = tmp_path / "source.pdf"
    source.write_bytes(b"fake")
    factory = TrackingFactory(2, barrier=False)
    pool = ModelPool(factory, capacity=2)
    leads = []

    def renderer(*args):
        for page in range(1, 11):
            path = tmp_path / "reused.png"
            Image.new("RGB", (8, 8), (page, 0, 0)).save(path)
            leads.append(page - factory.finished)
            try:
                yield page, path
            finally:
                path.unlink(missing_ok=True)

    result = PaddleOcrPdfProvider(renderer=renderer, model_pool=pool, model_concurrency=2,
                                 page_concurrency=8)._parse_sync(context(source))
    assert result.status == "success", result.error
    assert max(leads) <= 2
    assert [page.text for page in result.document.pages] == list(map(str, range(1, 11)))


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["image", "pdf"])
async def test_cancel_waits_for_native_inference_before_returning_and_no_later_writes(tmp_path, kind):
    entered = threading.Event()
    release = threading.Event()
    finished = threading.Event()
    source = tmp_path / "image.png"
    Image.new("RGB", (10, 10)).save(source)

    class Blocking:
        def predict(self, path):
            entered.set()
            assert release.wait(timeout=5)
            finished.set()
            yield {"rec_texts": ["done"], "rec_boxes": [[0, 0, 2, 2]]}

    pool = ModelPool(Blocking, capacity=1)
    if kind == "image":
        provider = PaddleOcrImageProvider(model_pool=pool)
    else:
        provider = PaddleOcrPdfProvider(model_pool=pool, renderer=lambda *args: [(1, source)])
    output = tmp_path / "out"
    task = asyncio.create_task(provider.parse(context(source, output)))
    assert await asyncio.to_thread(entered.wait, 2)
    task.cancel()
    await asyncio.sleep(.03)
    assert not task.done()  # A native call is joined, never falsely reported stopped.
    task.cancel()
    await asyncio.sleep(.01)
    assert not task.done()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert finished.is_set()
    before = list(output.rglob("*")) if output.exists() else []
    await asyncio.sleep(.04)
    assert (list(output.rglob("*")) if output.exists() else []) == before
    assert not list(output.rglob("*.png")) if output.exists() else True
    assert pool.snapshot()["active"] == 0


@pytest.mark.parametrize("kind", ["image", "pdf"])
def test_provider_recreates_closed_private_pool(tmp_path, kind):
    source = tmp_path / "image.png"
    Image.new("RGB", (8, 8), (3, 0, 0)).save(source)
    factory = TrackingFactory(1, barrier=False)
    kwargs = {"ocr_factory": factory}
    provider = PaddleOcrImageProvider(**kwargs) if kind == "image" else PaddleOcrPdfProvider(
        **kwargs, renderer=lambda *args: [(1, source)])
    first = provider._parse_sync(context(source))
    assert first.status == "success"
    previous = provider._get_ocr_pool()
    previous.close()
    second = provider._parse_sync(context(source))
    assert second.status == "success"
    assert provider._get_ocr_pool() is not previous
    assert factory.created == 2


def test_pdf_and_image_production_providers_share_configuration_pool():
    from app.skills.inference_pool import close_model_pools
    close_model_pools()
    try:
        image = PaddleOcrImageProvider(model_concurrency=8, cpu_threads=2)
        pdf = PaddleOcrPdfProvider(model_concurrency=8, cpu_threads=2)
        assert image._get_ocr_pool() is pdf._get_ocr_pool()
        previous = image._get_ocr_pool()
        close_model_pools()
        assert image._get_ocr_pool() is not previous
        assert image._get_ocr_pool() is pdf._get_ocr_pool()
    finally:
        close_model_pools()


def test_pdfium_native_operations_are_serialized_without_locking_yields(tmp_path, monkeypatch):
    import sys
    from types import SimpleNamespace
    state = {"active": 0, "peak": 0}
    guard = threading.Lock()

    def native():
        with guard:
            state["active"] += 1
            state["peak"] = max(state["peak"], state["active"])
        time.sleep(.002)
        with guard:
            state["active"] -= 1

    class Bitmap:
        def to_pil(self):
            native()
            return Image.new("RGB", (8, 8))
        def close(self):
            native()

    class Page:
        def get_size(self):
            native()
            return 8, 8
        def render(self, **kwargs):
            native()
            return Bitmap()
        def close(self):
            native()

    class Document:
        def __init__(self, path):
            native()
        def __len__(self):
            native()
            return 1
        def __getitem__(self, index):
            native()
            return Page()
        def close(self):
            native()

    monkeypatch.setitem(sys.modules, "pypdfium2", SimpleNamespace(PdfDocument=Document))
    yielded = threading.Barrier(4)
    def render(index):
        output = tmp_path / str(index)
        output.mkdir()
        generator = PaddleOcrPdfProvider(render_scale=1)._render_pages(tmp_path / "fake.pdf", output)
        _, path = next(generator)
        assert path.is_file()
        yielded.wait(timeout=3)  # Would deadlock if the PDFium lock spanned yield.
        generator.close()
        assert not path.exists()
    with ThreadPoolExecutor(max_workers=4) as workers:
        list(workers.map(render, range(4)))
    assert state["peak"] == 1


def test_injected_singleton_factories_use_private_serial_pools(tmp_path):
    source = tmp_path / "image.png"
    Image.new("RGB", (8, 8)).save(source)
    active = 0
    lock = threading.Lock()

    class Singleton:
        def predict(self, path):
            nonlocal active
            with lock:
                active += 1
                assert active == 1
            try:
                time.sleep(.01)
                yield {"rec_texts": ["private"], "rec_boxes": []}
            finally:
                with lock:
                    active -= 1

    singleton = Singleton()
    provider = PaddleOcrImageProvider(ocr_factory=lambda: singleton)
    with ThreadPoolExecutor(max_workers=8) as workers:
        results = list(workers.map(lambda _: provider._parse_sync(context(source)), range(8)))
    assert all(result.status == "success" for result in results)
    assert provider._get_ocr_pool().snapshot()["capacity"] == 1
