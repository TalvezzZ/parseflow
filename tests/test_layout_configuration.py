from app.config import Settings


def test_layout_image_settings_are_applied_to_both_ocr_providers(monkeypatch):
    import app.skills.registry as module
    settings = Settings(_env_file=None, ocr_layout_images_enabled=True, ocr_layout_model_name="PP-DocLayout-M",
                        ocr_layout_threshold=.6, ocr_layout_max_total_size_mb=8,
                        ocr_model_concurrency=4, ocr_page_concurrency=4, ocr_cpu_threads=1)
    monkeypatch.setattr(module, "get_settings", lambda: settings)
    registry = module.create_default_registry()
    pdf = registry.get("pdf.parse").providers.get("pdf.ocr.paddle")
    image = registry.get("image.parse").providers.get("image.ocr.paddle")
    for provider in (pdf, image):
        assert provider.layout_enabled is True
        assert provider.model_concurrency == 4
        assert provider.cpu_threads == 1
        assert provider.layout_model_name == "PP-DocLayout-M"
        assert provider.layout_threshold == .6
        assert not hasattr(provider, "layout_max_images")
        assert "ocr_layout_max_images" not in Settings.model_fields
        assert provider.layout_max_total_bytes == 8 * 1024 * 1024


def test_layout_detection_can_be_explicitly_disabled(monkeypatch):
    import app.skills.registry as module
    monkeypatch.setattr(module, "get_settings", lambda: Settings(_env_file=None, ocr_layout_images_enabled=False))
    registry = module.create_default_registry()
    assert registry.get("pdf.parse").providers.get("pdf.ocr.paddle").layout_enabled is False
    assert registry.get("image.parse").providers.get("image.ocr.paddle").layout_enabled is False
