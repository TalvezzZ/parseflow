"""Lightweight page-image detection/cropping, independent of OCR recognition.

Only Paddle LayoutDetection is used; no table/formula recognizer or VLM is loaded.
An extractor belongs to one document request. Model objects are shared lazily, but
each model instance is leased exclusively while inference results are consumed. Paddle is never imported just by importing this module.
"""
from __future__ import annotations

import hashlib
import io
import json
import math
import os
import tempfile
import threading
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Callable

from PIL import Image

from app.documents.models import DocumentBlock
from app.skills.inference_pool import InferenceCancelled, ModelPool, get_model_pool


_MAX_RESULT_JSON_BYTES = 4 * 1024 * 1024
# Exact class aliases only: figure_caption/header_image/etc must not match.
_IMAGE_LABELS = frozenset({"image", "images", "picture", "pictures", "figure", "figures", "chart", "charts"})


class _CropBudgetExceeded(ValueError):
    pass


class _LimitedBuffer(io.BytesIO):
    def __init__(self, maximum: int):
        super().__init__()
        self.maximum = maximum

    def write(self, data):
        if self.tell() + len(data) > self.maximum:
            raise _CropBudgetExceeded("encoded crop exceeds remaining byte budget")
        return super().write(data)


def _iou(left: tuple[int, int, int, int], right: tuple[int, int, int, int]) -> float:
    intersection = max(0, min(left[2], right[2]) - max(left[0], right[0])) * max(0, min(left[3], right[3]) - max(left[1], right[1]))
    union = (left[2] - left[0]) * (left[3] - left[1]) + (right[2] - right[0]) * (right[3] - right[1]) - intersection
    return intersection / union if union else 0.0


