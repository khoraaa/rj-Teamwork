# 多租户工单与 SLA 管理平台

为企业内部与外包服务台提供多租户隔离的工单受理、协作、SLA 计算、告警、统计、审计与角色化浏览器工作台。

- 纯 Python 标准库实现（`http.server`/`wsgiref`、`json`、`threading`、`uuid`、`datetime`），无第三方运行时依赖。
- 运行期只读写本地 `data/` 目录下的 JSON 文件，不连接任何数据库或外部服务。
- 唯一应用入口：`src.app:create_app`；唯一启动命令：`python -m src.app`。

## 运行方式

### 1. 环境要求

- Python >= 3.10（已验证 Python 3.13）（仅标准库）。
- 可选：`pytest`，仅在执行测试时需要（`requirements.txt` 中不包含任何运行时第三方依赖）。
- `jq`（可选）：用于按验收脚本校验 `data/*.json` 合法性（`jq empty data/tickets.json`）。

### 2. 启动

Windows PowerShell（在生成项目目录中执行）：

```powershell
.\start.ps1
# 或：
.\.venv\Scripts\python.exe -m src.app
```

浏览器打开 <http://127.0.0.1:8000>。首次使用时：

- 平台用户名：`platform_admin`
- 本地演示密码：`Passw0rd!`
- 租户 ID：留空。
- 在平台页面创建租户和租户管理员，再切换到对应租户账号。
- 首次初始化前可设置 `$env:APP_BOOTSTRAP_PASSWORD = '你的初始密码'`；只影响新数据目录，已有账号不会被覆盖。

Linux/macOS 方式（选用 `.venv` / `venv` 的解释器，否则回退到 `python3`）：

```bash
./start.sh
```

等价的标准启动命令（与契约一致）：

```bash
python -m src.app
```

默认监听 `127.0.0.1:8000`，启动后可访问：

| 用途 | 地址 |
| --- | --- |
| 就绪探针 | `GET /health` → `200` |
| 根页面（登录入口） | `GET /` |
| 员工工作台 | `GET /app/employee` |
| 坐席工作台 | `GET /app/agent` |
| 租户管理员工作台 | `GET /app/tenant-admin` |
| 平台管理员工作台 | `GET /app/platform-admin` |

未登录访问 `/app/*` 角色页面返回 `302` 跳转到登录入口；有效会话访问对应角色页面返回 `200`，页面内容按角色隔离。

### 3. 配置项

配置全部来自环境变量（`start.sh` 已透传，可直接 `export` 后执行）：

| 变量 | 默认值 | 说明 |
| --- | --- | --- |
| `HOST` / `APP_HOST` | `127.0.0.1` | 监听地址（`HOST` 优先） |
| `PORT` / `APP_PORT` | `8000` | 监听端口（`PORT` 优先） |
| `APP_DATA_DIR` | `data` | JSON 数据目录，相对路径基于仓库根目录 |
| `APP_BOOTSTRAP_PASSWORD` | `Passw0rd!`（本地演示） | 仅首次初始化平台管理员时使用，已有账号不变 |
| `APP_NOW` | 未设置（使用系统时间） | 统一业务时间，形如 `2025-01-06T09:00:00Z`；设置后所有 SLA 计算、期限与告警均以此为"当前时间" |
| `PYTHON` | `.venv/bin/python` → `venv/bin/python` → `python3` | `start.sh` 选用的解释器 |

示例（固定业务时间用于回归验证）：

```bash
APP_NOW=2025-01-06T09:00:00Z PORT=8000 ./start.sh
```

### 4. 数据文件（运行期状态）

| 文件 | 内容 |
| --- | --- |
| `data/tickets.json` | 工单对象数组；所属员工字段为 `created_by`，受理坐席为 `assignee_id`，含 `version` 乐观锁版本号 |
| `data/sla.json` | 按 `tenant_id` 索引的对象，含 `work_hours`、`holidays`、`policies`（P1/P2/P3/P4）、`alerts` |
| `data/*.json`（其余） | 租户、账号、会话、评论、审计等模块数据，均由同一 `data/` 目录管理 |

写入采用"版本号/冲突检测 + 临时文件原子替换"，单进程下并发写不会产生半写文件或丢单；`data/` 下的 `.bak` 为上次写入的快照，可用于人工比对或恢复。

### 5. 首次使用与账号引导

- 首次启动（`data/` 为空）时应用会自动初始化平台管理员账号与默认租户 SLA 配置，引导逻辑见 `src/m1/service.py` 的 `_bootstrap`；默认平台管理员为 `platform_admin / Passw0rd!`（租户留空）；可在首次初始化前使用 `APP_BOOTSTRAP_PASSWORD` 覆盖。建议用平台管理员 `POST /api/platform/users` 建立独立运维账号。
- 平台管理员创建租户：`POST /api/tenants`；在租户内建号：`POST /api/tenants/{tenantId}/users`。
- 登录：`POST /api/auth/login`，请求体 `{"tenant_id","username","password"}`，成功后在名为 `session_id` 的 Cookie 上写入会话；`GET /api/auth/me` 返回 `{id,user_id,tenant_id,role}`（`id` 与 `user_id` 相同）。
- 角色取值：`employee`（甲方员工）、`agent`（租户坐席）、`tenant_admin`（租户管理员）、`platform_admin`（平台管理员）。

### 6. 错误语义（所有 `/api/*` 统一 JSON）

