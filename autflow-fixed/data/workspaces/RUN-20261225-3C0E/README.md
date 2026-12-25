# 学生教室预约系统

面向本地运行的学生教室预约服务：学生通过白名单会话登录后，可查询空教室、创建预约、到场签到、取消预约；超时未签到的预约会被自动释放。服务只监听 `localhost:18765`，数据持久化到 `data/*.json`。

---

## 运行方式

### 1. 环境要求

- Python 3.9+（仅使用标准库，无第三方依赖；`requirements.txt` 为空依赖清单）
- 类 Unix 环境（`start.sh` 为 bash 脚本，需要 `bash`）
- 端口 `18765` 未被占用

### 2. 一键启动

```bash
./start.sh
```

`start.sh` 会依次完成：

1. 切换到脚本所在目录（项目根目录），保证相对路径 `data/*.json` 解析正确；
2. 若存在 `.env` 文件则自动加载（见下文「配置」）；
3. 固定导出 `HOST=127.0.0.1`、`PORT=18765`、`APP_HOST`、`APP_PORT`、`APP_ROOT`、`PYTHONPATH`；
4. 按 `.venv/bin/python3` → `venv/bin/python3` → `python3` → `python` 的顺序挑选解释器；
5. 加载唯一入口 `src.app:create_app`（工厂函数）并启动 HTTP 服务，监听 `127.0.0.1:18765`。

启动后访问：

- 学生端网页：<http://localhost:18765/>
- 就绪探针：<http://localhost:18765/api/health>（返回 200）

### 3. 等价的手动启动命令

```bash
python -m src.app
```

这是与 `./start.sh` 等价的唯一入口（`src.app:create_app`），不要另造启动脚本或入口模块。

### 4. 就绪自检

```bash
curl -s -o /dev/null -w '%{http_code}\n' http://localhost:18765/api/health
# 期望输出 200

# 确认只监听回环地址（不应出现 0.0.0.0:18765）
ss -ltnp | grep 18765
```

### 5. 运行测试

```bash
python -m pytest -q
```

测试使用统一时间基准 `T = 2030-05-20 09:50:00`（`D+1 = 2030-05-21`），不依赖运行机器的真实日期。

### 6. 停止服务

前台运行时按 `Ctrl+C` 即可；后台运行时结束对应 `python -m src.app` 进程。

---

## 配置

### 1. 配置来源

| 配置项 | 默认值 | 来源 | 说明 |
| --- | --- | --- | --- |
| `HOST` | `127.0.0.1` | `start.sh` 内置 / `.env` | 监听地址，必须保持回环地址 |
| `PORT` | `18765` | `start.sh` 内置 / `.env` | 监听端口，契约固定为 18765 |
| `APP_HOST` / `APP_PORT` | 同上 | `start.sh` 导出 | 供应用读取的别名 |
| `APP_ROOT` | 项目根目录 | `start.sh` 导出 | 数据文件与静态资源的根路径 |
| `PYTHONPATH` | 项目根目录 | `start.sh` 导出 | 保证 `src.*` 可导入 |

可选：在项目根目录创建 `.env`（`KEY=VALUE` 形式），`start.sh` 会在启动前 `source` 它。**注意**：契约要求服务只监听 `localhost:18765`，因此不建议在 `.env` 中改写 `HOST`/`PORT`；若改写，将违反「只监听 localhost:18765」的全局约束。

### 2. 数据文件（固定路径，不可改名）

| 文件 | 内容 | 说明 |
| --- | --- | --- |
| `data/students.json` | 白名单学生 | 必须包含 `2025001=张三`、`2025002=李四` |
| `data/classrooms.json` | 教室与属性 | 编号恰为 `A-101` ~ `A-110` 共 10 间；`A-101` 为 `capacity=50, multimedia=true`，其余教室 `capacity ≤ 40` |
| `data/timetable.json` | 排课占用 | 必须包含 `classroomId=A-102, date=2030-05-21, start=10:00, end=12:00` |
| `data/reservations.json` | 预约记录 | 初始为空数组；运行期由服务写入 |

四个文件必须存在且为合法 JSON，服务启动与运行期都直接读写它们；备份/迁移时整体拷贝 `data/` 目录即可。

### 3. 预约状态枚举（冻结）

