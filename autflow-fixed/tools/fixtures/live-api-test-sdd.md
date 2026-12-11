# 软件设计规格说明书（SDD）

**项目名称：** TaskFlow Mini——任务状态与审计服务<br>
**版本：** V1.0<br>
**用途：** AutoFlow 接入真实模型 API 后的全流程验收<br>
**日期：** 2026-12-11

---

## 1. 项目目标

实现一个小型、可本地运行的任务管理后端，支持创建任务、查询任务、受控状态流转和审计记录。该项目专门用于验证 AutoFlow 能否将设计规格拆成任务、编排 DAG，并由真实模型完成代码生成、测试、评审和交付。

**功能目标：**

- F1 创建任务：标题非空时创建成功并返回唯一任务 ID；标题为空时拒绝创建。
- F2 查询任务：支持按状态筛选，并返回稳定的 JSON 字段。
- F3 状态流转：只允许 `TODO → DOING → DONE`；非法跳转返回冲突且不修改原状态。
- F4 审计记录：每次成功状态变化都记录任务 ID、原状态、新状态和时间。
- F5 健康检查与持久化：服务可检查健康状态；进程重启后任务仍可读取。

**非功能目标：**

- 所有自动化测试必须在本机离线执行，不依赖外部数据库和第三方网络服务。
- 单次本地 API 操作在普通开发机上应在 500ms 内完成。
- 错误返回必须是 JSON，包含稳定的 `code` 和可读的 `message`。
- 代码必须可测试、职责清晰，不允许用空函数、TODO 或固定假结果冒充实现。

**范围外（明确不做）：** 用户登录与权限、Web 前端、消息通知、分布式部署、云数据库、文件上传。

---

## 2. 技术与实现约束

- 使用 Python 3.11+。
- 业务实现优先使用 Python 标准库；持久化使用标准库 `sqlite3`。
- 服务层与数据访问层分离；状态流转规则必须放在业务层，不能散落在路由代码中。
- 时间统一输出 ISO 8601 字符串。
- 测试使用 pytest；测试数据必须使用临时目录或临时数据库，不能污染真实运行数据。
- 服务必须提供明确的启动入口和测试命令。

---

## 3. 模块设计

### 3.1 模块划分

| 模块 | 职责 | 依赖 |
|---|---|---|
| M1 基础支撑模块 | SQLite 连接、统一 JSON 返回、错误码、时间工具和健康检查 | — |
| M2 任务管理模块 | 创建任务、查询任务、参数校验和任务持久化 | M1 |
| M3 状态审计模块 | 受控状态流转、事务处理、审计记录和审计查询 | M1, M2 |

### 3.2 M1 基础支撑模块

**主要职责：**

- 初始化 SQLite 数据库并创建表。
- 提供统一成功/失败返回结构。
- 提供 `GET /health` 健康检查。
- 提供可替换的时钟函数，便于测试审计时间。

**验收标准：**

- AC-M1-01：首次启动能自动创建所需表，重复初始化不报错。
- AC-M1-02：`GET /health` 返回 HTTP 200，JSON 中 `status` 为 `ok`。
- AC-M1-03：业务错误均返回 JSON，至少包含 `code` 和 `message`。

### 3.3 M2 任务管理模块

**主要职责：**

- 创建任务，字段为 `id`、`title`、`description`、`status`、`created_at`、`updated_at`。
- 新任务默认状态为 `TODO`。
- 查询任务列表，可选状态筛选。

**验收标准：**

- AC-M2-01：合法标题创建任务返回 HTTP 201、唯一 ID 和 `TODO` 状态。
- AC-M2-02：空标题或全空格标题返回 HTTP 400，且数据库不新增记录。
- AC-M2-03：按 `TODO`、`DOING`、`DONE` 筛选时只返回对应状态。
- AC-M2-04：不支持的筛选状态返回 HTTP 400 和稳定错误码 `INVALID_STATUS`。

### 3.4 M3 状态审计模块

**主要职责：**

- 执行任务状态变化并在同一事务中写入审计记录。
- 只允许 `TODO → DOING` 和 `DOING → DONE`。
- 提供任务审计记录查询，按发生时间升序返回。

**验收标准：**