除 `/app/*` 页面路由外，`/api/*` 一律返回 JSON，错误响应含固定 `error.code`：

| HTTP | `error.code` | 场景 |
| --- | --- | --- |
| 400 | `VALIDATION_ERROR` | 参数缺失/非法，如解决工单缺少说明 |
| 401 | `UNAUTHENTICATED` | 未登录或会话失效 |
| 403 | `FORBIDDEN` | 已登录但无权限（如平台管理员读取工单正文、员工尝试解决工单） |
| 404 | `NOT_FOUND` | 对象不存在或跨租户/跨用户不可见（不泄露存在性） |
| 409 | `INVALID_TRANSITION` | 非法状态流转 |
| 409 | `VERSION_CONFLICT` | 旧版本更新或并发解决冲突 |

### 7. 测试

```bash
python -m pytest -q
python -m pytest -q tests/test_integration.py tests/test_http_acceptance.py
```

测试通过 `APP_NOW` 固定业务时间，并在临时目录/隔离的工作区内操作 `data/`，不会连接外部服务。

### 8. 停止与清理

`Ctrl+C`（或向进程发送 `SIGTERM`）即可停止服务。重置环境只需停止进程后删除 `data/` 下运行期 JSON 文件并重新启动（应用会重建初始数据）。生产或长期环境请先备份 `data/tickets.json` 与 `data/sla.json`。

## 已知限制

1. **单进程假设**：并发安全依赖进程内锁 + 版本号校验 + 文件原子替换，仅保证单进程正确性。多进程/多实例共享同一 `data/` 目录时可能出现跨进程覆盖写，需自行引入外部锁或独立数据目录。
2. **JSON 全量读写**：每次写操作都会重写整份 JSON 文件，工单量增大后延迟线性上升，仅适用于中小数据量（数千级工单）；不具备索引、事务与跨文件一致性保证。
3. **无数据库/无外部服务**：无迁移工具、无副本、无备份策略；`data/*.json.bak` 仅保留最近一次写前快照，误删或磁盘损坏无法自动恢复。
4. **会话存储为进程内/本地文件**：重启后会话可能失效，需要重新登录；无刷新令牌、无多设备会话管理、无强制踢下线接口。
5. **无 HTTPS 与安全加固**：内置 HTTP 服务器为明文，`session_id` Cookie 已设置 `HttpOnly; SameSite=Lax`，本机 HTTP 未设置 `Secure`，也未限流、无验证码、不提供密码过期与重置流程与登录审计告警；上线必须置于反向代理与内网/网关之后。
6. **口令与凭据管理**：默认平台管理员账号由首次启动引导生成，需在交付后立即替换；`data/` 中密码以不可逆摘要保存，但数据文件本身无加密。
7. **SLA 日历能力边界**：只支持固定周工作日（`weekdays`）+ `start`/`end` 单段工作时段 + `holidays` 列表；不支持分段工时、调休补班、多时区轮班与自定义节假日地区。挂起（`pending`）默认不暂停计时，如需暂停须在设计上另行约定，当前实现与契约保持一致。
8. **告警与扫描**：告警由扫描任务写入 `data/sla.json` 的 `alerts`，依赖进程运行或外部触发；进程停机期间不会产生"到期前"告警。`DUE_SOON` 的判定阈值与扫描频率为固定实现，未开放按租户配置。
9. **时区**：所有时间以 UTC ISO8601（`...Z`）存储和返回；`work_hours.timezone` 当前按 `UTC` 处理，配置接口拒绝非 UTC 时区，非 UTC 使用方需按 UTC 换算工作日边界。
10. **页面层能力**：`/app/*` 为服务端渲染 + 原生 JS 的单页工作台，支持登录、工单列表/详情、评论、流转、SLA 策略、统计、审计与平台管理；不含移动端适配、国际化、导出报表与批量操作，页面字段与操作按钮严格按角色渲染，非角色所需内容在服务端即不下发。
11. **测试与验收范围**：`tests/` 中的集成与 HTTP 验收用例依赖 `APP_NOW` 固定时间与预置数据；修改 `data/` 中已有内容（手工编辑 JSON 或删除字段）会直接破坏数据一致性假设，请通过接口变更数据。
12. **遗留风险清单（上线前必须确认）**：
    - 反向代理/端口/HTTPS 终止与 `session_id` Cookie 属性需在网关层补齐。
    - 首次引导的管理员口令必须重置，并登记租户与账号清单。
    - `data/` 目录需纳入定时备份（建议对目录下全部 JSON 文件做快照），并确认磁盘空间与文件权限（仅运行用户可读写）。
    - 若未来从单进程扩展为多实例，必须先替换当前文件级并发方案。
    - 确认 `APP_NOW` 在生产环境**不设置**（否则 SLA 期限与告警将固定在人为时间）。


## 本次运行验证

- AutoFlow 运行编号：`RUN-20270101-76FC`。
- 集成节点 N55 实际执行工作区全量测试：`190 passed`，退出码 0。
- `tests/test_http_acceptance.py` 覆盖原始 30 条模块验收场景，包含真实 HTTP、四角色页面、并发创建/解决、SLA 日历与重启持久化；`tests/test_supervised_regression.py` 覆盖评审发现的缺陷。
- 四个角色服务端页面的内联 JavaScript 均通过 `node --check` 语法检查。此项不等同于逐按钮浏览器自动化测试。
- 只支持单进程本地 JSON 部署；SLA 扫描可从租户管理员页面手动触发。
