from app.skills.base import EchoSkill, Skill
from app.skills.pdf.adapters.inspector import PdfInspectorAdapter, PdfInspectorParserProvider
from app.skills.pdf.adapters.pymupdf import PyMuPdfParserProvider
from app.skills.pdf.adapters.paddle_ocr import PaddleOcrPdfProvider
from app.skills.image import ImageParseSkill
from app.skills.image_ocr import PaddleOcrImageProvider
from app.skills.pdf.skill import PdfParseSkill
from app.skills.word.adapters.mammoth import MammothProvider
from app.skills.word.skill import WordParseSkill
from app.skills.office.adapters.libreoffice import LibreOfficeProvider
from app.skills.office.skill import OfficeConvertSkill
from app.skills.media.adapters.ffmpeg import FfmpegMediaPrepareProvider
from app.skills.media.skill import MediaPrepareSkill
from app.skills.excel.adapters.openpyxl import OpenpyxlProvider
from app.skills.ppt.adapters.python_pptx import PythonPptxProvider
from app.skills.office.document_skill import OfficeDocumentParseSkill
from app.skills.text import PlainTextProvider, RawSourceProvider, TextParseSkill
from app.skills.rtf import RtfParseSkill
from app.skills.providers import ProviderRegistry
from app.config import get_settings


class SkillRegistry:
    """Skill 注册表，负责发现和获取可执行能力。"""

    def __init__(self, skills: list[Skill] | None = None) -> None:
        self._skills: dict[str, Skill] = {}
        for skill in skills or []:
            self.register(skill)

    def register(self, skill: Skill) -> None:
        if skill.name in self._skills:
            raise ValueError(f"Skill 已注册: {skill.name}")
        self._skills[skill.name] = skill

    def get(self, name: str) -> Skill:
        try:
            return self._skills[name]
        except KeyError as exc:
            raise KeyError(f"未找到 Skill: {name}") from exc

    def list_manifests(self) -> list[dict]:
        return [dict(skill.manifest) for skill in self._skills.values()]


