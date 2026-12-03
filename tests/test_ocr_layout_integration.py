from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from PIL import Image

from app.documents.models import FileInput, ParseContext
from app.skills.image_ocr import PaddleOcrImageProvider
from app.skills.pdf.adapters.paddle_ocr import PaddleOcrPdfProvider


class TextOcr:
    def predict(self, path):
        return [{"res": {"rec_texts": ["正文", "E=mc²"], "rec_scores": [.99, .95], "rec_boxes": [[0, 0, 10, 10], [0, 12, 30, 22]]}}]


class EmptyOcr:
    def predict(self, path):
        return [{"res": {"rec_texts": [], "rec_scores": [], "rec_boxes": []}}]


class Detector:
    def predict(self, path, **kwargs):
        return [{"res": {"boxes": [{"label": "image", "score": .99, "coordinate": [10, 10, 40, 40]}]}}]


def source_image(tmp_path):
    path = tmp_path / "input.png"
    Image.new("RGB", (80, 60), "blue").save(path)
    return path


def make_context(path, directory=None):
    return ParseContext(file=FileInput(file_id="layout-fixture", path=str(path)),
                        metadata={"artifact_dir": str(directory)} if directory else {})


def renderer(count=1):
    def render(source, max_pages, scale, max_pixels):
        # Deliberately return a list: preserve existing renderer injection contract.
        return [(number, source_image(source.parent)) for number in range(1, count + 1)]
    return render


@pytest.mark.parametrize("provider_kind", ["image", "pdf"])
def test_layout_merges_crops_text_markdown_and_provenance(tmp_path, provider_kind):
    image = source_image(tmp_path)
    kwargs = dict(layout_enabled=True, layout_factory=Detector, ocr_factory=TextOcr)
    provider = PaddleOcrImageProvider(**kwargs) if provider_kind == "image" else PaddleOcrPdfProvider(**kwargs, renderer=renderer())
    result = provider._parse_sync(make_context(image, tmp_path / "artifacts"))
    assert result.status == "success", result.error
    document = result.document
    assert len(document.images) == 1
    assert document.quality["images"] == 1
    assert [block.text for block in document.blocks if block.kind == "text"] == ["正文", "E=mc²"]
    assert any(block.kind == "image" for block in document.pages[0].blocks)
    assert document.images[0]["relative_path"] in document.representations["markdown"]
    assert (tmp_path / "artifacts" / document.images[0]["relative_path"]).is_file()
    assert document.provenance["layout"]["formula_mode"] == "text_ocr"
    assert document.provenance["layout"]["coordinate_system"] == "page_pixels"


@pytest.mark.parametrize("provider_kind", ["image", "pdf"])
def test_pure_image_crop_is_success_not_blank(tmp_path, provider_kind):
    image = source_image(tmp_path)
    kwargs = dict(layout_enabled=True, layout_factory=Detector, ocr_factory=EmptyOcr)
    provider = PaddleOcrImageProvider(**kwargs) if provider_kind == "image" else PaddleOcrPdfProvider(**kwargs, renderer=renderer())
    result = provider._parse_sync(make_context(image, tmp_path / "artifacts"))
    assert result.status == "success", result.error
    assert result.document.representations["plain_text"] == ""
    assert len(result.document.images) == 1
    assert result.document.quality.get("blank_pages", 0) == 0


@pytest.mark.parametrize("provider_kind", ["image", "pdf"])
def test_detector_failure_preserves_text_as_partial(tmp_path, provider_kind):
    image = source_image(tmp_path)
    def broken():
        raise RuntimeError("optional detector unavailable")
    kwargs = dict(layout_enabled=True, layout_factory=broken, ocr_factory=TextOcr)
    provider = PaddleOcrImageProvider(**kwargs) if provider_kind == "image" else PaddleOcrPdfProvider(**kwargs, renderer=renderer())
    result = provider._parse_sync(make_context(image, tmp_path / "artifacts"))
    assert result.status == "partial"
    assert "正文" in result.document.representations["plain_text"]
    assert result.warnings


@pytest.mark.parametrize("provider_kind", ["image", "pdf"])
def test_empty_ocr_and_layout_failure_keep_warning(tmp_path, provider_kind):
    image = source_image(tmp_path)
    def broken():
        raise RuntimeError("detector unavailable")
    kwargs = dict(layout_enabled=True, layout_factory=broken, ocr_factory=EmptyOcr)
    provider = PaddleOcrImageProvider(**kwargs) if provider_kind == "image" else PaddleOcrPdfProvider(**kwargs, renderer=renderer())
    result = provider._parse_sync(make_context(image, tmp_path / "artifacts"))
    assert result.status == "failed"
    assert result.error.code == "quality_insufficient"
    assert any("layout" in warning for warning in result.warnings)


