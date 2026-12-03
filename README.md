# 可追溯的研究智能体

基于 [GPT Researcher](https://github.com/assafelovic/gpt-researcher) 二次开发的本地研究助手，支持网页研究、持久化知识库、带来源的报告追问，以及需要确认的文档修改。

本仓库是开发工作树的公开整理版。上游已经提供研究规划、搜索、抓取和报告生成。本次扩展聚焦会话状态、知识库版本、工具执行边界与失败定位。上游提交、修改范围和许可证说明见 [UPSTREAM.md](UPSTREAM.md)，原项目介绍见 [README.upstream.md](README.upstream.md)。

## 功能

| 能力 | 行为 |
| --- | --- |
| 知识库 | 导入 TXT、Markdown 和文本型 PDF，使用 BGE-M3 dense、BM25 与 RRF 检索 |
| 文档版本 | 新索引完成后切换有效版本，索引失败时保留旧版 |
| 来源追溯 | 服务端根据证据编号生成引用，支持原文定位 |
| 报告追问 | 继承当前报告保存的来源模式与知识库绑定，知识库模式不自动切换网页搜索 |
| 工具循环 | 控制工具轮数、总调用次数与超时，保存结束原因 |
| 文档修改 | 读取指定文档、生成修改草稿、展示差异，用户确认后保存 |
| 状态恢复 | 保存报告与会话，支持刷新后继续追问 |
| 输出检查 | 检查语言、引用与结构等约束，有限修订后再发布 |

当前主要使用 HTML 前端，相关交互统一为中文。仓库仍保留上游独立 Next.js 前端，但本次新增知识库与编辑面板不在该前端实现。

## 数据流

```text
文档导入 → 解析与切块 → 本地 BGE-M3 → Qdrant → SQLite 发布有效版本
用户提问 → 来源范围与知识库绑定 → 检索与证据筛选 → DeepSeek → 校验 → 报告
报告追问 → 恢复来源绑定 → 检索当前有效文档 → 生成带引用的回答
修改请求 → 读取指定对象 → 待确认草稿 → 版本校验 → 保存或重新索引
```

“仅知识库”指不搜索网页，选中的证据仍会发送给配置的云端模型。当前版本适合本机单用户运行，默认只监听回环地址。

## 快速启动

使用 Python 3.12。以下命令在仓库根目录的 PowerShell 运行。

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install --upgrade pip
.\.venv\Scripts\python.exe -m pip install -r requirements.txt -r requirements-rag.txt
Copy-Item .env.example .env
```

编辑本机 `.env`，填写 `DEEPSEEK_API_KEY`。需要网页研究时再填写 `TAVILY_API_KEY`。默认模型名来自本项目配置，可通过 `.env` 中的模型变量改成自己账号实际可用的名称。不要把真实密钥写进配置 JSON 或前端文件。

下载固定 revision 的 BGE-M3 模型并生成校验文件。模型体积较大，下载时间取决于网络。模型保存在被 Git 忽略的 `models/bge-m3/`。

```powershell
.\.venv\Scripts\python.exe scripts/setup_rag.py
.\Start-RAG.ps1 -CheckOnly
.\Start-RAG.ps1
```

打开 `http://127.0.0.1:8000`。也可以直接运行 Python 启动器，避免依赖 PowerShell 脚本执行设置。

```powershell
.\.venv\Scripts\python.exe scripts/start_local.py
```

Linux/macOS 将解释器路径换为 `.venv/bin/python`，同样运行 `scripts/start_local.py`。保持单个 worker，本地 Qdrant 和当前文件状态管理不适合多个进程共享写入。

基础依赖含版本范围，RAG 扩展固定部分版本。公开整理过程没有重新在空白环境下载全部依赖或模型，不能把上述步骤视为已完成跨平台全新安装验收。原开发环境的本地 wheel 路径快照没有打包。

## 五分钟演示

使用 [合成演示文档](examples/knowledge/demo-service.md)，不需要真实个人或公司资料。

1. 启动服务，创建知识库并上传该文档，等待索引完成。
2. 选择“知识库研究”，询问演示服务的端口、运行环境和重试次数。
3. 点击引用，检查数字是否来自原文。
4. 在同一报告下追问配置地址，再询问文档未提供的数据库密码，观察资料不足提示。
5. 将文档重试次数从 3 修改为 5，检查差异并确认保存，索引成功后再追问。
6. 请求精简报告结论，查看待确认草稿，确认前原报告不应变化。

## 验证

不调用真实生成模型的定向回归示例。

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests/chat -p test_tool_loop.py -v
.\.venv\Scripts\python.exe -m unittest discover -s tests/chat -p test_chat_source_scope.py -v
.\.venv\Scripts\python.exe -m unittest discover -s tests/backend -p test_document_edits.py -v
.\.venv\Scripts\python.exe -m unittest discover -s tests -p test_source_policy_v2.py -v
node --test tests/frontend/report_chat.test.cjs
```

真实模型验证是显式选择项，会调用配置的 API 并使用额度。输出写入被忽略的 `outputs/`。

```powershell
.\.venv\Scripts\python.exe scripts/verify_document_edits.py --live
```

功能回归覆盖版本、工具和来源约束，不等同于通用回答准确率。历史研究与 RAG 实验的结论边界见 [评测与复盘摘要](docs/evaluation-summary.zh-CN.md)。公开版本不包含原始报告、私人聊天、抓取全文和个人求职资料。

## 文档与实现入口

- [知识库实现](docs/knowledge-base.zh-CN.md) 与 `gpt_researcher/knowledge_base/`。
- [报告追问来源](docs/chat-sources.zh-CN.md) 与 `backend/server/report_sessions.py`。
- [文档编辑](docs/document-editing.zh-CN.md) 与 `backend/server/document_edits.py`。
- [来源策略](docs/source-policy.zh-CN.md) 与 [V2 策略说明](docs/source-policy-v2.zh-CN.md)。
- [前后端分离部署](前后端分离部署.md)。
- [公开发布与排除说明](docs/public-release.zh-CN.md)。

## 当前边界

- 没有多用户权限体系，不能直接作为公开互联网服务部署。
- 引用可追溯不等于逐句事实核验，来源规则不保证识别所有未知污染。
- 只支持文本型 PDF 解析，编辑支持报告及知识库 TXT/Markdown。
- 删除影响后续检索，不自动擦除历史报告与所有快照。
- 修改报告后提供最新 Markdown，旧 Word/PDF 不会自动重新生成。
- 尚无大规模并发、复杂多轮指代或跨领域泛化的完整验收结论。
