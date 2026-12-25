# Word 自动编号解析修复方案

状态：本地实施及验证完成（2026-12-11）。

## 现象与原因

Word DOCX 的列表编号通常来自 OOXML 编号定义，不是普通段落文本。Mammoth 提供段落编号层级元数据，但原有适配器直接生成HTML后以 `soup.get_text()` 生成纯文本，因此编号丢失，并连带影响HTML以外的Markdown、内容块、下游差异及文本特征。

## 实施方式

- 新增受资源预算保护的OOXML编号解析器，仅读DOCX，不重写原文件。
- 按正文主文档XML顺序解析段落，包括表格单元格；支持定义部件相对关系目标。
- 恢复 `numId`、`ilvl`、`abstractNum`/level文本、startOverride、level覆盖、基于样式继承、计数重启、取消编号numId=0、合法编号等关键规则。
- 支持十进制、decimalZero、小写/大写罗马数字、小写/大写字母、bullet、none；未知格式明确警告并回退十进制。
- 使用Mammoth `transform_document` 将已解析编号插入同一个Paragraph AST，再从同一HTML生成Markdown、plain text、块/表格和图片引用。编号开头合并至首个文本节点，避免粗体/链接开头让编号在纯文本中成为独立行。
- HTML编号项标记data-word-marker并关闭该li的浏览器默认marker，避免双编号；Markdown编号项输出已恢复的文字，不再额外添加1.前缀。嵌套列表内容块逐项输出，图片块不重复。
- 匹配源段落发生歧义时不猜编号，返回word_numbering_alignment警告和partial；保留Mammoth原始样式警告，避免误报所有编号已恢复。
- 同时支持编号级别w:pStyle绑定和部分lvlOverride，不用默认值覆盖未指定的原定义字段。

## 验收与已知边界

- 构造完整DOCX包测试：`i.`、`ii.`、`1`、`1.1`、表格内列表、图片同段与相邻段位置。
- 编号解析器覆盖startOverride、级别覆盖、样式basedOn、多级重启/不重启、独立numId计数、none、缺失定义和不支持格式。
- 最终后端回归510 passed、1 skipped；编号/真实DOCX/Mammoth兼容专项18 passed；Python编译及git diff --check通过。真实DOCX样本为构造包，用户原始两份文档未在本项目提供，尚未对那两份文档重新解析或验证下游审阅台特征/图片偏移。
- 编号只覆盖主文档正文流（含表格），暂不覆盖页眉/页脚列表。特殊编号格式可能警告并十进制回退。
- 下游审阅台/数据库的历史提取不会被服务自动重写。需重新解析受影响DOCX，再由下游系统重建已存正文和相似度特征。
