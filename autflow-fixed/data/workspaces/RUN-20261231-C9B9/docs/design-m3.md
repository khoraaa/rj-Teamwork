# 「预约与取消」方案与接口设计

## 设计目标
给出「预约与取消」的接口、数据结构与错误码约定

## 设计要求
写 docs/design-m3.md：接口表、字段表、异常分支

## 验收条款
- 病人预约未来且开放的排班成功，状态为已预约。；验证：以病人会话调用 POST /api/appointments，请求体为 {"scheduleId":"s1"}，断言 HTTP 状态码为 201，响应 JSON 的 status 为 booked。
- 同一病人重复预约同一排班返回 409。；验证：同一病人会话连续两次调用 POST /api/appointments 且 scheduleId 相同，断言第二次 HTTP 状态码为 409。
- 同一病人预约时间重叠的不同医生排班返回 409。；验证：病人先预约医生 d1 在 2030-03-05 09:00-09:30 的排班并断言 201；再调用 POST /api/appointments 预约医生 d2 在 2030-03-05 09:15-09:45 的排班，断言 HTTP 状态码为 409。
- 开始时间已到的排班不能预约，返回 409。；验证：将 APP_NOW 设为 2030-03-05T09:00:00+08:00，以病人会话调用 POST /api/appointments 预约 2030-03-05 09:00-09:30 的排班，断言 HTTP 状态码为 409；将 APP_NOW 设为 2030-03-05T08:59:59+08:00 时预约同一排班断言 HTTP 状态码为 201。判定规则：APP_NOW >= startTime 即视为开始时间已到，返回 409（状态冲突），不属于参数错误 400。
- 容量已满时预约返回 409。；验证：创建容量为 1 的排班，病人 A 预约成功（201）后，病人 B 调用 POST /api/appointments 预约同一排班，断言 HTTP 状态码为 409。
- 多个病人并发抢最后一个名额时仅一个成功，其余返回 409，无 500。；验证：创建容量为 1 的排班，使用 10 个不同病人会话并发调用 POST /api/appointments 预约同一排班，断言成功响应（201）数量为 1，其余响应状态码均为 409，且无 500；随后调用 GET /api/schedules/s1 断言 bookedCount 为 1。
- 病人取消自己的预约成功并释放号源。；验证：病人预约容量为 1 的排班后调用 POST /api/appointments/{id}/cancel，断言 HTTP 状态码为 200 且响应 status 为 cancelled；随后另一病人调用 POST /api/appointments 预约同一排班，断言 HTTP 状态码为 201。
- 管理员可取消任意预约，医生取消返回 403。；验证：以管理员会话调用 POST /api/appointments/{id}/cancel，断言 HTTP 状态码为 200；以医生会话调用同一接口，断言 HTTP 状态码为 403；以病人 B 会话调用取消病人 A 的预约，断言 HTTP 状态码为 403。医生取消自己排班上的预约同样返回 403，取消权限仅限预约所属病人本人和管理员。
- 对已取消或已完成的预约重复取消返回 409。；验证：对已取消预约再次调用 POST /api/appointments/{id}/cancel，断言 HTTP 状态码为 409；对已完成预约调用同一接口，断言 HTTP 状态码为 409。
- M3 模块的公开接口在独立测试中可完成核心行为（不启动应用服务）

## 结构化设计结果
```json
{
  "artifact": "design-v1",
  "endpoints": [
    {
      "id": "appointments.create",
      "method": "POST",
      "path": "/api/appointments",
      "success_status": 201,
      "error_statuses": [
        400,
        401,
        403,
        409
      ],
      "request": {
        "body": {
          "scheduleId": "string，必填"
        }
      },
      "response": {
        "status": 201,
        "body": {
          "id": "string",
          "patientId": "string",
          "scheduleId": "string",
          "status": "booked",
          "createdAt": "string，带时区 ISO 时间",
          "note": "string，可为空"
        }
      }
    },
    {
      "id": "appointments.cancel",
      "method": "POST",
      "path": "/api/appointments/{param}/cancel",
      "success_status": 200,
      "error_statuses": [
        401,
        403,
        404,
        409
      ],
      "request": {
        "path": {
          "param": "string，预约 id，必填"
        }
      },
      "response": {
        "status": 200,
        "body": {
          "id": "string",
          "patientId": "string",
          "scheduleId": "string",
          "status": "cancelled",
          "createdAt": "string，带时区 ISO 时间",
          "note": "string，可为空"
        }
      }
    }
  ],
  "entities": [
    {
      "name": "Appointment",
      "fields": {
        "id": "string",
        "patientId": "string",
        "scheduleId": "string",
        "status": "string，booked/cancelled/completed",
        "createdAt": "string，带时区 ISO 时间",
        "note": "string，可为空"
      }
    },
    {
      "name": "Schedule",
      "fields": {
        "id": "string",
        "doctorId": "string",
        "departmentId": "string",
        "date": "string，YYYY-MM-DD",
        "startTime": "string，HH:mm",
        "endTime": "string，HH:mm",
        "capacity": "number",
        "bookedCount": "number"
      }
    }
  ],
  "public_api": [
    "src.m3.models.Appointment",
    "src.m3.models.Schedule",
    "src.m3.service.create_appointment(patient_id: str, schedule_id: str, data_dir: str | None = None, now: str | None = None) -> dict",
    "src.m3.service.cancel_appointment(appointment_id: str, actor_id: str, actor_role: str, data_dir: str | None = None, now: str | None = None) -> dict",
    "src.api.m3.handle_request(method: str, path: str, body: dict | None = None, session: dict | None = None, data_dir: str | None = None, now: str | None = None) -> tuple[int, dict]"
  ],
  "design_notes": [
    "AC-M3-01：POST /api/appointments 仅允许 patient 角色；成功返回 201 且 status=booked。管理员调用返回 403，未登录返回 401。",
    "AC-M3-02：同一病人重复预约同一排班返回 409；由 create_appointment 在互斥锁内检查已有 booked 预约。",
    "AC-M3-04：APP_NOW >= 排班 startTime 时返回 409；now 参数用于测试注入固定业务时间，未传时读取 APP_NOW。",
    "AC-M3-06：预约写入在单进程互斥锁内完成容量检查与写入，使用临时文件加原子 rename；容量已满返回 409，不产生 500。",
    "AC-M3-08：取消权限仅限预约所属病人本人和管理员；医生或他人取消返回 403；预约不存在返回 404；已取消或已完成返回 409。",
    "AC-M4-04：取消成功后释放号源并同步触发候补补位；补位逻辑由候补模块实现，本模块在取消事务内调用其公开入口，保证状态一致。",
    "AC-APP-C06：非法参数返回 400，找不到对象返回 404，状态冲突返回 409，所有错误响应体为 JSON。",
    "接口层 src/api/m3.py 仅调用 public_api 中声明的 service 函数；handle_request 为唯一 HTTP 分发入口，支持 data_dir 与 now 注入。"
  ]
}
```
