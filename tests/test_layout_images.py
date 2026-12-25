from __future__ import annotations

import builtins
import hashlib
import importlib.util
import json
import math
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

import pytest
from PIL import Image

from app.skills import layout_images as module
from app.skills.layout_images import LayoutImageExtractor


def box(label="image", coordinate=(1, 2, 20, 25), score=.9):
    return {"label": label, "coordinate": list(coordinate), "score": score}


class Detector:
    def __init__(self, results):
        self.results = results
        self.calls = []

    def predict_iter(self, path, **kwargs):
        self.calls.append((path, kwargs))
        yield from self.results


@pytest.fixture
def image(tmp_path):
    path = tmp_path / "page.png"
    Image.new("RGB", (100, 80), "white").save(path)
    return path


def extractor(boxes, **kwargs):
    return LayoutImageExtractor(detector_factory=lambda: Detector([{"boxes": boxes}]), **kwargs)


def test_crops_real_mapping_contract_coordinates_and_metadata(image, tmp_path):
    model = Detector([{"boxes": [box(coordinate=(-1.2, 2.7, 45.1, 100))]}])
    instance = LayoutImageExtractor(detector_factory=lambda: model)
    items, blocks, warnings = instance.extract(image, tmp_path / "out", 3)
    assert warnings == []
    assert len(items) == len(blocks) == 1
    item = items[0]
    assert item["filename"] == "page0003-image0001.png"
    assert item["relative_path"] == "images/page0003-image0001.png"
    assert item["bbox"] == [0, 2, 46, 80]
    assert item["coordinate_system"] == "page_pixels"
    assert item["source"] == "layout_crop"
    assert item["layout_label"] == "image"
    assert item["confidence"] == .9
    assert (item["width"], item["height"]) == (46, 78)
    data = Path(item["path"]).read_bytes()
    assert item["size_bytes"] == len(data)
    assert item["sha256"] == hashlib.sha256(data).hexdigest()
    with Image.open(item["path"]) as crop:
        assert crop.size == (46, 78)
    assert blocks[0].kind == "image" and blocks[0].page_number == 3
    assert blocks[0].bbox == [0, 2, 46, 80]
    assert blocks[0].metadata == item and blocks[0].metadata is not item
    assert model.calls[0][1] == {"threshold": .5}


def test_only_exact_picture_aliases_no_tables_formula_or_logo(image, tmp_path):
    labels = ["image", "picture", "figure", "chart", "images", "pictures", "figures", "charts",
              "formula", "table", "seal", "header_image", "footer_image", "figure_caption", "figure_title", "logo", "text", "imaginary"]
    instance = extractor([box(label, (i * 4, 0, i * 4 + 3, 5)) for i, label in enumerate(labels)])
    items, _, warnings = instance.extract(image, tmp_path / "out", 1)
    assert warnings == []
    assert [item["layout_label"] for item in items] == labels[:8]


def test_nested_res_and_json_results_supported_without_image_array_copy(image, tmp_path):
    class JsonResult:
        json = json.dumps({"res": {"boxes": [box("chart")]}})
    detector = Detector([{"res": {"boxes": [box("figure", (0, 0, 5, 5))]}}, JsonResult()])
    items, _, warnings = LayoutImageExtractor(detector_factory=lambda: detector).extract(image, tmp_path / "out", 1)
    assert len(items) == 2 and not warnings


@pytest.mark.parametrize("score", [float("nan"), float("inf"), -.1, 1.1, True, "bad", None, .49])
def test_invalid_or_below_threshold_scores_are_not_images(image, tmp_path, score):
    items, blocks, warnings = extractor([box(score=score)]).extract(image, tmp_path / "out", 1)
    assert items == blocks == [] and not warnings
    assert not (tmp_path / "out/images").exists()


@pytest.mark.parametrize("coordinates", [[math.nan, 0, 10, 10], [0, 0, math.inf, 10], [4, 2, 1, 8],
    [0, 0, 0, 4], [110, 0, 120, 20], [0, 90, 10, 100], [True, 0, 3, 4], [0, 1, 2], ["bad", 0, 2, 3]])
def test_invalid_boxes_are_ignored(image, tmp_path, coordinates):
    items, blocks, warnings = extractor([box(coordinate=coordinates)]).extract(image, tmp_path / "out", 1)
    assert items == blocks == [] and not warnings


