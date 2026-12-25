import asyncio
import json
import mimetypes
import shutil
import tempfile
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

from PIL import Image

from app.documents.models import DocumentBlock, DocumentPage, DocumentResult, ParseContext, ProviderError
from app.skills.providers import Provider, ProviderManifest, ProviderResult


class PaddleOcrImageProvider(Provider):
    """Recognize text in one standalone image with PaddleOCR."""

    manifest = ProviderManifest(
        name="image.ocr.paddle",
        version="0.1.0",
        kind="image_ocr",
        modes=["ocr"],
        capabilities=["local_ocr", "image", "text", "markdown", "bbox", "confidence"],
    )

    def __init__(
        self,
        device: str = "cpu",
        lang: str = "ch",
        max_pixels: int = 20_000_000,
        ocr_factory: Callable[[], Any] | None = None,
        layout_enabled: bool = False,
        layout_model_name: str = "PP-DocLayout-M",
        layout_threshold: float = .5,
        layout_max_total_bytes: int = 50 * 1024 * 1024,
        layout_factory: Callable[[], Any] | None = None,
        model_concurrency: int = 8,
        cpu_threads: int = 2,
        enable_mkldnn: bool = False,
        model_pool: Any | None = None,
        process_enabled: bool = True,
        process_concurrency: int = 1,
    ) -> None:
        self.device = device
        self.lang = lang
        self.max_pixels = max_pixels
        self._ocr_factory = ocr_factory
        self.layout_enabled = layout_enabled
        self.layout_model_name = layout_model_name
        self.layout_threshold = layout_threshold
        self.layout_max_total_bytes = layout_max_total_bytes
        self._layout_factory = layout_factory
        if model_concurrency < 1 or cpu_threads < 1:
            raise ValueError("OCR model concurrency and CPU threads must be positive")
        self.model_concurrency = model_concurrency
        self.cpu_threads = cpu_threads
        self.enable_mkldnn = enable_mkldnn
        self._model_pool = model_pool
        self._pool_lock = threading.Lock()
        if process_concurrency < 1:
            raise ValueError("OCR process concurrency must be positive")
        self.process_concurrency = process_concurrency
        self.process_enabled = process_enabled and ocr_factory is None and layout_factory is None and model_pool is None

    async def parse(self, context: ParseContext) -> ProviderResult:
        if self.process_enabled:
            from app.skills.process_ocr import parse_in_worker
            config = {"device": self.device, "lang": self.lang, "max_pixels": self.max_pixels,
                      "layout_enabled": self.layout_enabled, "layout_model_name": self.layout_model_name,
                      "layout_threshold": self.layout_threshold, "layout_max_total_bytes": self.layout_max_total_bytes,
                      "model_concurrency": self.model_concurrency, "cpu_threads": self.cpu_threads,
                      "enable_mkldnn": self.enable_mkldnn}
            return await parse_in_worker(context, self.manifest.name, config,
                                         process_concurrency=self.process_concurrency)
        cancelled = threading.Event()
        runner = asyncio.create_task(asyncio.to_thread(self._parse_sync, context, cancelled))
        try:
            return await asyncio.shield(runner)
        except asyncio.CancelledError:
            cancelled.set()
            # Native inference cannot be interrupted safely. Join it before the
            # caller may reclaim its files or release task execution resources.
            while not runner.done():
                try:
                    await asyncio.shield(runner)
                except asyncio.CancelledError:
                    # Repeated cancellation must not detach the native writer.
                    continue
                except Exception:
                    break
            if runner.done() and not runner.cancelled():
                runner.exception()  # Consume a native exception after cancellation.
            raise

    @staticmethod
    def _cancelled(context: ParseContext, event: threading.Event | None = None) -> bool:
        value = context.metadata.get("task_cancel_path") or context.metadata.get("excel_cancel_path")
        return bool((event is not None and event.is_set()) or (value and Path(str(value)).exists()))

    def _get_ocr_pool(self):
        from app.skills.inference_pool import ModelPool, get_model_pool
        with self._pool_lock:
            if self._model_pool is not None and self._model_pool.snapshot()["closed"]:
                self._model_pool = None
            if self._model_pool is None:
                if self._ocr_factory is not None:
                    # Injected factories may deliberately return one singleton.
                    # They must never leak into the process-wide production pool.
                    self._model_pool = ModelPool(self._create_ocr, capacity=1)
                else:
                    key = ("ocr", self.device, self.lang, self.cpu_threads, self.model_concurrency, self.enable_mkldnn)
                    self._model_pool = get_model_pool(key, self._create_ocr, capacity=self.model_concurrency)
            return self._model_pool

    def _parse_sync(self, context: ParseContext, cancelled: threading.Event | None = None) -> ProviderResult:
        source = Path(context.file.path)
        if not source.is_file():
            return self._failed("source_not_found", f"图片文件不存在: {source}")
        try:
            with Image.open(source) as image:
                width, height = image.size
        except Exception as exc:
            return self._failed("invalid_image", f"无法读取图片: {exc}")
        if width * height > self.max_pixels:
            return self._failed("ocr_input_limit_exceeded", f"图片像素超过 OCR 上限 {self.max_pixels:,}")
        from app.skills.inference_pool import InferenceCancelled
        cancel = lambda: self._cancelled(context, cancelled)
        if cancel():
            return self._failed("task_cancelled", "图片 OCR 已取消")
        model_ready = False
        try:
            with self._get_ocr_pool().lease(cancel=cancel) as ocr:
                model_ready = True
                if cancel():
                    raise InferenceCancelled("图片 OCR 已取消")
                # The lease covers generator consumption and result conversion.
                blocks = self._recognize_image(ocr, source)
        except InferenceCancelled:
            return self._failed("task_cancelled", "图片 OCR 已取消")
        except ImportError:
            return self._failed("provider_unavailable", "未安装 PaddleOCR OCR 依赖。请执行 `uv sync --group ocr` 后重试。")
        except Exception as exc:
            code = "provider_failed" if model_ready else "ocr_initialization_failed"
            return self._failed(code, f"PaddleOCR {'识别' if model_ready else '初始化'}失败: {exc}", retryable=model_ready)
        if cancel():
            return self._failed("task_cancelled", "图片 OCR 已取消")
        plain_text = "\n".join(block.text for block in blocks if block.text)
        images, warnings = [], []
        artifact_dir_value = str(context.metadata.get("artifact_dir") or "")
        if self.layout_enabled and not artifact_dir_value:
            artifact_dir_value = str(Path(tempfile.mkdtemp(prefix="parseflow-image-layout-")).resolve())
            context.metadata["artifact_dir"] = artifact_dir_value
        artifact_dir = Path(artifact_dir_value) if artifact_dir_value else None
        if artifact_dir is not None:
            artifact_dir.mkdir(parents=True, exist_ok=True)
        if self.layout_enabled:
            try:
                layout = self._create_layout(cancel=cancel)
                images, image_blocks, layout_warnings = layout.extract(source, artifact_dir, 1)
                blocks.extend(image_blocks)
                warnings.extend(layout_warnings)
            except InferenceCancelled:
                return self._failed("task_cancelled", "图片 OCR 已取消")
            except Exception as exc:
                warnings.append(f"layout_images_failed: 图片区域提取失败: {str(exc)[:512]}")
        if cancel():
            self._remove_created_images(images, artifact_dir)
            return self._failed("task_cancelled", "图片 OCR 已取消")
        if not plain_text.strip() and not images:
            failed = self._failed("quality_insufficient", "PaddleOCR 未提取到可用文本或图片区域")
            failed.warnings = warnings
            return failed

        preview: dict[str, Any] | None = None
        if artifact_dir is not None:
            preview_dir = artifact_dir / "ocr-pages"
            preview_dir.mkdir(parents=True, exist_ok=True)
            extension = source.suffix.lower() or ".png"
            artifact_name = f"ocr-page-0001{extension}"
            shutil.copyfile(source, preview_dir / artifact_name)
            preview = {"filename": artifact_name, "content_type": mimetypes.guess_type(artifact_name)[0] or "image/png"}
        if cancel():
            self._remove_created_images(images, artifact_dir)
            if preview is not None:
                (artifact_dir / "ocr-pages" / preview["filename"]).unlink(missing_ok=True)
            return self._failed("task_cancelled", "图片 OCR 已取消")
        page = DocumentPage(page_number=1, text=plain_text, blocks=blocks, width=width, height=height, preview=preview)
        markdown = plain_text
        for image in images:
            markdown += f"\n\n![图片区域]({image['relative_path']})"
        document = DocumentResult(
            document_id=context.file.file_id, source_file=context.file, document_type="image",
            pages=[page], blocks=blocks, images=images,
            metadata={"width": width, "height": height, "mime_type": context.file.mime_type,
                      **({"artifact_dir": str(artifact_dir)} if artifact_dir is not None else {})},
            representations={"plain_text": plain_text, "markdown": markdown},
            parser={"name": self.manifest.name, "version": self.manifest.version}, warnings=warnings,
            quality={"pages": 1, "text_chars": len(plain_text), "blocks": len(blocks), "images": len(images)},
            provenance={"ocr": {"engine": "PaddleOCR", "device": self.device, "lang": self.lang},
                        "layout": {**self._layout_provenance(), "images_count": len(images),
                    "result_status": "disabled" if not self.layout_enabled else "warning" if any("layout" in warning for warning in warnings) else "completed"}},
        )
        return ProviderResult(status="partial" if warnings else "success", provider_name=self.manifest.name,
                              document=document, warnings=warnings, metrics=document.quality)

    @staticmethod
    def _remove_created_images(images: list[dict], artifact_dir: Path | None) -> None:
        if artifact_dir is None:
            return
        root = artifact_dir.resolve()
        for item in images:
            relative = item.get("relative_path")
            if isinstance(relative, str):
                target = root / relative
                if target.resolve().parent == root / "images":
                    target.unlink(missing_ok=True)

    def _create_layout(self, cancel=None):
        if not self.layout_enabled:
            return None
        from app.skills.layout_images import LayoutImageExtractor
        return LayoutImageExtractor(device=self.device, model_name=self.layout_model_name,
            threshold=self.layout_threshold,
            max_total_bytes=self.layout_max_total_bytes, max_pixels=self.max_pixels,
            detector_factory=self._layout_factory, model_concurrency=self.model_concurrency,
            cpu_threads=self.cpu_threads, enable_mkldnn=self.enable_mkldnn, cancel=cancel)

    def _layout_provenance(self) -> dict[str, Any]:
        return {"enabled": self.layout_enabled, "model": self.layout_model_name if self.layout_enabled else None,
                "coordinate_system": "page_pixels", "formula_mode": "text_ocr"}

    def _create_ocr(self) -> Any:
        if self._ocr_factory is not None:
            return self._ocr_factory()
        from paddleocr import PaddleOCR
        return PaddleOCR(
            lang=self.lang,
            device=self.device,
            cpu_threads=self.cpu_threads,
            enable_mkldnn=self.enable_mkldnn,
            use_doc_orientation_classify=False,
            use_doc_unwarping=False,
            use_textline_orientation=False,
        )

    def _recognize_image(self, ocr: Any, image_path: Path) -> list[DocumentBlock]:
        if hasattr(ocr, "predict"):
            result = list(ocr.predict(str(image_path)))
            return self._blocks_from_predict_result(result[0] if result else None)
        if hasattr(ocr, "ocr"):
            return self._blocks_from_legacy_result(ocr.ocr(str(image_path), cls=True))
        raise TypeError("PaddleOCR 实例未提供 predict 或 ocr 方法")

    def _blocks_from_predict_result(self, result: Any) -> list[DocumentBlock]:
        data = self._as_mapping(result)
        payload = data.get("res", data)
        texts = self._first_value(payload, "rec_texts", "texts")
        scores = self._first_value(payload, "rec_scores", "scores")
        boxes = self._first_value(payload, "rec_boxes", "rec_polys", "dt_polys")
        return [
            DocumentBlock(
                kind="text",
                text=str(text),
                page_number=1,
                bbox=self._bbox(boxes[index]) if index < len(boxes) else None,
                metadata={"confidence": float(scores[index]) if index < len(scores) else None, "ocr": "paddleocr"},
            )
            for index, text in enumerate(texts)
            if str(text).strip()
        ]

    def _blocks_from_legacy_result(self, result: Any) -> list[DocumentBlock]:
        lines = result[0] if isinstance(result, list) and result else []
        blocks: list[DocumentBlock] = []
        for line in lines or []:
            if not isinstance(line, (list, tuple)) or len(line) < 2:
                continue
            text_score = line[1]
            if not isinstance(text_score, (list, tuple)) or not text_score:
                continue
            text = str(text_score[0])
            if text.strip():
                blocks.append(DocumentBlock(kind="text", text=text, page_number=1, bbox=self._bbox(line[0]), metadata={"confidence": float(text_score[1]) if len(text_score) > 1 else None, "ocr": "paddleocr"}))
        return blocks

    @staticmethod
    def _first_value(payload: dict[str, Any], *keys: str) -> Any:
        for key in keys:
            value = payload.get(key)
            if value is not None:
                return value
        return []

    @staticmethod
    def _as_mapping(result: Any) -> dict[str, Any]:
        if isinstance(result, dict):
            return result
        value = getattr(result, "json", None)
        value = value() if callable(value) else value
        if isinstance(value, str):
            value = json.loads(value)
        if isinstance(value, dict):
            return value
        value = getattr(result, "res", None)
        return value if isinstance(value, dict) else {}

    @staticmethod
    def _bbox(value: Any) -> list[float] | None:
        if hasattr(value, "tolist"):
            value = value.tolist()
        if not isinstance(value, (list, tuple)):
            return None
        flattened: list[float] = []
        for item in value:
            if isinstance(item, (list, tuple)):
                flattened.extend(float(number) for number in item)
            else:
                flattened.append(float(item))
        return flattened or None

    def _failed(self, code: str, message: str, retryable: bool = False) -> ProviderResult:
        return ProviderResult(status="failed", provider_name=self.manifest.name, error=ProviderError(code=code, message=message, retryable=retryable))
