# AutoFlow 真实 API 接入与测试指南

## 1. 测试目标

本指南验证的不是“API 能回复一句话”，而是完整链路：

`设计规格 → PM 分割任务 → DAG 编排 → 模型生成代码 → 测试代码审查 → 真执行测试 → AI 评审 → 人工审批 → 交付 SUCCESS`

配套规格：`tools/fixtures/live-api-test-sdd.md`。

## 2. 模型最低能力

用于真实执行的模型端点应支持：

- OpenAI 兼容 `/v1/chat/completions`，或 Anthropic `/v1/messages`；
- Function Calling / Tool Calls；
- 较稳定的 JSON 输出；
- 至少约 8K 输出预算或能完成中等长度代码生成；
- 允许 `write_file`、`run_command`、`finish` 这类工具调用。

只会普通聊天、但不支持工具调用的模型，可以通过“连接测试”，却无法完成代码落盘和测试执行。

## 3. 启动真实执行模式

在项目目录打开 PowerShell：

```powershell
cd C:\Users\XieZiyi\Desktop\rj-Teamwork-master\rj-Teamwork-master\autflow-fixed
$env:AUTFLOW_ENABLE_LOCAL_CODE_EXECUTION="1"
python server.py
```

必须在启动服务前设置 `AUTFLOW_ENABLE_LOCAL_CODE_EXECUTION=1`。否则即使保存了 API Key，工作流仍可能只走模拟执行。

浏览器打开 `http://127.0.0.1:8010`。

## 4. 在页面接入模型

1. 点击右上角“模型”。
2. 展开“新增一个 AI”。
3. 填写名称、服务商、Base URL、模型名和 API Key。
4. 点击“保存这个 AI”。
5. 在模型卡片上点击“测试”。
6. 只有出现“连接成功 · 模型名 · 耗时”才继续。

常用配置示例：

| 服务 | Provider | Base URL | 模型名 |
|---|---|---|---|
| OpenAI | openai | `https://api.openai.com/v1` | 使用账户实际可用的模型 ID |
| DeepSeek | deepseek/openai | `https://api.deepseek.com/v1` | `deepseek-chat` |
| 通义兼容模式 | dashscope/openai | `https://dashscope.aliyuncs.com/compatible-mode/v1` | `qwen-plus` 或账户实际模型 ID |
| Ollama | ollama/openai | `http://127.0.0.1:11434/v1` | 本机已拉取且支持工具调用的模型 |

不要把 API Key 发到聊天、截图或提交到 Git。页面只把密钥保存在本机 `data/settings.json`，接口只返回掩码。

## 5. 导入测试设计规格

保持服务运行，另开一个 PowerShell：

```powershell
cd C:\Users\XieZiyi\Desktop\rj-Teamwork-master\rj-Teamwork-master\autflow-fixed
python .\tools\import_live_api_test_spec.py
```

脚本会完成：解析规格、保存规格、PM 分割任务、生成 DAG 草稿。它不会自动启动工作流，便于先人工检查画布。

## 6. 启动前检查

- 顶部“模型”应显示“已配置”。
- 关闭“演示模式”和故障注入。
- AI 评审保持开启。
- 第一次测试建议关闭“逐步审核”，保留测试审查和 AI 评审关口。
- 画布中应能看到基础支撑在任务管理之前，状态审计在任务管理之后。
- 测试节点应依赖对应实现节点，交付节点位于末尾。

## 7. 运行时操作

1. 点击“启动运行”。
2. 实现节点运行时查看日志，确认出现模型名、`write_file` 和实际文件路径。
3. 测试节点进入 `WAITING_REVIEW` 时，打开测试代码；确认不是只有 `assert True`，并覆盖对应 AC 后再点击通过。
4. 测试失败时先看错误归属：实现错误应回退实现节点，测试代码错误才重写测试。
5. AI 评审节点出现报告后，检查被评审文件、问题、验收对照和分数，再人工通过或退回。
6. 交付审批通过后，等待运行状态变成 `SUCCESS`。

## 8. 通过标准

- 模型连接探针成功。
- 运行模式为 `llm`，不是 `mock`。
- 工作区 `data/workspaces/RUN-.../` 中存在非空源码和测试文件。
- 测试节点输出有通过数、总数、结构化报告，且 `test_report_path` 非空。
- AI 评审报告使用已配置模型，并列出真实文件和验收对照。
- 结束节点成功，运行状态为 `SUCCESS`。
- 历史回看中可以看到节点日志、产物和审批记录。

## 9. 常见错误

| 现象 | 原因 | 处理 |
|---|---|---|
| HTTP 401/403 | Key 错误、余额或模型权限不足 | 去供应商控制台检查 Key 和模型权限 |
| HTTP 404 | Base URL 路径错误 | OpenAI 兼容地址通常填到 `/v1` |
| HTTP 429 | 限流或额度不足 | 降低并发、稍后重试或检查余额 |
| `E-NETWORK` | 网络、代理、DNS 或服务端不可达 | 先点击模型卡片“测试”排查 |
| `E-TIMEOUT` | 模型太慢或任务太大 | 提高 timeout，或使用更快模型 |
| `E-FORMAT` | 模型没有按 JSON/设计契约输出 | 换更稳定的指令模型，确认支持 JSON 输出 |
| 一直不写文件 | 模型不支持工具调用，或服务没以真实执行模式启动 | 确认 Tool Calls；重启前设置 `AUTFLOW_ENABLE_LOCAL_CODE_EXECUTION=1` |
| 测试报告路径为空 | 测试执行器未真正运行或被错误路由 | 查看测试节点是否调用 TestRunnerAgent；当前版本已包含对应修复 |