def test_nms_keeps_high_confidence_not_digest_dedupe_across_pages(image, tmp_path):
    model = Detector([{"boxes": [box("image", (0, 0, 30, 30), .6), box("figure", (0, 0, 30, 30), .95),
                                  box("picture", (40, 0, 70, 30), .8)]}])
    instance = LayoutImageExtractor(detector_factory=lambda: model)
    first, _, warnings = instance.extract(image, tmp_path / "out", 1)
    second, _, _ = instance.extract(image, tmp_path / "out", 2)
    repeated, _, _ = instance.extract(image, tmp_path / "out", 1)
    assert not warnings and len(first) == len(second) == 2
    assert repeated == []
    assert first[0]["layout_label"] == "figure" and first[0]["confidence"] == .95
    assert first[0]["sha256"] == first[1]["sha256"] == second[0]["sha256"]
    assert first[0]["filename"] != second[0]["filename"]


def test_more_than_100_images_across_pages_are_all_saved(image, tmp_path):
    instance = extractor([box()])
    for page in range(1, 106):
        items, blocks, warnings = instance.extract(image, tmp_path / "out", page)
        assert len(items) == len(blocks) == 1 and not warnings
    assert len(list((tmp_path / "out/images").glob("*.png"))) == 105



def test_byte_budget_is_cumulative_and_no_half_png(image, tmp_path):
    reference, _, _ = extractor([box()]).extract(image, tmp_path / "reference", 1)
    size = reference[0]["size_bytes"]
    instance = extractor([box()], max_total_bytes=size * 2 - 1)
    first, _, _ = instance.extract(image, tmp_path / "out", 1)
    second, _, warnings = instance.extract(image, tmp_path / "out", 2)
    assert len(first) == 1 and not second
    assert any("bytes_limit" in warning for warning in warnings)
    assert [path.name for path in (tmp_path / "out/images").iterdir()] == ["page0001-image0001.png"]
    assert instance._total_bytes == size


def test_budget_skip_large_crop_can_keep_smaller_later_crop(image, tmp_path):
    probe, _, _ = extractor([box(coordinate=(0, 0, 2, 2))]).extract(image, tmp_path / "probe", 1)
    instance = extractor([box(coordinate=(0, 0, 100, 80)), box(coordinate=(0, 0, 2, 2))],
                         max_total_bytes=probe[0]["size_bytes"])
    images, _, warnings = instance.extract(image, tmp_path / "out", 1)
    assert len(images) == 1 and images[0]["width"] == 2
    assert any("bytes_limit" in warning for warning in warnings)


def test_pixel_limit_precedes_model_creation_and_decode(image, tmp_path):
    def fail():
        raise AssertionError("model must not load")
    items, blocks, warnings = LayoutImageExtractor(max_pixels=7999, detector_factory=fail).extract(image, tmp_path / "out", 1)
    assert not items and not blocks and "pixel_limit" in warnings[0]


def test_model_failure_is_actionable_warning_and_never_fabricates_images(image, tmp_path):
    def fail():
        raise ImportError("optional dependency unavailable")
    items, blocks, warnings = LayoutImageExtractor(detector_factory=fail).extract(image, tmp_path / "out", 1)
    assert not items and not blocks
    assert "layout_image_extraction_failed" in warnings[0]
    assert "PaddleOCR/PaddleX" in warnings[0] and "PP-DocLayout-M" in warnings[0]
    assert not (tmp_path / "out").exists()


def test_initialization_failure_is_cached_for_document_only(image, tmp_path):
    calls = 0
    def fail():
        nonlocal calls
        calls += 1
        raise ImportError("missing detector dependency")
    instance = LayoutImageExtractor(detector_factory=fail)
    for page in range(1, 4):
        items, blocks, warnings = instance.extract(image, tmp_path / "out", page)
        assert not items and not blocks and "PaddleOCR/PaddleX" in warnings[0]
    assert calls == 1
    LayoutImageExtractor(detector_factory=fail).extract(image, tmp_path / "other", 1)
    assert calls == 2


def test_no_detection_does_not_publish_image(image, tmp_path):
    items, blocks, warnings = extractor([]).extract(image, tmp_path / "out", 1)
    assert items == blocks == warnings == []
    assert not (tmp_path / "out").exists()


def test_detector_results_are_not_discarded_by_candidate_or_prediction_count(image, tmp_path):
    closed = []
    class Many:
        def predict_iter(self, *args, **kwargs):
            try:
                for index in range(6):
                    yield {"boxes": [box("text")] * 1001 + [box("image", (index*10, 0, index*10+5, 5))]}
            finally:
                closed.append(True)
    items, blocks, warnings = LayoutImageExtractor(detector_factory=Many).extract(image, tmp_path / "out", 1)
    assert len(items) == len(blocks) == 6
    assert closed == [True] and not warnings



