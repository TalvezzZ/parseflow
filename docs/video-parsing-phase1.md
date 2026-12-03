# 视频解析第一阶段优化方案

日期：2026-11-16。状态：本地实现及验证完成。基于v1.6.0文件结果架构；本轮未改项目版本、提交、打标签、发布或重启部署。

最终验证：后端331 passed、1 skipped；前端53 passed、生产构建通过；OpenAPI契约已同步。真实FFmpeg短样本验证无音轨文本字幕、多条同起点字幕分页、视频默认跳过WAV/显式标准化、非零容器起点的播放器相对字幕、完整下载与重试参数保留。进程单测覆盖协程取消、取消标记、总超时、stdout/stderr限制、运行时输出和磁盘预算。构建产物+模拟API的Chromium检查覆盖1440px桌面和390px手机、按需时间轴请求、同起点游标及无页面横向溢出。未执行长视频容量、生产部署或新一轮真实OCR端到端测试。

## 目标

现有video.prepare从强制生成音轨升级为按需、多阶段媒体解析。保证取消真正停止FFprobe/FFmpeg、资源预算在生成期间生效、文本字幕成为带原始时间轴的结构化内容。暂不接入ASR、抽帧OCR、视觉大模型或说话人分离，不把阶段成功解释为视频内容已完全识别。

## 阶段和默认行为

- 探测阶段：验证容器、有限正时长、视频/音轨/字幕元数据。未找到音轨的视频仍能输出元信息和字幕。
- 字幕阶段：auto优先合适的文本字幕（语言/默认标记/非forced），skip跳过，extract显式要求提取；可指定轨索引。图片字幕明确unsupported，不隐式OCR。
- 音频阶段：auto在视频默认跳过、独立音频保留标准化行为；skip跳过；normalize明确生成16kHz单声道PCM WAV。估算输出，运行时监控字节、磁盘余量和线程数。
- 阶段独立记录success/skipped/failed及原因。自动模式缺少可用字幕不使元数据任务失败；显式提取要求未满足则partial，致命探测、预算、取消错误不得伪装成功。

## 结构化结果

DocumentResult类型为video/audio。metadata.media保存时长、轨道、阶段状态、选中轨道、content_scope和subtitle_available；transcript_available=false与asr_status=not_requested保持真实。字幕正文以blocks保存，metadata含start_ms,end_ms,source=embedded_subtitle,stream_index,cue_index。保留FFmpeg转换生成的SRT（原视频字幕轨可能是ASS/mov_text等，并非原始字幕文件），并输出规范化时间轴JSONL；本阶段不生成VTT。重叠字幕保留，不删除不同时刻的重复话语；仅完全相同的区间与文本可以去重。限制字幕总字节、cue数量、单cue大小。

统一结果存储保存完整文档、片段块、文本及产物，任务记录仅预览；新增timeline分页接口按(start_ms,cue_index)游标返回完整片段，不因同开始时间丢失内容。时间轴使用播放器相对时间，不是容器绝对PTS；保留source_start_time与duration_basis，不移除静音后重算。时长目前依赖FFprobe的format.duration做保守预算：特殊非零起始时间容器可能高估播放时长，导致提前拒绝或高估WAV预算；不对未知格式盲目减start_time。

## 运行边界

- 使用asyncio可终止子进程与有界stdout/stderr，取消/总deadline/预算失败先kill并wait再清理。
- 工作区内私有staging，完成后发布，避免半成品出现在下载目录；禁止覆盖已有同名结果。
- 运行期间检查输出量和磁盘，FFmpeg线程数受控；媒体并发独立限制为默认1，并仍受现有全局任务队列/Worker限制。本轮未引入独立媒体队列或公平调度，排队中的媒体任务仍可能占用全局Worker等待名额，不宣称所有文档永不受影响。
- 视频公共上传默认提升至500MiB（VIDEO_MAX_UPLOAD_SIZE_MB=500），其他文件含音频保持100MiB通用限制；能力接口按后缀公布预算，前端与服务端一致。媒体Provider2GiB上限不覆盖上传策略。上传边界用缩小预算测试验证，不宣称已实传500MiB样本。
- 不实现自动断点续跑；本轮结果阶段化并保留参数和阶段结果，失败任务可整体重试；阶段状态主要在结果完成后展示，不宣称已提供实时每阶段事件推送。片段级ASR续跑留待后续。

## 接口与UI

上传接口新增受控可选字段media_audio_mode、media_subtitle_mode、audio_stream_index、subtitle_stream_index、subtitle_language；持久化到任务记录，重试保留。旧请求无需修改。内部MediaPrepareRequest同步字段。前端仅音视频文件展示相关选项。概览展示范围与各阶段状态，字幕时间轴按需分页，提供字幕/完整结果下载，不声称ASR或画面已解析。

## 验收

真实短视频覆盖有/无音轨、有/无文本字幕、多轨语言、图片字幕策略、显式音频导出。测试总超时、取消后进程回收/无后续写入、输出与磁盘限制、坏时长、日志限制、字幕重叠和相同时间分页。全套后端、前端单测/构建、API契约、旧音频集成回归通过。未执行的长视频容量、浏览器或部署检查如实记录。
