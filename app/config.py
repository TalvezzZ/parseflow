from functools import lru_cache
from typing import Literal

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

from app.skills.text_formats import TEXT_SUFFIXES


class Settings(BaseSettings):
    """应用配置。"""

    app_name: str = "parse-agent"
    app_env: str = "dev"
    log_level: str = "INFO"
    log_format: Literal["text", "json"] = "text"
    openai_api_key: str | None = None
    openai_base_url: str | None = None
    openai_model: str | None = None
    pdf_normal_provider: str = "pdf.normal.pdf-inspector"
    pdf_fallback_providers: str = ""
    pdf_ocr_provider: str = "pdf.ocr.paddle"
    pdf_ocr_enabled: bool = True
    pdf_ocr_device: str = "cpu"
    pdf_ocr_lang: str = "ch"
    pdf_ocr_max_pages: int = 50
    pdf_ocr_render_scale: float = 2.0
    pdf_ocr_max_page_pixels: int = 20_000_000
    image_ocr_provider: str = "image.ocr.paddle"
    image_ocr_enabled: bool = True
    image_ocr_device: str = "cpu"
    image_ocr_lang: str = "ch"
    image_ocr_max_pixels: int = 20_000_000
    ocr_layout_images_enabled: bool = True
    ocr_model_concurrency: int = Field(default=8, ge=1, le=8)
    ocr_page_concurrency: int = Field(default=8, ge=1, le=8)
    ocr_cpu_threads: int = Field(default=2, ge=1, le=16)
    ocr_enable_mkldnn: bool = False
    # Native OCR runs outside the API interpreter. Bound total image/PDF workers.
    ocr_process_concurrency: int = Field(default=1, ge=1, le=8)
    # 资产投递：结果里是否给出图片签名地址；none 时只给 asset_id，不签发 URL。
    asset_delivery: Literal["url", "none"] = "url"
    asset_signing_secret: str | None = None
    asset_url_ttl_seconds: int = 900
    asset_list_max: int = 100
    asset_inline_max_bytes: int = 524288
    asset_inline_max_count: int = 10
    ocr_layout_model_name: str = "PP-DocLayout-M"
    ocr_layout_threshold: float = Field(default=0.5, ge=0, le=1)
    ocr_layout_max_total_size_mb: int = Field(default=50, ge=1, le=1024)
    word_normal_provider: str = "word.normal.mammoth"
    word_fallback_providers: str = ""
    office_converter_provider: str = "office.convert.libreoffice"
    office_converter_command: str = "soffice"
    office_converter_timeout_seconds: int = 300
    media_prepare_provider: str = "media.prepare.ffmpeg"
    media_ffmpeg_command: str = "ffmpeg"
    media_ffprobe_command: str = "ffprobe"
    media_timeout_seconds: int = 300
    media_max_duration_seconds: int = 14400
    media_max_file_size_mb: int = 2048
    media_max_output_size_mb: int = Field(default=512, ge=1)
    media_min_free_mb: int = Field(default=128, ge=0)
    media_num_threads: int = Field(default=2, ge=1, le=16)
    media_max_concurrent_executions: int = Field(default=1, ge=1, le=8)
    excel_normal_provider: str = "excel.normal.openpyxl"
    excel_max_sheets: int = 30
    excel_max_semantic_cells: int = 10_000_000
    excel_max_sheet_rows: int = Field(default=1_048_576, ge=1, le=1_048_576)
    excel_max_columns: int = Field(default=16_384, ge=1, le=16_384)
    excel_max_file_size_mb: int = 100
    excel_max_uncompressed_size_mb: int = 500
    excel_max_zip_entries: int = 10000
    excel_max_sheet_xml_size_mb: int = 100
    excel_max_preview_cells: int = Field(default=2000, ge=0, le=10000)
    excel_max_preview_rows: int = Field(default=100, ge=0, le=1000)
    excel_max_preview_bytes: int = Field(default=1_000_000, ge=0, le=4_000_000)
    excel_max_storage_mb: int = Field(default=4096, ge=1)
    ppt_normal_provider: str = "ppt.normal.python-pptx"
    task_max_concurrent_executions: int = Field(default=8, ge=1)
    task_queue_max_size: int = Field(default=100, ge=1)
    task_default_timeout_seconds: int = Field(default=1800, gt=0)
    task_result_ttl_seconds: int = Field(default=86400, ge=0)
    task_cleanup_interval_seconds: int = Field(default=300, gt=0)
    task_shutdown_grace_seconds: int = Field(default=30, ge=0)
    task_shutdown_cancel_grace_seconds: int = Field(default=2, ge=0)
    task_max_result_size_mb: int = 20
    result_max_storage_mb: int = Field(default=4096, ge=1)
    result_preview_max_bytes: int = Field(default=262144, ge=16384, le=1048576)
    storage_min_free_mb: int = 1024
    storage_soft_free_mb: int = 2048
    storage_tmp_max_age_seconds: int = 86400
    # Orphan artifact/upload directories are only reclaimed after this age, since
    # an upload directory is created before its task record exists.
    storage_orphan_min_age_seconds: int = 3600
    data_dir: str = "./data"
    file_storage_dir: str = "./data/files"
    file_max_size_mb: int = 100
    video_max_upload_size_mb: int = Field(default=500, ge=1)
    file_allowed_suffixes: str = ",".join(sorted({
        ".pdf", ".doc", ".docx", ".xls", ".xlsx", ".xlsm", ".ppt", ".pptx",
        ".png", ".jpg", ".jpeg", ".webp", ".bmp", ".tif", ".tiff",
        ".mp3", ".wav", ".m4a", ".aac", ".flac", ".ogg",
        ".mp4", ".mov", ".mkv", ".avi", ".webm",
    } | set(TEXT_SUFFIXES)))
    api_key: str | None = None
    # Remote MCP uses opaque file/task IDs; require API_KEY when enabled.
    mcp_http_enabled: bool = False
    # Comma-separated Host headers accepted by MCP DNS-rebinding protection.
    mcp_allowed_hosts: str = "localhost,127.0.0.1,localhost:*,127.0.0.1:*,[::1]:*"
    text_max_file_size_mb: int = 20
    text_max_table_rows: int = 100000
    text_max_table_columns: int = 1000
    text_max_xml_nodes: int = 100000
    text_max_xml_depth: int = 128
    rtf_routing_mode: Literal["auto", "direct", "convert"] = "auto"
    rtf_direct_max_complexity_score: int = 5
    rtf_direct_max_size_mb: int = 2
    rtf_direct_min_text_ratio: float = 0.01

    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")


@lru_cache
def get_settings() -> Settings:
    return Settings()