def test_existing_crop_is_never_overwritten_and_temporary_is_removed(image, tmp_path):
    output = tmp_path / "out/images"
    output.mkdir(parents=True)
    target = output / "page0001-image0001.png"
    target.write_bytes(b"original")
    items, _, warnings = extractor([box()]).extract(image, tmp_path / "out", 1)
    assert not items and warnings and target.read_bytes() == b"original"
    assert [path.name for path in output.iterdir()] == [target.name]


def test_symlink_image_directory_is_rejected(image, tmp_path):
    output = tmp_path / "out"
    output.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (output / "images").symlink_to(outside, target_is_directory=True)
    items, _, warnings = extractor([box()]).extract(image, output, 1)
    assert not items and warnings
    assert not list(outside.iterdir())


def test_explicit_artifact_root_symlink_is_rejected(image, tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    linked = tmp_path / "linked"
    linked.symlink_to(outside, target_is_directory=True)
    items, _, warnings = extractor([box()]).extract(image, linked, 1)
    assert not items and warnings and not list(outside.iterdir())


@pytest.mark.parametrize("options", [{"max_total_bytes": 0}])
def test_zero_budget_does_not_load_model(image, tmp_path, options):
    def fail():
        raise AssertionError("zero budget must not load model")
    items, _, warnings = LayoutImageExtractor(detector_factory=fail, **options).extract(image, tmp_path / "out", 1)
    assert not items and warnings


@pytest.mark.parametrize("page", [0, -1, True, 1.5])
def test_invalid_page_number_is_rejected_before_work(image, tmp_path, page):
    with pytest.raises(ValueError):
        extractor([]).extract(image, tmp_path / "out", page)


def test_partial_write_failure_keeps_only_complete_previous_results(image, tmp_path, monkeypatch):
    original = module.os.link
    count = 0
    def publish(source, target):
        nonlocal count
        count += 1
        if count == 2:
            raise OSError("disk failed")
        return original(source, target)
    monkeypatch.setattr(module.os, "link", publish)
    items, blocks, warnings = extractor([box(coordinate=(0, 0, 10, 10)), box(coordinate=(30, 0, 40, 10))]).extract(image, tmp_path / "out", 1)
    assert len(items) == len(blocks) == 1 and warnings
    assert len(list((tmp_path / "out/images").iterdir())) == 1


@pytest.mark.parametrize("options", [{"device": ""}, {"model_name": ""}, {"threshold": math.nan}, {"threshold": 2},
    {"threshold": True}, {"max_total_bytes": -1},
    {"max_pixels": 0}, {"max_pixels": True}, {"detector_factory": 3}])
def test_constructor_rejects_invalid_resource_options(options):
    with pytest.raises(ValueError):
        LayoutImageExtractor(**options)


def test_module_import_does_not_import_paddle(monkeypatch):
    original = builtins.__import__
    def guarded(name, *args, **kwargs):
        if name.startswith(("paddleocr", "paddlex", "paddle.")) or name == "paddle":
            raise AssertionError("eager Paddle import")
        return original(name, *args, **kwargs)
    monkeypatch.setattr(builtins, "__import__", guarded)
    spec = importlib.util.spec_from_file_location("layout_lazy_test", module.__file__)
    imported = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(imported)
    assert imported.LayoutImageExtractor().model_name == "PP-DocLayout-M"


def test_default_model_is_lazily_pooled_and_can_overlap(image, tmp_path, monkeypatch):
    models = []
    active = 0
    peak = 0
    guard = threading.Lock()
    class Model:
        def __init__(self, **kwargs):
            self.kwargs = kwargs
            self.closed = False
            models.append(self)
        def predict_iter(self, *args, **kwargs):
            nonlocal active, peak
            with guard:
                active += 1
                peak = max(peak, active)
            try:
                time.sleep(.01)
                yield {"boxes": [box()]}
            finally:
                with guard:
                    active -= 1
        def close(self):
            self.closed = True
    monkeypatch.setitem(sys.modules, "paddleocr", SimpleNamespace(LayoutDetection=Model))
    from app.skills.inference_pool import close_model_pools
    close_model_pools()
    first, second = LayoutImageExtractor(), LayoutImageExtractor()
    assert not models
    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda task: task[0].extract(image, task[1], 1), [(first, tmp_path / "a"), (second, tmp_path / "b")]))
        assert all(len(result[0]) == 1 for result in results)
        assert len(models) == 2 and peak == 2
        assert models[0].kwargs == {"model_name": "PP-DocLayout-M", "device": "cpu", "cpu_threads": 2, "enable_mkldnn": False}
        LayoutImageExtractor().extract(image, tmp_path / "c", 1)
        assert len(models) == 2
        LayoutImageExtractor(model_name="test-2").extract(image, tmp_path / "d", 1)
        assert len(models) == 3
    finally:
        close_model_pools()
    assert all(model.closed for model in models)