`reserved` / `checked_in` / `canceled` / `released` / `expired`（全部小写，禁止使用 `active`、`confirmed` 等别名）。本轮实现不产生 `expired`。

### 4. 接口清单（冻结，不新增规格外路由）

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| `POST` | `/api/session` | 白名单登录，成功写入 `sid` Cookie 并回显 `studentId`/`name` |
| `GET` | `/api/health` | 就绪探针 |
| `GET` | `/api/classrooms` | 按楼栋/日期/起止时间/容量/多媒体查询空闲教室 |
| `POST` | `/api/reservations` | 创建预约（原子冲突检测，成功 201，冲突 409） |
| `GET` | `/api/reservations/mine` | 我的预约 |
| `GET` | `/api/reservations/{id}` | 预约详情（本人 200 / 他人 403 / 不存在 404） |
| `POST` | `/api/reservations/{id}/cancel` | 取消未签到预约，时段立即释放 |
| `POST` | `/api/reservations/{id}/checkin` | 6 位预约码签到 |
| `POST` | `/api/maintenance/release-expired` | 释放超时未签到预约，返回 `released` 计数 |

除 `/api/health`、`/api/session`、`/api/maintenance/release-expired` 外，其余接口均需携带登录后的 `sid` Cookie，未登录返回 401。

### 5. 快速冒烟（curl）

```bash
# 登录（写入 cookie.txt）
curl -s -c cookie.txt -X POST http://localhost:18765/api/session \
  -H 'Content-Type: application/json' \
  -d '{"studentId":"2025001","name":"张三"}'

# 查空教室
curl -s -b cookie.txt \
  'http://localhost:18765/api/classrooms?building=A&date=2030-05-21&start=10:00&end=12:00'

# 我的预约
curl -s -b cookie.txt http://localhost:18765/api/reservations/mine
```

---

## 已知限制

1. **仅本地单机使用**：服务只绑定 `127.0.0.1:18765`，不提供对外网/局域网访问，也不支持多实例部署；同一台机器上重复启动会因端口占用失败。
2. **JSON 文件存储，非数据库**：`data/*.json` 为全量读写，写入通过进程内锁串行化。并发安全只在**单进程**内成立；若同时启动多个服务进程指向同一 `data/` 目录，可能出现写覆盖与冲突检测失效。
3. **无真实身份体系**：登录只校验 `studentId` + `name` 是否命中 `data/students.json` 白名单，无密码、无验证码、无会话过期与刷新机制；`sid` 为服务端内存会话，**服务重启后需要重新登录**（预约数据本身持久化，不受影响）。
4. **维护接口无鉴权**：`POST /api/maintenance/release-expired` 不设鉴权与频率限制，仅依赖「只监听 localhost」作为安全边界；任何本机进程都可反复调用（接口幂等，重复调用 `released=0`）。
5. **超时释放依赖惰性检查 + 显式调用**：除调用维护接口外，受保护接口在访问时也会惰性释放已超时预约。因此若长时间无任何请求，`data/reservations.json` 中的状态可能滞后于真实时间，直到下一次请求或维护调用才被更新。
6. **时间语义**：签到窗口与超时判定基于服务进程的当前时间；测试统一使用基准 `T=2030-05-20 09:50:00`，生产使用时请确保机器时钟准确，时钟漂移会直接影响签到窗口与自动释放结果。
7. **`expired` 状态未启用**：状态枚举中保留了 `expired`，但本轮实现不会产生该状态，超时预约统一置为 `released`；下游若按 `expired` 统计将得到空集。
8. **无数据迁移与清理**：`data/reservations.json` 只增不删，长期运行会持续增长；没有归档、压缩或历史清理能力，需要人工维护。
9. **无审计与监控**：不记录访问日志到文件、无指标导出、无告警；排障只能依赖进程标准输出。
10. **前端为单页静态页面**：`static/index.html` 由服务直接提供，无构建流程、无前端路由；页面能力与上述接口一一对应，不包含管理端功能（教室/课表/白名单的增删改需直接编辑 `data/*.json` 后重启服务）。
11. **修改种子数据需重启**：`data/students.json`、`data/classrooms.json`、`data/timetable.json` 在服务启动时加载，手工编辑后需重启进程才会生效。
