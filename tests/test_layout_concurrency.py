from concurrent.futures import ThreadPoolExecutor
import threading
import time

import pytest
from PIL import Image

from app.skills.inference_pool import InferenceCancelled, ModelPool
from app.skills.layout_images import LayoutImageExtractor


class Detector:
    def __init__(self, monitor, barrier=None, fail=False):
        self.monitor, self.barrier, self.fail = monitor, barrier, fail
        self.in_use = False
        self.closed = False

    def predict_iter(self, path, **kwargs):
        with self.monitor['lock']:
            assert not self.in_use, 'model instance reused concurrently'
            self.in_use = True
            self.monitor['active'] += 1
            self.monitor['peak'] = max(self.monitor['peak'], self.monitor['active'])
        try:
            if self.barrier:
                self.barrier.wait(timeout=5)
            if self.fail:
                raise RuntimeError('model inference failed')
            yield {'boxes': [{'label': 'image', 'score': .9, 'coordinate': [2, 2, 18, 18]}]}
        finally:
            with self.monitor['lock']:
                self.in_use = False
                self.monitor['active'] -= 1

    def close(self):
        self.closed = True


def state():
    return {'lock': threading.Lock(), 'active': 0, 'peak': 0}


def create_source(tmp_path):
    path = tmp_path / 'page.png'
    Image.new('RGB', (20, 20), 'white').save(path)
    return path


def test_production_pool_is_shared_by_model_configuration(monkeypatch):
    import sys
    from types import SimpleNamespace
    from app.skills.inference_pool import clear_model_pools
    clear_model_pools()
    monkeypatch.setitem(sys.modules, 'paddleocr', SimpleNamespace(LayoutDetection=lambda **kwargs: Detector(state())))
    first = LayoutImageExtractor(device='cpu', model_name='test-layout', cpu_threads=2, model_concurrency=3)
    second = LayoutImageExtractor(device='cpu', model_name='test-layout', cpu_threads=2, model_concurrency=3)
    third = LayoutImageExtractor(device='cpu', model_name='test-layout', cpu_threads=3, model_concurrency=3)
    assert first._pool is second._pool
    assert first._pool is not third._pool
    clear_model_pools()


def test_eight_documents_use_eight_exclusive_models(tmp_path):
    source = create_source(tmp_path)
    monitor, barrier = state(), threading.Barrier(8)
    pool = ModelPool(lambda: Detector(monitor, barrier), capacity=8)
    extractors = [LayoutImageExtractor(model_pool=pool) for _ in range(8)]
    with ThreadPoolExecutor(max_workers=8) as workers:
        results = list(workers.map(lambda i: extractors[i].extract(source, tmp_path / f'out-{i}', 1), range(8)))
    assert monitor['peak'] == 8
    assert all(len(images) == len(blocks) == 1 and not warnings for images, blocks, warnings in results)
    pool.close()


def test_eight_pages_share_budget_and_crop_names_are_unique(tmp_path):
    source = create_source(tmp_path)
    monitor, barrier = state(), threading.Barrier(8)
    pool = ModelPool(lambda: Detector(monitor, barrier), capacity=8)
    extractor = LayoutImageExtractor(model_pool=pool, max_total_bytes=1024 * 1024)
    with ThreadPoolExecutor(max_workers=8) as workers:
        results = list(workers.map(lambda i: extractor.extract(source, tmp_path / 'out', i + 1), range(8)))
    assert monitor['peak'] == 8
    images = [item for page, _, _ in results for item in page]
    assert len(images) == 8 and len({item['filename'] for item in images}) == 8
    assert sum(item['size_bytes'] for item in images) == extractor._total_bytes <= extractor.max_total_bytes
    pool.close()


def test_same_page_concurrent_deduplicates_without_overwrite(tmp_path):
    source = create_source(tmp_path)
    monitor, barrier = state(), threading.Barrier(8)
    pool = ModelPool(lambda: Detector(monitor, barrier), capacity=8)
    extractor = LayoutImageExtractor(model_pool=pool)
    with ThreadPoolExecutor(max_workers=8) as workers:
        results = list(workers.map(lambda _: extractor.extract(source, tmp_path / 'out', 1), range(8)))
    assert monitor['peak'] == 8
    assert sum(len(images) for images, _, _ in results) == 1
    assert len(list((tmp_path / 'out' / 'images').glob('*.png'))) == 1
    pool.close()


def test_failure_evicts_model_and_next_lease_replaces_it(tmp_path):
    source = create_source(tmp_path)
    monitor, created = state(), []
    def factory():
        model = Detector(monitor, fail=not created)
        created.append(model)
        return model
    pool = ModelPool(factory, capacity=1)
    extractor = LayoutImageExtractor(model_pool=pool)
    images, _, warnings = extractor.extract(source, tmp_path / 'out', 1)
    assert not images and warnings and created[0].closed
    images, _, warnings = extractor.extract(source, tmp_path / 'out', 1)
    assert len(images) == 1 and not warnings and len(created) == 2
    pool.close()


def test_private_factory_init_failure_cached_per_document(tmp_path):
    source = create_source(tmp_path)
    calls = []
    def failure():
        calls.append(1)
        raise ImportError('missing layout')
    extractor = LayoutImageExtractor(detector_factory=failure)
    assert extractor.extract(source, tmp_path / 'out', 1)[2]
    assert extractor.extract(source, tmp_path / 'out', 2)[2]
    assert len(calls) == 1
    assert LayoutImageExtractor(detector_factory=failure).extract(source, tmp_path / 'out', 1)[2]
    assert len(calls) == 2


def test_cancel_raises_and_does_not_publish(tmp_path):
    source = create_source(tmp_path)
    extractor = LayoutImageExtractor(detector_factory=lambda: Detector(state()), cancel=lambda: True)
    with pytest.raises(InferenceCancelled):
        extractor.extract(source, tmp_path / 'out', 1)
    assert not (tmp_path / 'out').exists()


def test_cancel_after_publishing_crop_rolls_back_only_current_call(tmp_path, monkeypatch):
    import app.skills.layout_images as module

    source = create_source(tmp_path)
    cancelled = threading.Event()

    class TwoCrops:
        def predict(self, path, **kwargs):
            return [{'boxes': [
                {'label': 'image', 'score': .9, 'coordinate': [0, 0, 6, 6]},
                {'label': 'image', 'score': .9, 'coordinate': [10, 10, 18, 18]},
            ]}]

    extractor = LayoutImageExtractor(detector_factory=TwoCrops, cancel=cancelled.is_set)
    output = tmp_path / 'out'
    # A previous completed page must survive this call's rollback.
    previous, _, _ = extractor.extract(source, output, 1)
    assert len(previous) == 2
    old_count, old_bytes = extractor._image_count, extractor._total_bytes
    link = module.os.link
    def cancel_after_link(source_path, destination_path):
        link(source_path, destination_path)
        cancelled.set()
    monkeypatch.setattr(module.os, 'link', cancel_after_link)
    with pytest.raises(InferenceCancelled):
        extractor.extract(source, output, 2)
    assert len(list((output / 'images').glob('*.png'))) == 2
    assert all((output / item['relative_path']).is_file() for item in previous)
    assert extractor._image_count == old_count and extractor._total_bytes == old_bytes
    assert 2 not in extractor._page_counts and 2 not in extractor._page_boxes
    assert not list((output / 'images').glob('.layout-*'))