def create_default_registry() -> SkillRegistry:
    settings = get_settings()
    pdf_providers = [
        PdfInspectorParserProvider(),
        PyMuPdfParserProvider(),
    ]
    if settings.pdf_ocr_enabled:
        pdf_providers.append(PaddleOcrPdfProvider(
            device=settings.pdf_ocr_device,
            lang=settings.pdf_ocr_lang,
            max_pages=settings.pdf_ocr_max_pages,
            render_scale=settings.pdf_ocr_render_scale,
            max_page_pixels=settings.pdf_ocr_max_page_pixels,
            model_concurrency=settings.ocr_model_concurrency,
            page_concurrency=settings.ocr_page_concurrency,
            cpu_threads=settings.ocr_cpu_threads,
            enable_mkldnn=settings.ocr_enable_mkldnn,
            process_concurrency=settings.ocr_process_concurrency,
            layout_enabled=settings.ocr_layout_images_enabled,
            layout_model_name=settings.ocr_layout_model_name,
            layout_threshold=settings.ocr_layout_threshold,
            layout_max_total_bytes=settings.ocr_layout_max_total_size_mb * 1024 * 1024,
        ))
    providers = ProviderRegistry(pdf_providers)
    image_providers = ProviderRegistry()
    if settings.image_ocr_enabled:
        image_providers.register(PaddleOcrImageProvider(
            device=settings.image_ocr_device,
            lang=settings.image_ocr_lang,
            max_pixels=settings.image_ocr_max_pixels,
            model_concurrency=settings.ocr_model_concurrency,
            cpu_threads=settings.ocr_cpu_threads,
            enable_mkldnn=settings.ocr_enable_mkldnn,
            process_concurrency=settings.ocr_process_concurrency,
            layout_enabled=settings.ocr_layout_images_enabled,
            layout_model_name=settings.ocr_layout_model_name,
            layout_threshold=settings.ocr_layout_threshold,
            layout_max_total_bytes=settings.ocr_layout_max_total_size_mb * 1024 * 1024,
        ))
    word_providers = ProviderRegistry([MammothProvider()])
    office_providers = ProviderRegistry([
        LibreOfficeProvider(
            command=settings.office_converter_command,
            timeout_seconds=settings.office_converter_timeout_seconds,
        ),
    ])
    media_providers = ProviderRegistry([
        FfmpegMediaPrepareProvider(
            ffmpeg_command=settings.media_ffmpeg_command,
            ffprobe_command=settings.media_ffprobe_command,
            timeout_seconds=settings.media_timeout_seconds,
            max_duration_seconds=settings.media_max_duration_seconds,
            max_file_size_mb=settings.media_max_file_size_mb,
            max_output_size_mb=settings.media_max_output_size_mb,
            min_free_mb=settings.media_min_free_mb,
            num_threads=settings.media_num_threads,
        ),
    ])
    excel_providers = ProviderRegistry([OpenpyxlProvider(
        max_sheets=settings.excel_max_sheets,
        max_semantic_cells=settings.excel_max_semantic_cells,
        max_sheet_rows=settings.excel_max_sheet_rows,
        max_columns=settings.excel_max_columns,
        max_file_size_mb=settings.excel_max_file_size_mb,
        max_uncompressed_size_mb=settings.excel_max_uncompressed_size_mb,
        max_zip_entries=settings.excel_max_zip_entries,
        max_sheet_xml_size_mb=settings.excel_max_sheet_xml_size_mb,
        max_preview_cells=settings.excel_max_preview_cells,
        max_preview_rows=settings.excel_max_preview_rows,
        max_preview_bytes=settings.excel_max_preview_bytes,
        max_storage_mb=settings.excel_max_storage_mb,
    )])
    ppt_providers = ProviderRegistry([PythonPptxProvider()])
    text_providers = ProviderRegistry([
        PlainTextProvider(
            max_file_size_mb=settings.text_max_file_size_mb,
            max_table_rows=settings.text_max_table_rows,
            max_table_columns=settings.text_max_table_columns,
            max_xml_nodes=settings.text_max_xml_nodes,
            max_xml_depth=settings.text_max_xml_depth,
        ),
        RawSourceProvider(max_file_size_mb=settings.text_max_file_size_mb),
    ])
    text_skill = TextParseSkill(providers=text_providers)
    word_skill = WordParseSkill(
        providers=word_providers,
        normal_provider=settings.word_normal_provider,
        fallback_providers=[name.strip() for name in settings.word_fallback_providers.split(",") if name.strip()],
    )
    rtf_skill = RtfParseSkill(
        text_skill=text_skill,
        word_skill=word_skill,
        converter=LibreOfficeProvider(command=settings.office_converter_command, timeout_seconds=settings.office_converter_timeout_seconds),
        routing_mode=settings.rtf_routing_mode,
        max_complexity_score=settings.rtf_direct_max_complexity_score,
        direct_max_size_mb=settings.rtf_direct_max_size_mb,
        direct_min_text_ratio=settings.rtf_direct_min_text_ratio,
    )
    return SkillRegistry([
        EchoSkill(),
        text_skill,
        rtf_skill,
        ImageParseSkill(
            providers=image_providers,
            ocr_provider=settings.image_ocr_provider if settings.image_ocr_enabled else None,
        ),
        PdfParseSkill(
            inspector=PdfInspectorAdapter(),
            providers=providers,
            normal_provider=settings.pdf_normal_provider,
            fallback_providers=[
                name.strip()
                for name in settings.pdf_fallback_providers.split(",")
                if name.strip()
            ],
            ocr_provider=settings.pdf_ocr_provider if settings.pdf_ocr_enabled else None,
        ),
        word_skill,
        OfficeConvertSkill(
            providers=office_providers,
            default_provider=settings.office_converter_provider,
        ),
        MediaPrepareSkill(
            name="audio.prepare",
            media_kind="audio",
            suffixes={".mp3", ".wav", ".m4a", ".aac", ".flac", ".ogg"},
            providers=media_providers,
            default_provider=settings.media_prepare_provider,
        ),
        MediaPrepareSkill(
            name="video.prepare",
            media_kind="video",
            suffixes={".mp4", ".mov", ".mkv", ".avi", ".webm"},
            providers=media_providers,
            default_provider=settings.media_prepare_provider,
        ),
        OfficeDocumentParseSkill(
            name="excel.parse",
            direct_suffixes={".xlsx", ".xlsm"},
            legacy_targets={".xls": "xlsx", ".xlsm": "xlsx"},
            providers=excel_providers,
            normal_provider=settings.excel_normal_provider,
            converter=LibreOfficeProvider(command=settings.office_converter_command, timeout_seconds=settings.office_converter_timeout_seconds),
        ),
        OfficeDocumentParseSkill(
            name="ppt.parse",
            direct_suffixes={".pptx"},
            legacy_targets={".ppt": "pptx"},
            providers=ppt_providers,
            normal_provider=settings.ppt_normal_provider,
            converter=LibreOfficeProvider(command=settings.office_converter_command, timeout_seconds=settings.office_converter_timeout_seconds),
        ),
    ])