- AC-M3-01：`TODO → DOING → DONE` 两次合法流转均成功。
- AC-M3-02：`TODO → DONE`、`DONE → DOING` 和同状态重复提交均返回 HTTP 409。
- AC-M3-03：非法流转后任务原状态保持不变，审计记录不增加。
- AC-M3-04：每次合法流转生成一条审计记录，包含任务 ID、原状态、新状态和 ISO 8601 时间。

---

## 4. 数据设计

### 4.1 task 表

| 字段 | 类型 | 约束 | 说明 |
|---|---|---|---|
| id | INTEGER | PRIMARY KEY AUTOINCREMENT | 任务 ID |
| title | TEXT | NOT NULL | 任务标题，去除首尾空格后不能为空 |
| description | TEXT | NOT NULL DEFAULT '' | 任务说明 |
| status | TEXT | NOT NULL | TODO / DOING / DONE |
| created_at | TEXT | NOT NULL | ISO 8601 创建时间 |
| updated_at | TEXT | NOT NULL | ISO 8601 更新时间 |

### 4.2 task_audit 表

| 字段 | 类型 | 约束 | 说明 |
|---|---|---|---|
| id | INTEGER | PRIMARY KEY AUTOINCREMENT | 审计 ID |
| task_id | INTEGER | NOT NULL, FK → task.id | 任务 ID |
| from_status | TEXT | NOT NULL | 原状态 |
| to_status | TEXT | NOT NULL | 新状态 |
| changed_at | TEXT | NOT NULL | ISO 8601 变化时间 |

**一致性要求：** 状态更新与审计写入必须位于同一事务；任一步失败都整体回滚。

---

## 5. 接口设计

### 5.1 健康检查

```text
GET /health
200 {"status":"ok"}
```

### 5.2 创建任务

```text
POST /api/tasks
Req  {"title":"编写验收报告","description":"整理测试证据"}
201  {"data":{"id":1,"title":"编写验收报告","status":"TODO",...}}
400  {"code":"INVALID_TITLE","message":"title 不能为空"}
```

### 5.3 查询任务

```text
GET /api/tasks
GET /api/tasks?status=DOING
200 {"data":[...]}
400 {"code":"INVALID_STATUS","message":"不支持的任务状态"}
```

### 5.4 修改状态

```text
PATCH /api/tasks/{id}/status
Req  {"status":"DOING"}
200  {"data":{"id":1,"status":"DOING",...}}
404  {"code":"TASK_NOT_FOUND","message":"任务不存在"}
409  {"code":"INVALID_TRANSITION","message":"不允许的状态流转"}
```

### 5.5 查询审计记录

```text
GET /api/tasks/{id}/audits
200 {"data":[{"from_status":"TODO","to_status":"DOING","changed_at":"..."}]}
404 {"code":"TASK_NOT_FOUND","message":"任务不存在"}
```

---

## 6. 错误处理

| 错误码 | HTTP 状态 | 含义 |
|---|---:|---|
| INVALID_TITLE | 400 | 标题为空或格式不合法 |
| INVALID_STATUS | 400 | 状态值不在允许集合中 |
| TASK_NOT_FOUND | 404 | 任务不存在 |
| INVALID_TRANSITION | 409 | 状态变化违反状态机 |
| INTERNAL_ERROR | 500 | 未预期错误；不得把堆栈直接返回给调用方 |

---

## 7. 测试设计

### 7.1 单元测试

- 创建合法任务、拒绝空标题。
- 状态机允许路径和非法路径。
- 状态变化与审计记录的事务一致性。
- 状态筛选和非法筛选值。

### 7.2 集成测试

执行完整链路：初始化数据库 → 创建任务 → 查询 TODO → 改为 DOING → 改为 DONE → 查询两条审计记录 → 重建服务对象并确认数据仍存在。

### 7.3 通过条件

- pytest 退出码为 0。
- 所有模块验收条款都有测试用例映射。
- 结构化测试报告存在且 `test_report_path` 非空。
- AI 评审报告列出被评审文件、验收对照、结论和分数。
- 工作流最终到达 `SUCCESS`，交付节点完成，运行历史可回看。

---

## 8. 交付物

- 可运行的 Python 源码。
- SQLite 初始化或迁移代码。
- pytest 自动化测试。
- 启动与测试说明。
- 结构化测试报告和 AI 评审记录。
