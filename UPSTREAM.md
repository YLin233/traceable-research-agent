# 上游来源与修改范围

公开整理日期为 2026 年 12 月 3 日。

- 上游项目为 [assafelovic/gpt-researcher](https://github.com/assafelovic/gpt-researcher)。
- 开发基线提交为 `3582a6841fe7dc801e2a34e34ee408641aea9bce`。
- 本目录从该基线之上的本地工作树导出，没有包含 `.git` 或原开发目录的提交历史，也不代表所有代码均由本项目作者从零编写。
- 保留上游 `LICENSE`、原有源码声明、包作者信息与前端第三方依赖许可证。原 README 保存在 `README.upstream.md`。

## 本地扩展

本地修改涉及报告与聊天状态、工具调用循环、中文词法处理、报告输出校验、来源策略、知识库生命周期、检索与引用、受控编辑及 HTML 前端。新增测试覆盖相应行为。

主要新增模块为 `gpt_researcher/knowledge_base/`、`gpt_researcher/sources/`、`backend/server/document_edits.py`、`backend/server/report_sessions.py` 以及相应前端脚本。既有模块的修改涵盖 `backend/chat/chat.py`、报告存储、研究与写作链及工具执行器。

## 公开整理时的调整

启动器、模型目录和验证输出目录改为仓库相对路径。增加示例环境文件、合成演示资料、发布检查脚本和中文项目首页。删除个人环境快照、原始评测归档、上游专用部署工作流与本地开发配置。

公开整理不会改变上游来源，也不将历史实验摘要表述为第三方独立复现结果。
