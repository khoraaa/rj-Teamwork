# 「排班管理」方案与接口设计

## 设计目标
给出「排班管理」的接口、数据结构与错误码约定

## 设计要求
写 docs/design-m2.md：接口表、字段表、异常分支

## 验收条款
- 管理员创建合法排班成功并返回 201。；验证：以管理员会话调用 POST /api/schedules，请求体为 {"doctorId":"d1","date":"2030-03-05","startTime":"09:00","endTime":"09:30","capacity":1}，断言 HTTP 状态码为 201，响应 JSON 含 id、doctorId、date、startTime、endTime、capacity 字段且 capacity 等于 1。
- 开始时间不早于结束时间时创建排班返回 400。；验证：以管理员会话调用 POST /api/schedules，请求体 startTime 为 09:30、endTime 为 09:00，断言 HTTP 状态码为 400；startTime 与 endTime 相等（如 09:00-09:00）断言 HTTP 状态码为 400；时间格式非法（如 "9:00"、"25:00"）断言 HTTP 状态码为 400。规则：startTime 必须严格早于 endTime，时间格式必须为 HH:mm（00:00-23:59）。
- 容量超出合理范围时创建排班返回 400。；验证：以管理员会话调用 POST /api/schedules，分别提交 capacity 为 0、51、1000 的请求，断言三次 HTTP 状态码均为 400；再提交 capacity 为 1 和 50 的请求，断言 HTTP 状态码均为 201。容量合法区间固定为 1-50（含边界），超出即 400。
- 排班日期早于当前业务日期时创建排班返回 400。；验证：将 APP_NOW 设为 2030-03-05T08:00:00+08:00，以管理员会话调用 POST /api/schedules，请求体 date 为 2030-03-04，断言 HTTP 状态码为 400；请求体 date 为 2030-03-05（当天）断言 HTTP 状态码为 201。业务日期以 APP_NOW 的 +08:00 时区日期为准，date 等于当天允许创建。
- 同一医生同一天时间重叠的排班创建返回 409。；验证：先以管理员会话创建医生 d1 在 2030-03-05 09:00-09:30 的排班并断言 201；再调用 POST /api/schedules 创建 d1 在 2030-03-05 09:15-09:45 的排班，断言 HTTP 状态码为 409。
- 不同医生同一时段可同时创建排班。；验证：以管理员会话调用 POST /api/schedules 创建医生 d2 在 2030-03-05 09:00-09:30 的排班，断言 HTTP 状态码为 201。
- 按医生、科室、日期筛选排班返回匹配结果。；验证：以病人会话调用 GET /api/schedules?doctorId=d1&departmentId=dept1&date=2030-03-05，断言 HTTP 状态码为 200，响应 JSON 中每条记录的 doctorId 为 d1、departmentId 为 dept1、date 为 2030-03-05。
- M2 模块的公开接口在独立测试中可完成核心行为（不启动应用服务）

## 结构化设计结果
```json
{
  "artifact": "design-v1",
  "endpoints": [
    {
      "id": "POST /api/schedules",
      "method": "POST",
      "path": "/api/schedules",
      "success_status": 201,
      "error_statuses": [
        400,
        401,
        403,
        409
      ],
      "request": {
        "body": {
          "doctorId": "string, required",
          "departmentId": "string, optional",
          "date": "string YYYY-MM-DD, required",
          "startTime": "string HH:mm, required",
          "endTime": "string HH:mm, required",
          "capacity": "integer 1-50, required"
        }
      },
      "response": {
        "status": 201,
        "body": {
          "id": "string",
          "doctorId": "string",
          "departmentId": "string",
          "date": "string",
          "startTime": "string",
          "endTime": "string",
          "capacity": "integer",
          "bookedCount": "integer"
        }
      }
    },
    {
      "id": "GET /api/schedules",
      "method": "GET",
      "path": "/api/schedules",
      "success_status": 200,
      "error_statuses": [
        401
      ],
      "request": {
        "query": {
          "doctorId": "string, optional",
          "departmentId": "string, optional",
          "date": "string YYYY-MM-DD, optional"
        }
      },
      "response": {
        "status": 200,
        "body": {
          "items": [
            {
              "id": "string",
              "doctorId": "string",
              "departmentId": "string",
              "date": "string",
              "startTime": "string",
              "endTime": "string",
              "capacity": "integer",
              "bookedCount": "integer"
            }
          ]
        }
      }
    },
    {
      "id": "GET /api/schedules/{param}",
      "method": "GET",
      "path": "/api/schedules/{param}",
      "success_status": 200,
      "error_statuses": [
        401,
        404
      ],
      "request": {
        "path": {
          "param": "string schedule id"
        }
      },
      "response": {
        "status": 200,
        "body": {
          "id": "string",
          "doctorId": "string",
          "departmentId": "string",
          "date": "string",
          "startTime": "string",
          "endTime": "string",
          "capacity": "integer",
          "bookedCount": "integer"
        }
      }
    }
  ],
  "entities": [
    {
      "name": "Schedule",
      "fields": {
        "id": "string",
        "doctorId": "string",
        "departmentId": "string",
        "date": "string",
        "startTime": "string",
        "endTime": "string",
        "capacity": "integer",
        "bookedCount": "integer"
      }
    }
  ],
  "public_api": [
    "src.m2.models.Schedule",
    "src.m2.service.create_schedule(doctor_id: str, date: str, start_time: str, end_time: str, capacity: int, department_id: str = '', data_dir: str | None = None, now: str | None = None) -> dict",
    "src.m2.service.list_schedules(doctor_id: str | None = None, department_id: str | None = None, date: str | None = None, data_dir: str | None = None) -> dict",
    "src.m2.service.get_schedule(schedule_id: str, data_dir: str | None = None) -> dict",
    "src.api.m2.handle_request(method: str, path: str, body: dict | None = None, query: dict | None = None, session: dict | None = None, data_dir: str | None = None, now: str | None = None) -> tuple[int, dict]"
  ],
  "design_notes": [
    "AC-M2-01: POST /api/schedules 由管理员会话调用，成功返回 201 及包含 id、doctorId、date、startTime、endTime、capacity 的 JSON；响应实体 Schedule 字段集合与冻结响应模型一致。",
    "AC-M2-02: create_schedule 校验 startTime/endTime 必须为 HH:mm（00:00-23:59）且 startTime 严格早于 endTime，否则返回 400。",
    "AC-M2-03: capacity 必须为 1-50 的整数（含边界），否则返回 400。",
    "AC-M2-04: 业务日期取 APP_NOW 的 +08:00 时区日期；date 早于当天返回 400，等于当天允许创建。",
    "AC-M2-05/06: 同一医生同一天时间区间重叠返回 409；不同医生同一时段允许创建。",
    "AC-M2-07: GET /api/schedules 支持 doctorId、departmentId、date 可选筛选，返回匹配的排班列表。",
    "错误处理：未登录 401，非管理员创建 403，参数非法 400，时间冲突 409，排班不存在 404；响应体统一为 JSON。",
    "数据持久化使用本地 JSON，写操作采用单进程互斥锁与临时文件原子 rename；测试可通过 data_dir 与 now 注入临时数据和固定业务时间。"
  ]
}
```