def test_layout_disabled_never_initializes_detector(tmp_path):
    image = source_image(tmp_path)
    def unexpected():
        raise AssertionError("must stay lazy")
    result = PaddleOcrImageProvider(layout_enabled=False, layout_factory=unexpected, ocr_factory=TextOcr)._parse_sync(make_context(image))
    assert result.status == "success"
    assert result.document.images == []


def test_pdf_preserves_all_detected_images_across_more_than_100_pages(tmp_path):
    image = source_image(tmp_path)
    calls = []
    def detector():
        calls.append(True)
        return Detector()
    result = PaddleOcrPdfProvider(layout_enabled=True, layout_factory=detector, max_pages=200,
        ocr_factory=TextOcr, renderer=renderer(101))._parse_sync(make_context(image, tmp_path / "artifacts"))
    assert len(calls) == 1
    assert result.status == "success", result.warnings
    assert len(result.document.images) == 101
    assert len(result.document.pages) == 101
    assert result.document.quality["images"] == 101
    assert {item["page_number"] for item in result.document.images} == set(range(1, 102))
    assert all((tmp_path / "artifacts" / item["relative_path"]).is_file() for item in result.document.images)
    assert not result.warnings


def test_missing_artifact_dir_with_layout_creates_persistent_crops(tmp_path):
    image = source_image(tmp_path)
    context = make_context(image)
    result = PaddleOcrImageProvider(layout_enabled=True, layout_factory=Detector, ocr_factory=EmptyOcr)._parse_sync(context)
    assert result.status == "success"
    root = Path(context.metadata["artifact_dir"])
    assert (root / result.document.images[0]["relative_path"]).is_file()
    # The provider owns this test-created controlled directory; clean all artifacts after assertions.
    import shutil
    assert root.resolve().name.startswith("parseflow-image-layout-")
    shutil.rmtree(root)


def test_pdf_render_checks_pixel_budget_before_allocating_bitmap(tmp_path, monkeypatch):
    calls = []
    class Page:
        def get_size(self):
            return 10000, 10000
        def render(self, **kwargs):
            calls.append("render")
            raise AssertionError("must reject before render")
        def close(self):
            calls.append("page-close")
    class Pdf:
        def __init__(self, path): pass
        def __len__(self): return 1
        def __getitem__(self, index): return Page()
        def close(self): calls.append("doc-close")
    monkeypatch.setitem(sys.modules, "pypdfium2", SimpleNamespace(PdfDocument=Pdf))
    provider = PaddleOcrPdfProvider(max_page_pixels=100, ocr_factory=TextOcr)
    with pytest.raises(ValueError, match="像素"):
        list(provider._render_pages(tmp_path / "x.pdf", tmp_path))
    assert calls == ["page-close", "doc-close"]


def test_pdf_generator_closes_objects_before_yield_and_removes_previous_page(tmp_path, monkeypatch):
    calls = []
    class Bitmap:
        def to_pil(self):
            return Image.new("RGB", (10, 10))
        def close(self): calls.append("bitmap-close")
    class Page:
        def get_size(self): return 10, 10
        def render(self, **kwargs):
            calls.append("render")
            return Bitmap()
        def close(self): calls.append("page-close")
    class Pdf:
        def __init__(self, path): pass
        def __len__(self): return 2
        def __getitem__(self, index): return Page()
        def close(self): calls.append("doc-close")
    monkeypatch.setitem(sys.modules, "pypdfium2", SimpleNamespace(PdfDocument=Pdf))
    pages = PaddleOcrPdfProvider()._render_pages(tmp_path / "x.pdf", tmp_path)
    number, first = next(pages)
    assert number == 1 and first.is_file()
    assert calls == ["render", "bitmap-close", "page-close"]
    _, second = next(pages)
    assert not first.exists() and second.exists()
    pages.close()
    assert not second.exists()
    assert calls[-1] == "doc-close"


def test_cancel_marker_stops_before_pdf_page_processing(tmp_path):
    image = source_image(tmp_path)
    marker = tmp_path / "cancel"
    marker.touch()
    context = make_context(image)
    context.metadata["task_cancel_path"] = str(marker)
    result = PaddleOcrPdfProvider(ocr_factory=TextOcr, renderer=renderer())._parse_sync(context)
    assert result.status == "failed"
    assert result.error.code == "task_cancelled"
