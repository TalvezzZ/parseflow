# ParseFlow 运维手册

本手册针对当前的**单进程、本地持久化**部署。任务记录能在重启后恢复，但任务仓库和 Worker 不是分布式实现；不要通过增加 Uvicorn Worker 或运行多个服务副本来扩容。

## 部署边界与配置

默认Docker资源限制为2 CPU、4 GiB内存；当前代码任务执行并发默认8，等待队列最多100。本节示例显式设置较保守的2任务/2模型实例，适用于受限容器起步；要体验4–8路图片处理，必须同时调整任务槽与OCR实例池，并在目标CPU/内存约束下实测。队列满返回HTTP429。Worker数或模型实例数不等于吞吐倍数。

关键配置：

```dotenv
TASK_MAX_CONCURRENT_EXECUTIONS=2
OCR_MODEL_CONCURRENCY=2
OCR_PAGE_CONCURRENCY=2
OCR_CPU_THREADS=1
TASK_QUEUE_MAX_SIZE=100
TASK_DEFAULT_TIMEOUT_SECONDS=1800
TASK_SHUTDOWN_GRACE_SECONDS=30
TASK_SHUTDOWN_CANCEL_GRACE_SECONDS=2
PARSEFLOW_STOP_GRACE_PERIOD=45s
```

Docker 停止宽限期应大于任务完成宽限期与取消清理宽限期之和，并额外留出至少 10 秒给 API 与容器进程退出。服务启动时会独占锁定 `DATA_DIR`；如果另一进程已使用同一目录，启动会失败。不要删除活动服务的数据目录中的 `.parseflow.lock` 文件。

## 1.6.0结果文件布局与升级（本地验证完成，待目标环境部署）

任务元数据继续保存在 `data/tasks/{task_id}.json`，没有引入SQL任务仓库。新任务的完整结果存放在该任务既有artifact workspace内：

```text
result/manifest.json       统一结果目录、单元与块引用
result/document.json       完整结构化文档
result/...                 单元数据块与结果表示
workbook/manifest.json     新Excel工作簿目录，schema 2
workbook/...               按Sheet保存的gzip JSONL块
```

实际相对文件位置以manifest为准，不允许客户端传入任意服务器路径。任务JSON中的 `document` 是有界预览，`result_ref` 用于定位完整结果；`GET /api/v1/tasks/{id}/result` 与 `/result/units/{unit_id}/records?offset=0&limit=100` 提供目录/分段读取，完整文档通过 `/result/document` 或artifact受鉴权下载，manifest登记资源通过 `/result/files/{storage_key}` 获取。任务内嵌产物仅前100项，其余使用 `/artifacts?offset=100&limit=100` 及返回的next_offset读取。任务历史与轮询不应自动读取完整文件。PDF/Word/PPT等Provider内部可能仍构造完整文档，文件发布并不构成对第三方解析器内存的保证。

升级时保留整个数据目录。旧任务的内嵌文档和旧Excel `workbook.sqlite`继续兼容读取，不要求先做批量迁移，不应删除旧结果数据库。新格式Excel辅助SQLite只能留在私有临时目录，不能作为最终结果或公开下载产物。

容量规划分开考虑：上传大小、ZIP解压和XML预算、有效单元格数量、完整输出字节、块大小/文件数、预览字节、可选导出字节及任务耗时。XLSX/XLSM默认允许1,048,576行、16,384列，但有效单元格默认仍为10,000,000；已有行列环境覆盖不会自动消失，升级时应检查。稀疏远端坐标不应展开为空白矩形，导出仍有独立限制。文件存储降低元数据压力，也会增加磁盘吞吐、容量与inode需求；避免盲目增加并发或把文件数当作无限资源。

结果发布遵循先完成临时数据及manifest、再原子发布文件、最后发布任务引用。异常排查需同时核对任务状态、引用、manifest和数据块，不能仅因目录存在就将任务改为成功。缺失或损坏结果应保留错误并显式重试；不要手工把未完成块拼接为可下载成功结果。删除/TTL/孤儿清理沿用任务artifact根目录，需覆盖新result/workbook子树。

本地回归及新格式性能测试已完成，见 [验证记录](file-result-storage-validation-1.6.0.md)；目标环境部署、Docker构建和生产数据恢复演练仍需在发布流程执行。

## 健康检查与指标

- `GET /health`：进程存活，不代表任务 Worker 一定可用。
- `GET /ready`：检查任务仓库、可写存储、剩余空间、Worker、Skill Registry 和生产环境所需外部工具；未就绪时返回 503。
- `GET /metrics`：Prometheus 指标，包括 HTTP 请求、任务状态、队列深度、存储大小、任务排队等待与执行时长、队列拒绝及启动恢复计数。
- `GET /api/v1/metrics`：JSON 诊断视图。

`/metrics` 的任务状态与磁盘占用快照最多缓存 15 秒；任务执行直方图和拒绝/恢复计数是进程内累计值，服务重启后会归零。任务状态本身以磁盘任务记录为准。

