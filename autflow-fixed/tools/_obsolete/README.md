# tools/_obsolete —— 已下线/被取代的测试

这里的文件**不再纳入** `tools/acceptance_runner.py` 的套件表，也**不要**再拿它们判"测试跑不通"。

| 文件 | 原用途 | 现在由谁负责 |
|---|---|---|
| `discussion_test.py` | 调 `/api/discussions` 的需求讨论接口 | 该接口已不存在；现为 `/api/specs/discuss` + 规划讨论，由 `tools/multi_agent_test.py` 覆盖（已通过） |
| `codegen_flow_test.py` | 要求实现节点"执行时生成代码并落盘"的旧约定 | 现约定改为**评审关口前必须落盘真实文件**（`review_flow_test.py` 覆盖）；其桩模型只回文本代码块、不给 design-v1 的 endpoints/entities，与现行 DesignAgent 契约不符，属样本过期 |

保留原因：作为历史对照，避免后来者再踩"接口/契约已变、用例没跟着变"的坑。

新增测试请走 `tools/acceptance_runner.py`（`suite_definitions()` 里登记），保证能 `--only <name>` 单独跑，
也会出现在全量验收里。
