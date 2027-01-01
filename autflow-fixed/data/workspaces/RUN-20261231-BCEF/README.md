# 校园二手商品竞价交易平台

面向校园学生的二手商品竞价交易闭环：学生发布商品 → 管理员审核 → 学生浏览与出价 →
到期扫描与延时 → 中标下单与模拟支付 → 评价与争议裁决，并提供**学生集市**与
**管理员工作台**两套明显不同的界面。

- 运行期仅使用 Python 标准库（`wsgiref` / `json` / `http`），无数据库驱动、无支付 SDK、无对象存储 SDK。
- 全部数据保存在单个本地 JSON 文件 `data/db.json`，所有写操作经进程内串行写队列执行
  “写临时文件 + 原子 rename”。
- 所有金额以**整数分**记录与比较；所有时间比较统一读取业务时间 `APP_NOW`。

## 过程记录

本工作区由 AutoFlow 平台运行 `RUN-20261231-BCEF` 生成（SUCCESS，69 节点 / 122 边，总耗时约 1.9h）。
完整运行历史见：

- `docs/run-history.md`：运行概览、执行统计、人工审批记录、69 个节点明细、关键事件时间线
- `.autflow/run-history.json`：同一份历史的机器可读版本
- `.autflow/contract.json` / `interface-manifest.json` / `frozen_tests.json`：冻结的需求契约、接口清单与验收测试
- `.autflow/reports/`：各测试节点的执行报告

---

## 运行方式

### 1. 环境要求

| 项 | 要求 |
| --- | --- |
| Python | 3.9 及以上（使用 `from __future__ import annotations`，无需额外依赖） |
| 依赖 | 运行期零第三方依赖；测试期仅需 `pytest`（见 `requirements.txt`） |
| 端口 | 固定 `3000`（`src/__init__.py` 中 `APP_PORT = 3000`，监听 `127.0.0.1`） |
| 数据目录 | 默认 `./data`，数据文件 `data/db.json` |

安装测试依赖（可选，仅跑测试时需要）：

```bash
python -m pip install -r requirements.txt
```

### 2. 启动

唯一入口为 `src.app:create_app`，唯一启动命令为：

```bash
python -m src.app
```

也可以使用仓库自带的启动脚本（等价于上面的命令，会自动优先选用 `.venv` / `venv` 中的解释器）：

```bash
bash start.sh
```

启动后访问：

| 地址 | 说明 |
| --- | --- |
| `http://127.0.0.1:3000/` | 根页面，按服务端会话角色跳转（学生 → `/student/market`，管理员 → `/admin/review`） |
| `http://127.0.0.1:3000/health` | 就绪探针，返回 200 即表示服务可用 |
| `http://127.0.0.1:3000/login` | 登录页 |

就绪自检：

```bash
curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:3000/health
```

### 3. 默认账号

首次在空数据目录启动时，应用会自动写入以下账号（已有数据不会被改动）：

| 角色 | 用户名 | 密码 | 登录后默认落地页 |
| --- | --- | --- | --- |
| 管理员 | `admin` | `adminpass` | `/admin/review`（审核队列） |
| 学生 | `student1` | `student1pass` | `/student/market`（学生集市） |
| 学生 | `student2` | `student2pass` | `/student/market`（学生集市） |

管理员只能审核、扫描、裁决与查看统计审计，**不能**出价、下单、支付、评价或发起争议（相关接口返回 403）。

### 4. 配置项

配置全部通过环境变量注入，无需修改代码：

| 环境变量 | 默认值 | 作用 |
| --- | --- | --- |
| `DATA_DIR` | `<当前工作目录>/data` | 数据目录；数据文件固定为该目录下的 `db.json`。测试或多实例隔离时指向不同目录即可 |
| `APP_NOW` | 未设置时取系统当前时间 | 业务时间（ISO 8601 字符串，如 `2025-06-01T12:00:00.000Z`）。所有“是否到期 / 是否已结束 / 倒计时”判断都读取它；出价时当前时间**到达**结束时间即视为已结束，返回 409 |
| `PORT` / 监听地址 | `127.0.0.1:3000` | 由 `src/__init__.py` 的 `APP_HOST` / `APP_PORT` 常量决定，契约固定为 3000 端口 |

示例：用独立数据目录 + 固定业务时间启动

```bash
DATA_DIR=./data_demo APP_NOW=2025-06-01T12:00:00.000Z python -m src.app
```

### 5. 测试

```bash
python -m pytest -q
```

测试覆盖：身份认证与角色隔离、商品发布与审核、浏览筛选分页、竞价与并发控制、
拍卖延时与到期扫描、订单与模拟支付、评价与争议裁决、统计与审计，以及端到端集成用例。
测试使用隔离的数据目录，不会污染 `data/db.json`。

### 6. 数据文件与备份

- 数据文件：`data/db.json`（单个 JSON 文件，包含 `users` / `sessions` / `items` / `bids` /
  `extensions` / `orders` / `reviews` / `disputes` / `audits` / `auctionScans` 等数组）。
- 写入方式：进程内串行写队列 + “写临时文件 → `os.replace` 原子 rename”，
  出价、扫描、下单、支付、争议裁决、评价等跨模块写操作共用同一队列，保证并发原子性且不丢记录。
