# 知识库 RAG 实现说明

## 数据流

```text
上传 TXT/MD/文本 PDF（或受控官方 URL 快照）
  → 解析正文、保留页码/章节 → 来源检查 → 按 token 切块
  → BGE-M3 本地 dense embedding → Qdrant 写入
  → SQLite 提交当前有效版本

问题 + 单个 knowledge_base_id
  → 过滤当前知识库有效版本 → BM25 / dense / RRF
  → 来源检查、证据预算、编号登记 → 可选的有限次网页补充
  → DeepSeek 写作 → 引用/输出约束检查 → 服务器渲染原文链接
```

SQLite 的当前版本指针是有效性依据。向量先写入、版本后提交，失败更新留下的孤立向量不能进入当前检索。删除先使版本失效，再清理向量，避免查询依赖向量清理成功才能排除已删除资料。

## 模块

| 文件 | 作用 |
| --- | --- |
| `gpt_researcher/knowledge_base/service.py` | SQLite、文档生命周期、异步索引、Qdrant、三种检索 |
| `chunking.py` | TXT/MD/PDF 解析；400 token 块、60 token 重叠；页码/章节/字符位置 |
| `embeddings.py` | 本地 BGE-M3、模型摘要校验、CLS 池化归一化、批量编码 |
| `import_url.py` | 受控 HTTPS 官方导入、重定向检查、原始快照及来源记录 |
| `research.py` | KB 研究分支、证据编号、有限修订和引用渲染 |
| `backend/server/knowledge_base.py` | 管理、检索、状态和 HTML 预览 API |
| `frontend/kb.js` | 管理页面和任务轮询 |

`GPTResearcher` 接收 `report_source=kb_only/kb_web`、`knowledge_base_ids=[id]`。只支持单库和 `research_report`，跳过原网页规划并禁用此分支的 MCP。原网页研究仍走原入口。

## 参数与边界

- 启动脚本 `Start-RAG.ps1`，配置 `config.deepseek.rag.json`；来源策略使用 general profile，不把 DRB 专用策略当产品默认。
- BGE dense 1024 维，Qdrant 本地单客户端/单进程；不要用多个 worker 打开同一数据目录。
- `RAG_MODEL_PATH`、`RAG_DATA_PATH` 指定模型和数据；公开版本默认使用仓库内 models/bge-m3 和 data/knowledge，可用环境变量指定其他位置。
- `RAG_RETRIEVAL=bm25/dense/hybrid` 控制 Agent，默认 hybrid；管理区模式只影响预览检索。
- `RAG_DEVICE` 指定设备；当前安装 CPU torch，设置 cuda 不会自动启用 GPU。`RAG_CPU_THREADS` 默认 4；`RAG_EMBEDDING_BATCH` 默认 4，范围 1–16。
- BM25/向量候选最多各 20，RRF 常数 60。最多 6 段证据，预算约 3000 BGE tokens；分数不表示置信度。
- 单索引线程，最多 8 个在途任务；索引、查询、删除由锁保护，大文档索引期间查询可能等待。
- embedding 按内容 hash 缓存；SQLite 记录模型与切块版本，不兼容时拒绝复用，需要新数据目录重建。
- 删除是逻辑失效，不承诺清除原文件/旧报告；中断索引任务需要重新上传。

## 引用和来源

模型输出 `[K1]`、`[W1]`，服务端从本次证据表生成标题和链接。未知编号、无正文引用、自写 Markdown 链接等会被拒绝，最多修订 2 次。官方身份根据抓取记录和原始/最终域名判断，不根据文件名或正文自称“官方”判断。

若用户询问服务地址，服务端从选入上下文的片段中提取独占一行的 `NAME=http(s)://...` 配置赋值（可含引号或 `export`）。模型选择配置编号，服务端在正文后按原值展示为行内代码，并附上该片段的引用。同名变量在本地和云端示例里是不同选项；不会仅按变量名拼出地址。正文、代码围栏中直接由模型写出的 HTTP(S) 地址仍被拒绝。此版本没有解析任意 JSON、YAML 或散文中的地址。

当证据含这类配置值时，写作器要求 JSON 三字段：`status`（config / answer / insufficient）、`body`（可选的解释或普通回答）、`config_ids`（当次候选编号列表）。给模型的赋值示例拆成协议、主机和路径，原始值由服务端保留。正文用来源编号引用，配置选项只在列表中选择。未知编号、正文中自写 URL 和不一致的状态不会发布。明确点名变量并要求填写时，还会检查选项是否覆盖请求中的变量；这一检查只覆盖部分明确措辞，不代替语义评判。语言检查只统计配置回答中的自然语言部分，长度约束和代码检查仍走原报告验收。拒答仅展示服务端提示。

2026-11-20 修订验证：固定上次实际检索到的证据，用 DeepSeek 回放 V1–V6 与 H14。最终版本四个配置题都显示准确值及对应来源，两个资料不足题干净拒答，H14 同时给出两项本机赋值与路径解释。最终本轮均首稿通过或首稿拒答。这段为历史实验摘要，原始运行档案未随本仓库分发。这七题是已知回归，未据此更新原始基线，也没有重新测量新文档上的通过率。

这提供引用可追溯与来源约束，**不是逐句事实核验或完整提示注入防御**。联网触发器是启发式规则，尚未验证覆盖率。

## API

报告生成后的追问会继承该报告保存的知识库 ID 和来源模式。仅知识库模式在追问时检索最新有效版本，并复用知识库引用与答案检查流程。知识库＋联网模式继续采用有限联网补充。页面显示当前报告的追问范围，上方表单只控制下一次研究。完整说明见 [报告追问来源修复](chat-sources.zh-CN.md)。

| 方法与路径 | 用途 |
| --- | --- |
| GET / POST `/api/kb` | 列表 / 创建 |
| GET `/api/kb/jobs/{job}` | 索引状态 |
| GET / POST `/api/kb/{kb}/documents` | 文档和任务 / multipart 上传 |
| POST `/api/kb/{kb}/import-url` | `{"url":"https://..."}` |
| DELETE `/api/kb/{kb}/documents/{doc}` | 逻辑删除 |
| POST `/api/kb/{kb}/search` | `{"query":"...","mode":"hybrid","top_k":6}` |
| GET `/api/kb/{kb}/chunks/{chunk}` | HTML 转义后的原文片段 |

这是本地单用户 API，没有多用户授权隔离。搜索 `version` 参数只进一步过滤当前有效版本，不是历史全集检索；原文预览可以显示历史版本标记。

## 验证和复现

`tests/test_knowledge_base.py` 使用真实 SQLite/Qdrant 与固定小向量覆盖工程行为；`scripts/verify_rag_live.py --generate` 用真实 BGE 和 DeepSeek；`scripts/verify_rag_http.py` 验证本地 8013 的页面资源、API、WebSocket 和报告路径。

依赖声明为 `requirements-rag.txt`。先安装项目基础依赖，再安装 RAG 扩展依赖。个人环境的本地 wheel 路径快照未分发。

`scripts/setup_rag.py` 默认固定 revision `5617a9f61b028005a4858fdac845db406aefb181`；已有 manifest 时沿用其中 revision。下载后对照官方 LFS 摘要校验权重；运行时只加载本地文件。

公开版本上手说明见根目录 README。这里描述工程实现，不把功能回归当作通用检索质量结论。