class LayoutImageExtractor:
    """Extract detected illustration crops, with cumulative document budgets."""

    def __init__(self, device: str = "cpu", model_name: str = "PP-DocLayout-M", threshold: float = .5,
                 max_total_bytes: int = 50 * 1024 * 1024,
                 max_pixels: int = 20_000_000, detector_factory: Callable[[], Any] | None = None,
                 model_concurrency: int = 8, cpu_threads: int = 2,
                 enable_mkldnn: bool = False,
                 cancel: Callable[[], bool] | None = None, model_pool: ModelPool | None = None):
        if not isinstance(device, str) or not device.strip() or not isinstance(model_name, str) or not model_name.strip():
            raise ValueError("device and model_name must be nonempty strings")
        if isinstance(threshold, bool) or not isinstance(threshold, (int, float)) or not math.isfinite(threshold) or not 0 <= threshold <= 1:
            raise ValueError("threshold must be finite and between 0 and 1")
        for name, value in (("max_total_bytes", max_total_bytes), ("max_pixels", max_pixels)):
            if isinstance(value, bool) or not isinstance(value, int) or value < 0 or (name == "max_pixels" and value == 0):
                raise ValueError(f"{name} must be {'positive' if name == 'max_pixels' else 'nonnegative'} integer")
        if detector_factory is not None and not callable(detector_factory):
            raise ValueError("detector_factory must be callable")
        for name, value in (("model_concurrency", model_concurrency), ("cpu_threads", cpu_threads)):
            if isinstance(value, bool) or not isinstance(value, int) or value < 1:
                raise ValueError(f"{name} must be a positive integer")
        if cancel is not None and not callable(cancel):
            raise ValueError("cancel must be callable")
        self.device, self.model_name, self.threshold = device, model_name, float(threshold)
        self.max_total_bytes, self.max_pixels = max_total_bytes, max_pixels
        self._initialization_failure: str | None = None
        self._initialization_lock = threading.Lock()
        self._lock = threading.RLock()
        self.cancel = cancel
        self._image_count = 0
        self._total_bytes = 0
        self._page_boxes: dict[int, list[tuple[int, int, int, int]]] = {}
        self._page_counts: dict[int, int] = {}

        def build_injected_detector():
            # Injected factories may return a singleton, so their pool has capacity 1.
            with self._initialization_lock:
                if self._initialization_failure is not None:
                    raise RuntimeError(self._initialization_failure)
                try:
                    return detector_factory()
                except Exception as exc:
                    self._initialization_failure = f"{type(exc).__name__}: {str(exc)[:300]}"
                    raise

        def build_detector():
            from paddleocr import LayoutDetection
            return LayoutDetection(model_name=model_name, device=device, cpu_threads=cpu_threads, enable_mkldnn=enable_mkldnn)

        if model_pool is not None:
            self._pool = model_pool
        elif detector_factory is not None:
            self._pool = ModelPool(build_injected_detector, capacity=1)
        else:
            key = ("layout", device, model_name, cpu_threads, model_concurrency, enable_mkldnn)
            self._pool = get_model_pool(key, build_detector, capacity=model_concurrency)

    def _check_cancel(self):
        if self.cancel is not None and self.cancel():
            raise InferenceCancelled("版面图片提取已取消")

    @staticmethod
    def _mapping(result: Any) -> Mapping:
        if isinstance(result, Mapping):
            data = result
        else:
            data = getattr(result, "res", None)
            if not isinstance(data, Mapping):
                data = getattr(result, "json", None)
                data = data() if callable(data) else data
                if isinstance(data, str):
                    if len(data) > _MAX_RESULT_JSON_BYTES or len(data.encode("utf-8")) > _MAX_RESULT_JSON_BYTES:
                        raise ValueError("layout JSON exceeds 4 MiB budget")
                    data = json.loads(data)
        if not isinstance(data, Mapping):
            raise ValueError("LayoutDetection result must contain a boxes mapping")
        payload = data.get("res", data)
        if not isinstance(payload, Mapping):
            raise ValueError("LayoutDetection result res must be a mapping")
        return payload

    def _boxes(self, detector, image_path: Path, width: int, height: int, warnings: list[str]):
        predict = getattr(detector, "predict_iter", None) or getattr(detector, "predict", None)
        if not callable(predict):
            raise TypeError("LayoutDetection requires predict_iter or predict")
        results = predict(str(image_path), threshold=self.threshold)
        results = (results,) if isinstance(results, Mapping) else results
        iterator = iter(results)
        candidates = []
        try:
            for result in iterator:
                boxes = self._mapping(result).get("boxes", ())
                if isinstance(boxes, (str, bytes, Mapping)) or boxes is None:
                    raise ValueError("LayoutDetection boxes must be an iterable of box mappings")
                box_iterator = iter(boxes)
                try:
                    for box in box_iterator:
                        if not isinstance(box, Mapping):
                            continue
                        label = box.get("label")
                        if not isinstance(label, str) or len(label) > 64 or label.strip().lower() not in _IMAGE_LABELS:
                            continue
                        score = box.get("score")
                        if isinstance(score, bool):
                            continue
                        try:
                            score = float(score)
                        except (ValueError, TypeError):
                            continue
                        if not math.isfinite(score) or not 0 <= score <= 1 or score < self.threshold:
                            continue
                        coordinates = box.get("coordinate")
                        if hasattr(coordinates, "tolist"):
                            coordinates = coordinates.tolist()
                        if not isinstance(coordinates, (list, tuple)) or len(coordinates) != 4:
                            continue
                        try:
                            if any(isinstance(value, bool) for value in coordinates):
                                continue
                            x0, y0, x1, y1 = map(float, coordinates)
                        except (TypeError, ValueError):
                            continue
                        if not all(math.isfinite(value) for value in (x0, y0, x1, y1)) or x1 <= x0 or y1 <= y0:
                            continue
                        bounds = (max(0, min(width, math.floor(x0))), max(0, min(height, math.floor(y0))),
                                  max(0, min(width, math.ceil(x1))), max(0, min(height, math.ceil(y1))))
                        if bounds[2] > bounds[0] and bounds[3] > bounds[1]:
                            candidates.append((score, bounds, label.strip().lower()))
                finally:
                    close = getattr(box_iterator, "close", None)
                    if callable(close):
                        close()
        finally:
            close = getattr(iterator, "close", None)
            if callable(close):
                close()
        return candidates

    @staticmethod
    def _image_directory(artifact_dir: Path) -> Path:
        if artifact_dir.is_symlink():
            raise ValueError("layout artifact directory cannot be a symlink")
        # The caller owns the workspace root. Canonicalize OS aliases such as
        # macOS /var -> /private/var before checking descendants under that root.
        root = artifact_dir.resolve()
        root.mkdir(parents=True, exist_ok=True)
        images = root / "images"
        if images.is_symlink():
            raise ValueError("layout images directory cannot be a symlink")
        images.mkdir(exist_ok=True)
        return images

    def extract(self, image_path: Path, artifact_dir: Path, page_number: int) -> tuple[list[dict], list[DocumentBlock], list[str]]:
        if isinstance(page_number, bool) or not isinstance(page_number, int) or page_number < 1:
            raise ValueError("page_number must be a positive integer")
        self._check_cancel()
        return self._extract(Path(image_path), Path(artifact_dir), page_number)

    def _extract(self, image_path: Path, artifact_dir: Path, page_number: int):
        items, blocks, warnings = [], [], []
        with self._lock:
            if self._total_bytes >= self.max_total_bytes:
                return items, blocks, ["layout_image_bytes_limit: 图片提取已达到文档字节预算，后续图片已跳过"]
        try:
            with Image.open(image_path) as image:
                width, height = image.size
                if width * height > self.max_pixels:
                    return items, blocks, [f"layout_image_pixel_limit: 第{page_number}页超过{self.max_pixels}像素预算，已跳过图片提取"]
                # Check dimensions before either pixel decode or inference.
                self._check_cancel()
                with self._initialization_lock:
                    if self._initialization_failure:
                        raise RuntimeError(self._initialization_failure)
                lease = self._pool.lease(self.cancel)
                try:
                    detector = lease.__enter__()
                except InferenceCancelled:
                    raise
                except Exception as exc:
                    with self._initialization_lock:
                        self._initialization_failure = f"{type(exc).__name__}: {str(exc)[:300]}"
                    raise
                try:
                    self._check_cancel()
                    candidates = self._boxes(detector, image_path, width, height, warnings)
                except BaseException as exc:
                    lease.__exit__(type(exc), exc, exc.__traceback__)
                    raise
                else:
                    lease.__exit__(None, None, None)
                self._check_cancel()
                # Protect shared document crop budget, numbering and deduplication.
                with self._lock:
                    return self._write_crops(image, candidates, artifact_dir, page_number, warnings)
        except InferenceCancelled:
            raise
        except Exception as exc:
            detail = str(exc).replace("\n", " ")[:300]
            warnings.append(f"layout_image_extraction_failed: 第{page_number}页图片提取失败；可保留文字OCR结果。请检查PaddleOCR/PaddleX版面检测依赖及模型{self.model_name}是否可用：{type(exc).__name__}: {detail}")
        return items, blocks, warnings

    def _write_crops(self, image, candidates, artifact_dir, page_number, warnings):
        # The caller holds the document lock, so rollback never removes another
        # page's output or interferes with its counters.
        items, blocks = [], []
        old_count, old_bytes = self._image_count, self._total_bytes
        old_page_count = self._page_counts.get(page_number)
        old_boxes = list(self._page_boxes.get(page_number, []))
        try:
            return self._write_crops_impl(image, candidates, artifact_dir, page_number, warnings, items, blocks)
        except InferenceCancelled:
            for item in items:
                Path(item["path"]).unlink(missing_ok=True)
            self._image_count, self._total_bytes = old_count, old_bytes
            if old_page_count is None:
                self._page_counts.pop(page_number, None)
            else:
                self._page_counts[page_number] = old_page_count
            if old_boxes:
                self._page_boxes[page_number] = old_boxes
            else:
                self._page_boxes.pop(page_number, None)
            raise

    def _write_crops_impl(self, image, candidates, artifact_dir, page_number, warnings, items, blocks):
        self._check_cancel()
        kept = []
        previous = self._page_boxes.get(page_number, [])
        for score, bounds, label in sorted(candidates, key=lambda item: (-item[0], item[1])):
            if any(_iou(bounds, other) > .85 for other in previous) or any(_iou(bounds, other[1]) > .85 for other in kept):
                continue
            kept.append((score, bounds, label))
        for score, bounds, label in sorted(kept, key=lambda item: (item[1][1], item[1][0], -item[0])):
            remaining = self.max_total_bytes - self._total_bytes
            try:
                with image.crop(bounds) as crop:
                    if crop.mode not in {"RGB", "RGBA", "L", "LA", "P", "1"}:
                        converted = crop.convert("RGB")
                    else:
                        converted = None
                    try:
                        with _LimitedBuffer(remaining) as buffer:
                            (converted or crop).save(buffer, format="PNG")
                            encoded = buffer.getvalue()
                    finally:
                        if converted is not None:
                            converted.close()
            except _CropBudgetExceeded:
                warnings.append("layout_image_bytes_limit: 图片超过剩余文档字节预算，已跳过该图片")
                continue
            self._check_cancel()
            directory = self._image_directory(artifact_dir)
            number = self._page_counts.get(page_number, 0) + 1
            filename = f"page{page_number:04d}-image{number:04d}.png"
            destination = directory / filename
            temporary = None
            try:
                with tempfile.NamedTemporaryFile(prefix=".layout-", suffix=".tmp", dir=directory, delete=False) as handle:
                    temporary = Path(handle.name)
                    handle.write(encoded)
                    handle.flush()
                    os.fsync(handle.fileno())
                self._check_cancel()
                # Atomic no-clobber publication: an existing result is never overwritten.
                os.link(temporary, destination)
            except OSError as exc:
                warnings.append(f"layout_image_extraction_failed: 第{page_number}页图片保存失败：{str(exc)[:300]}")
                break
            finally:
                if temporary is not None:
                    temporary.unlink(missing_ok=True)
            item = {"filename": filename, "relative_path": f"images/{filename}", "path": str(destination),
                    "page_number": page_number, "bbox": list(bounds), "coordinate_system": "page_pixels",
                    "source": "layout_crop", "layout_label": label, "confidence": score,
                    "width": bounds[2] - bounds[0], "height": bounds[3] - bounds[1],
                    "size_bytes": len(encoded), "sha256": hashlib.sha256(encoded).hexdigest()}
            items.append(item)
            blocks.append(DocumentBlock(kind="image", page_number=page_number, bbox=list(bounds), metadata=item.copy()))
            self._image_count += 1
            self._total_bytes += len(encoded)
            self._page_counts[page_number] = number
            self._page_boxes.setdefault(page_number, []).append(bounds)
        self._check_cancel()
        return items, blocks, warnings