建议告警：

- `/ready` 持续 503；
- `parseflow_task_queue_depth` 长期接近配置上限；
- `parseflow_task_queue_rejections_total{reason="full"}` 增长；
- 任务失败/中断计数持续增长；
- `/ready` 剩余空间接近硬阈值，或 Docker 容器持续触及内存限制。

## 关闭、重启与任务恢复

正常停止时，服务先停止接收新解析任务，再在 `TASK_SHUTDOWN_GRACE_SECONDS` 内等待正在执行的任务完成；超时后取消 Worker，并最多再等待 `TASK_SHUTDOWN_CANCEL_GRACE_SECONDS` 做清理。等待队列中的任务保留为 `queued`，下次启动时重新入队；超过第一段宽限期的活动任务会标记为 `interrupted`，需要通过任务 API 显式重试，不会自动重跑。Python 协程的取消是协作式的；若 Runner 吞掉取消且仍未退出，`stop()` 会在第二段宽限期后失败返回，服务保留 `DATA_DIR` 进程锁直到容器/进程退出，Compose 的 stop grace 最终会强制终止进程。发生此错误后不要在同一进程内尝试重启 ASGI lifespan；应让容器/进程退出，再启动新进程。

推荐操作：

```bash
docker compose stop
# 检查日志和任务状态后再启动
docker compose up -d
```

不要使用 `docker compose down -v` 做普通重启；该命令会删除任务与上传数据所在的持久卷。

## 队列满或任务没有进展

1. 查询 `/api/v1/metrics` 和 `/metrics`，区分运行中的任务与排队任务。
2. 429 表示等待队列已满；等待任务完成后再提交，或在压测验证后调整队列容量。
3. 检查 `/ready`、容器 CPU/内存和剩余磁盘空间；OCR、Office 转换和媒体处理的耗时/资源特征不同，应分别观察。
4. `interrupted` 任务先检查是否有未完成产物，再显式重试；不要把增加队列容量当作增加处理能力。

## 备份与恢复

停服或对数据卷做一致性快照后，备份整个 `DATA_DIR`，至少包含上传文件、任务JSON、任务事件和artifacts。1.6.0中完整内容在result/workbook文件树，只有任务JSON备份无法恢复结果；manifest、数据块、图片和旧SQLite都应随原目录结构保存。OCR模型缓存卷可单独备份；不备份时，首次OCR处理可能需要重新获取模型。

恢复时先恢复到隔离的新数据卷，使用**一个**服务进程启动，确认 `/ready` 正常、队列恢复结果符合预期，并分别验证旧内嵌/SQLite任务、新结果目录、单元分页和完整artifact下载，再切回生产流量。检查manifest引用与校验值，定期演练恢复，不要只验证备份文件存在。

## 容量验证

使用非敏感、具有代表性的 fixture；文本、普通 PDF、扫描 PDF/OCR、Office 文件分别测试，不要只用一个小文本文件推算整体能力。

```bash
# 低负载基线
uv run python scripts/load_test.py \
  --base-url http://127.0.0.1:8080 \
  --file ./fixtures/representative.pdf \
  --jobs 2 --submit-concurrency 2

# 观察排队、429 与资源变化；不要据此自动提高生产并发
uv run python scripts/load_test.py \
  --base-url http://127.0.0.1:8080 \
  --file ./fixtures/representative.pdf \
  --jobs 8 --submit-concurrency 4
```

每次记录版本、文件类型/大小、解析模式、任务数、终态分布、排队 P50/P95、执行 P50/P95、吞吐和容器峰值 CPU/内存。脚本只报告结果，不替项目承诺固定 RPS；生产并发上限应以目标部署环境中的重复测试结果为准。

## 发布与镜像校验

版本 Tag 触发 CI 全门禁；发布任务要求 Tag 去掉 `v` 后与 `pyproject.toml` 版本一致。BuildKit 将 SBOM/Provenance 与镜像一起发布，发布任务随后对 metadata 返回的同一 digest 执行容器 smoke 和 Trivy 扫描，确认版本 Tag 仍指向该 digest 后才签名。部署时优先使用经校验的 digest，而不是可变标签。

```bash
cosign verify \
  --certificate-identity="https://github.com/<owner>/<repo>/.github/workflows/ci.yml@refs/tags/v<version>" \
  --certificate-oidc-issuer=https://token.actions.githubusercontent.com \
  ghcr.io/<owner>/<repo>@sha256:<digest>
```

## 本轮本地负载 smoke

以隔离临时数据目录启动未容器化本地 API，使用 860 字节纯文本 fixture、8 个任务和 4 路提交并发：8/8 succeeded，吞吐 50.073 tasks/s，排队 P50/P95 为 0.004/0.015 秒，执行 P50/P95 为 0.013/0.039 秒。该单次文本 smoke 只用于验证脚本与任务链路可运行；不代表容器、OCR、Office 或目标硬件容量，调高生产并发前仍需按上文在目标部署环境重复测量。
