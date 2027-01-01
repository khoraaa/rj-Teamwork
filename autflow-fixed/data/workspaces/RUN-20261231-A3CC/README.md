# 多仓 FEFO 库存分配与履约仓库管理系统

面向平台管理员、仓库主管、仓管员和货主四类角色的本地可运行多仓库存分配与履约系统：
按 FEFO 锁定批次、严格状态流转、对象级隔离、单进程并发安全，并交付四类角色明显区分的桌面端工作台。

- 唯一入口：`src.app:create_app`
- 启动命令：`python -m src.app`
- 监听端口：`1280`
- 就绪探针：`GET /api/health`
- 根页面：`GET /`

---

## 运行方式

### 1. 环境要求

- Python 3.10+（标准库 + 已声明依赖，无需数据库、消息队列、对象存储、第三方 WMS/ERP/物流接口或条码硬件）
- 依赖清单见 `requirements.txt`（fastapi / uvicorn / pydantic / python-multipart / httpx / pytest）
- 完全离线可运行，不发起任何外部网络连接

### 2. 安装依赖

```bash
python -m pip install -r requirements.txt
```

### 3. 启动服务

```bash
python -m src.app
```

或使用仓库自带脚本（等价入口，内部同样调用 `python -m src.app`）：

```bash
bash start.sh
```

启动后：

- 服务地址：`http://127.0.0.1:1280`
- 就绪探针：`curl http://127.0.0.1:1280/api/health` → `200`
- 桌面端工作台入口：浏览器打开 `http://127.0.0.1:1280/`（最小验证分辨率 1280×800）

### 4. 运行测试

```bash
python -m pytest -q
```

当前基线：59/59 通过（T60 集成联调与整体验收复核通过）。

### 5. 首次使用流程

1. 用预置管理员账号调用 `POST /api/session` 获取会话令牌（响应含 `token` 与 `user.role`）。
2. 后续所有受保护接口在请求头携带 `Authorization: Bearer <token>`；未携带返回 `401` 且 `code=UNAUTHORIZED`。
3. 管理员维护仓库（`/api/warehouses`）、货主（`/api/owners`）、SKU（`/api/skus`）与账号（`/api/accounts`）。
4. 货主创建入库计划（`POST /api/inbound-orders`），仓管员在本仓分多次收货（`POST /api/inbound-orders/{id}/receive`），每次收货生成独立批次与库存流水。
5. 货主创建出库单（`POST /api/outbound-orders`），调用 `POST /api/outbound-orders/{id}/allocate` 按 FEFO 锁定批次。
6. 仓管员按 `pick → pack → ship` 逐级流转；`ship` 扣减数量并释放锁定。
7. 主管对 `reserved=0` 的本仓批次创建盘点任务（`POST /api/count-tasks`），仓管员录入并提交，主管审批通过或带理由驳回。

---

## 配置说明

### 1. 环境变量

| 变量 | 说明 | 默认值 |
| --- | --- | --- |
| `APP_NOW` | 统一业务日期，格式 `YYYY-MM-DD`。所有日期校验、过期判断与审计时间优先使用它；未设置时使用服务器当前时间 | 未设置（服务器时间） |
| `DATA_FILE` | 本地 JSON 持久化文件路径（原子写入，写入过程不残留 `.tmp`） | 由应用默认值决定 |
| `PORT` | 监听端口 | `1280` |

示例：

```bash
APP_NOW=2025-03-10 DATA_FILE=./data/app_data.json python -m src.app
```

### 2. 业务时间语义（重要）

- `APP_NOW` 只影响业务日期，不改变系统时钟。
- 过期判定：`expiryDate` 当天仍可用，**业务日期晚于 `expiryDate` 才视为过期**。
- 过期检查可由分配、查询库存、发货前惰性触发，也可由 `POST /api/maintenance/expire-check` 显式触发。
- 已锁定后到发货前过期默认不强制拦截（按业务约定放行，风险见「已知限制」）。
- 审计记录 `occurredAt` 的日期部分等于 `APP_NOW`（未设置时为服务器日期）。

### 3. 持久化与并发

- 全部数据落在一个本地 JSON 文件（`DATA_FILE`），采用**原子写入**（先写临时文件再替换），并发创建后文件始终可被 `JSON.parse` 解析且无 `.tmp` 残留。
- 单进程内库存更新串行化（进程内锁），关键并发操作（分配、发货、盘点审批）不会超卖或双写。
- 不依赖真实数据库、消息队列、对象存储、第三方 WMS/ERP/物流接口或真实条码硬件。

### 4. 错误响应约定

所有接口统一返回 JSON；错误响应含 `code` 与 `message`：

