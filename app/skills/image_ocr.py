import asyncio
import json
import mimetypes
import shutil
import tempfile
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

    async def parse(self, context: ParseContext) -> ProviderResult:
        return await asyncio.to_thread(self._parse_sync, context)

    def _parse_sync(self, context: ParseContext) -> ProviderResult:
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
        try:
            ocr = self._create_ocr()
        except ImportError:
            return self._failed(
                "provider_unavailable",
                "未安装 PaddleOCR OCR 依赖。请执行 `uv sync --group ocr` 后重试。",
            )
        except Exception as exc:
            return self._failed("ocr_initialization_failed", f"PaddleOCR 初始化失败: {exc}")

        try:
            blocks = self._recognize_image(ocr, source)
        except Exception as exc:
            return self._failed("provider_failed", f"PaddleOCR 识别失败: {exc}", retryable=True)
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
                layout = self._create_layout()
                images, image_blocks, layout_warnings = layout.extract(source, artifact_dir, 1)
                blocks.extend(image_blocks)
                warnings.extend(layout_warnings)
            except Exception as exc:
                warnings.append(f"layout_images_failed: 图片区域提取失败: {str(exc)[:512]}")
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

    def _create_layout(self):
        if not self.layout_enabled:
            return None
        from app.skills.layout_images import LayoutImageExtractor
        return LayoutImageExtractor(device=self.device, model_name=self.layout_model_name,
            threshold=self.layout_threshold,
            max_total_bytes=self.layout_max_total_bytes, max_pixels=self.max_pixels,
            detector_factory=self._layout_factory)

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
