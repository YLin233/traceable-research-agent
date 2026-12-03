# 来源策略 V2

实现日期：2026-11-16。模块：`gpt_researcher/sources/`；统一入口：`utils/source_policy.py`。

V2-B 为经过核实的答案渠道判断；V2-C 增加本地 shingle 文本重合检查。结果为 allow、quarantine、block；enforce 排除后两种，audit 仅记录，off 关闭。V1 仍可单独使用。

仅在评测独立性场景启用。公开版默认使用 V1，不分发本地原始参考文章、专用启动脚本和绑定本机路径的 V2 配置。

历史评测执行库含一个已核实渠道和 12 篇已知报告。渠道匹配目前针对 GitHub 数字编号 Markdown 文件，不代表识别整个互联网的答案输出。未知渠道与密集改写仍有明确失败。

主要字段：SOURCE_POLICY、SOURCE_POLICY_ENGINE、SOURCE_POLICY_PROFILE、SOURCE_POLICY_BENCHMARK、SOURCE_POLICY_BUNDLE。配置和环境变量的优先级沿用项目规则。参考文件与来源证据有 SHA-256 校验，索引损坏不能静默放行；执行时事件与暂存内容分开，报告模型不读取参考库。

公开版可运行合成测试，测试会在临时目录构造自己的参考材料。

```powershell
python -m unittest discover -s tests -p test_source_policy_v2.py -v
```

若要接入自己的 V2 参考库，需提供有权使用的参考文本及来源证据，并按照测试中的 schema 构建 bundle、计算 SHA256，再显式设置上述配置字段。历史结论范围见 [评测摘要](evaluation-summary.zh-CN.md)。

验证为离线数据和模拟外部接口；没有声称报告质量或官方榜单成绩提高。