| 状态码 | code | 含义 |
| --- | --- | --- |
| 400 | `VALIDATION_ERROR` | 参数非法 |
| 401 | `UNAUTHORIZED` | 未登录 / 令牌无效 |
| 403 | `FORBIDDEN` | 角色不匹配（对象存在但无权操作） |
| 404 | `NOT_FOUND` | 对象不存在或越权隔离 |
| 409 | `INVALID_STATE` / `OVER_RECEIVE` / `CANNOT_CANCEL` / `BATCH_LOCKED` | 非法状态、超收、不可取消、批次被锁定 |

创建类接口返回 `201`，动作类接口返回 `200`。

### 5. 状态机（不可绕过）

- 入库计划：`planned → partially_received → received`，或 `planned → cancelled`
- 出库单：`created → partially_allocated → allocated → picked → packed → shipped`；`created / partially_allocated / allocated → cancelled`
- 盘点任务：`counting → review → approved` 或 `rejected`

系统不提供直接修改批次 `quantity` 或订单状态字段的接口；非法流转返回 `409` 且 `code=INVALID_STATE`，原状态不变。

---

## 已知限制

1. **单进程模型**：并发安全依赖进程内锁，仅保证单进程内串行化。若以多 worker（如 `uvicorn --workers N`）或多实例部署，库存更新将失去串行化保证，可能出现超卖或写覆盖。当前版本明确只支持单进程运行。
2. **JSON 文件持久化**：数据规模受限于单文件读写，全量加载到内存；不适合大数据量或高并发写入场景，也不支持跨进程事务与备份回滚。文件损坏时需人工从备份恢复。
3. **无真实鉴权体系**：会话令牌为本地生成的简单令牌，无过期刷新、无密码强度策略、无多因素认证；仅适用于本地/内网演示与验收，不可直接暴露到公网。
4. **过期不强制拦截**：批次在锁定后到发货前过期，默认不拦截发货（按规格约定）。如需强拦截，需在业务侧补充策略，当前版本未提供开关。
5. **无后台定时任务**：过期标记依赖惰性触发（分配 / 查询库存 / 发货前）或显式调用 `POST /api/maintenance/expire-check`，没有常驻调度器；长时间不访问时过期状态可能滞后。
6. **无外部系统集成**：不接第三方 WMS/ERP/物流接口，不生成真实运单，不接条码/RFID 硬件；批次与单据编号为系统内部生成。
7. **无消息与通知**：无消息队列、无邮件/短信通知，状态变更仅通过接口响应与审计日志体现。
8. **审计日志只增不改**：审计日志用于追溯，不提供删除或修改接口；长期运行会持续增长，需人工归档。
9. **前端为桌面端工作台**：按 1280×800 最小分辨率验证，未做移动端适配；浏览器需支持现代 CSS（设计令牌：主色 `#0B4F6C`、成功 `#1F8A4C`、锁定 `#D97706`、过期 `#C0392B`、中性 `#6B7280`、背景 `#F5F7FA`）。
10. **业务时间依赖 `APP_NOW`**：若部署时误设 `APP_NOW`，会导致收货日期校验、过期判断与审计时间整体偏移；生产使用前请确认该变量未被设置或设置正确。
11. **无数据迁移工具**：JSON 结构变更需人工处理，未提供 schema 版本与迁移脚本。
12. **无速率限制与防重放**：接口未做限流，重复提交依赖业务幂等规则（如重复收货、重复审批返回 `409`）拦截。

---

## 交付清单

| 交付物 | 路径 | 说明 |
| --- | --- | --- |
| 应用入口 | `src/app.py` | `create_app()` 工厂 + `python -m src.app` 启动 |
| 依赖清单 | `requirements.txt` | 已声明依赖，离线可安装 |
| 启动脚本 | `start.sh` | 等价启动入口 |
| 运行与上线说明 | `README.md` | 本文档：运行方式、配置说明、已知限制 |
| 自动化测试 | `tests/` | `python -m pytest -q`，59/59 通过 |

### 上线前检查清单

- [ ] `python -m pip install -r requirements.txt` 成功
- [ ] `python -m pytest -q` 全部通过
- [ ] `python -m src.app` 启动，`GET /api/health` 返回 200
- [ ] 确认 `APP_NOW` 未设置或设置正确
- [ ] 确认 `DATA_FILE` 指向可写目录且已备份
- [ ] 确认以单进程方式运行（不使用多 worker）
- [ ] 浏览器打开 `http://127.0.0.1:1280/`，1280×800 下无横向滚动
- [ ] 四类角色均可登录并看到各自可见数据
