# ParseFlow v1.7.0 媒体与版面增强

- 视频提取内嵌文本字幕，按播放时间分页查询，支持按需生成音轨。详见[视频解析第一阶段](video-parsing-phase1.md)。
- 扫描 PDF 和独立图片支持 OCR 版面图像区域提取。详见[OCR 版面切图](ocr-layout-images.md)。
- 升级时，依赖视频默认生成 WAV 的客户端应显式传入 `media_audio_mode=normalize`。音频文件的默认归一化行为保持兼容。
- 后续迭代见[路线图](roadmap.md)。

## 发布验证

- 后端 460 项通过，1 项因本地缺少 `python-docx` 跳过。
- 前端 58 项单测、2 项真实后端 Chromium 端到端测试及生产构建通过。
- Linux 容器冒烟与签名镜像由标签对应的 GitHub Actions 验证。
