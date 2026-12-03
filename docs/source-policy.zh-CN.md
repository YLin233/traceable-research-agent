# 已知生成答案来源策略

本地修复版本：`known-answers-v1`，2026-11-12。

用于阻止已确认的第 80 题生成报告作为外部研究证据进入网页研究流程。实现位于 `gpt_researcher/utils/source_policy.py`。它是确定性的来源规则，不是事实核查器或通用提示注入防御。

## 配置

在现有配置 JSON 中加入或调整字段：

```json
{
  "SOURCE_POLICY": "enforce",
  "SOURCE_BLOCKED_URL_PREFIXES": []
}
```

- `enforce`：记录并排除命中来源，当前默认。
- `audit`：只记录 `would_block`，仍使用来源。
- `off`：关闭新增策略，适合对照或回滚。
- `SOURCE_BLOCKED_URL_PREFIXES`：额外的完整 HTTP(S) URL 路径前缀列表。匹配同域名下完整路径或子路径，避免把 `/answers-extra` 当作 `/answers`。
- 环境变量优先于配置文件；环境变量中的列表按 JSON 数组传入。
- 未知模式、非列表或无效前缀会在配置加载时抛出 `ValueError`。

内置 URL 规则只针对 `Adlik/ZTE-Nebula-DeepResearch` 的 `reports/80.md` 及已测试的 GitHub/raw 变体。正文规则要求两段从已确认页面中提取的文字同时出现，忽略大小写、空白和标点。不会根据 GitHub 域名、报告标题或普通关键词整体封禁网站。

## 接入与可观测性

`ResearchConductor` 在研究计划和搜索结果接纳时检查；`BrowserManager` 在抓取前后检查；`ContextManager.get_similar_content_by_query` 在上下文压缩前检查。需要抓取和搜索器直接提供全文的两种结果均纳入对应入口。

每次命中在当前 researcher 对象的 `source_policy_events` 列表中保存事件，并输出 `source_policy` 日志和 WebSocket 事件；独立文件是否落盘由调用方 Recorder 决定。

事件含版本、模式、阶段、规则、动作、脱敏 URL、内容 SHA-256。新增事件不保存完整正文或 URL 查询参数。UI 连接失败不撤销过滤结果。

## 验证

```powershell
# 在仓库根目录、已安装依赖的环境中运行
python -m unittest discover -s tests -p test_source_policy.py -v
```

该命令运行来源策略测试，不调用真实搜索或模型接口。历史抓取全文和回放存档不随公开版本分发，相关结论范围见 [评测摘要](evaluation-summary.zh-CN.md)。

## 边界

已知案例修复不能保证拦截其他未知报告、改写副本或短摘要。仅引用该报告两段特征的分析文章也可能命中，应按任务判断。直接读取已有向量库、MCP 自由文本和直接传入 Writer 的外部上下文没有被本次全面覆盖。历史报告不会自动清理。

增加内置规则时更新版本，同时加入正反测试。最终效果评估要使用未参与规则调试的新样本；本次回放不能证明回答质量或官方榜单分数提升。