- 备份：直接复制 `data/db.json` 即可（仓库内 `data/db.json.bak` 为一份历史备份）。
  恢复时停服 → 覆盖 `data/db.json` → 重启。

### 7. 主要接口一览

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/api/auth/login` / `/api/auth/logout` | 登录 / 登出（Cookie 会话） |
| GET | `/api/me` | 当前登录用户；未登录 401 |
| GET / POST | `/api/items` | 商品列表（关键词、分类、价格区间、状态、排序、分页）/ 创建待审核商品 |
| GET | `/api/items/{id}` | 商品详情（含出价记录）；他人待审核商品返回 404 |
| GET / POST | `/api/items/{id}/bids` | 出价记录 / 出价（低价、过期、越权、并发冲突返回 409/403） |
| GET | `/api/items/{id}/extensions` | 延时记录 |
| GET | `/api/student/items` | 我的商品 |
| GET / POST | `/api/orders` | 我的订单 / 中标者创建待付款订单（非中标者 403） |
| GET | `/api/orders/{id}` | 订单详情 |
| POST | `/api/orders/{id}/pay` | 模拟支付（重复支付 409） |
| POST | `/api/orders/{id}/reviews` | 评价（每单一次，重复 409） |
| POST | `/api/orders/{id}/disputes` | 发起争议（重复 409） |
| GET | `/api/admin/items` | 审核队列 |
| POST | `/api/admin/items/{id}/approve` / `reject` | 审核通过 / 拒绝（拒绝必须填原因） |
| POST | `/api/admin/auctions/scan` | 扫描到期拍卖，关闭商品并选出最高出价者 |
| GET | `/api/admin/disputes`、`/api/admin/disputes/{id}` | 争议列表 / 详情 |
| POST | `/api/admin/disputes/{id}/resolve` | 裁决退款 / 放款 / 驳回（重复裁决 409） |
| GET | `/api/admin/stats` | 统计：`userCount`、`itemStatusDistribution`、`orderStatusDistribution`、`openDisputeCount`、`activeAuctionCount` |
| GET | `/api/admin/audits` | 关键操作审计（支持筛选，按时间倒序） |

页面路由：`/login`、`/student/market`、`/student/items`、`/student/orders`、
`/admin/review`、`/admin/auctions`、`/admin/disputes`、`/admin/stats`、`/admin/audits`。
未登录访问受保护页面会跳转到 `/login`，未登录访问受保护接口返回 401。

---

## 已知限制

1. **单进程内存会话 + 单文件存储**：会话保存在 `data/db.json` 的 `sessions` 数组中，
   写队列是**进程内**串行队列。因此只支持单进程部署（`python -m src.app` 自带 `wsgiref` 单进程服务器），
   不支持多进程 / 多实例共享同一数据文件；如需横向扩展必须替换存储层。
2. **无真实支付**：支付为“模拟支付”，仅把订单状态从 `PENDING_PAYMENT` 推进到 `PAID` 并记录审计，
   不对接任何第三方支付渠道，也不产生真实资金流水。
3. **密码明文存储**：默认账号与注册密码以明文形式保存在 `data/db.json` 中，仅适用于教学 / 演示环境，
   生产使用前必须改为加盐哈希并迁移存量数据。
4. **无 HTTPS 与 CSRF 令牌**：服务以 HTTP 明文监听 `127.0.0.1:3000`，会话 Cookie 未加 `Secure`；
   写接口依赖同源 Cookie 会话，未额外实现 CSRF 令牌校验。对外暴露前需置于反向代理并启用 TLS。
5. **到期扫描需人工触发**：拍卖到期不会自动关闭，必须由管理员在 `/admin/auctions` 点击
   “立即扫描到期拍卖”或调用 `POST /api/admin/auctions/scan`。未扫描期间商品仍显示为 `BIDDING`，
   但出价接口会按 `APP_NOW` 判定已结束并返回 409。生产环境建议加定时任务周期性调用该接口。
6. **业务时间依赖 `APP_NOW`**：未设置 `APP_NOW` 时使用系统当前时间；一旦设置，全站时间判断
   （出价截止、延时、付款倒计时、审计时间）都以该值为准，不会随真实时间流逝自动推进，
   演示 / 测试结束后需清除该变量或手动更新。
7. **延时规则固定**：最后 2 分钟内出价自动延长结束时间，延长时长与触发窗口为代码内常量，
   未提供后台可配置项；如需调整需修改代码并重启。
8. **审计与统计为全量扫描**：`/api/admin/audits` 与 `/api/admin/stats` 每次请求都全量读取并遍历
   `data/db.json`，数据量增大后响应时间线性上升，未做索引或分页下推优化。
9. **无文件上传 / 图片存储**：商品卡片使用分类占位图，不支持上传真实图片，也不依赖对象存储。
10. **并发写为串行化而非乐观锁**：并发出价通过写队列串行执行保证不丢记录、不重复中标，
    高并发下吞吐受单队列限制；跨进程并发写同一 `db.json` 不受保护。
11. **数据文件损坏风险**：虽然写入使用“临时文件 + 原子 rename”，但若磁盘写满或进程被强杀，
    仍可能残留 `db.json.tmp` 临时文件；恢复时请以 `db.json` 为准并清理残留临时文件。
12. **无用户注册与找回密码入口**：账号由种子数据或直接编辑 `data/db.json` 维护，
    未提供注册、改密、找回密码流程。
