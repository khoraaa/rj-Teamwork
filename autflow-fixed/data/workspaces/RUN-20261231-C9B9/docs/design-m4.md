# 「候补队列与自动补位」方案与接口设计

## 设计目标
给出「候补队列与自动补位」的接口、数据结构与错误码约定

## 设计要求
写 docs/design-m4.md：接口表、字段表、异常分支

## 验收条款
- 排班满员时病人可加入候补，记录加入时间和排队位置。；验证：创建容量为 1 的排班，病人 A 预约成功后，病人 B 调用 POST /api/waitlist，请求体为 {"scheduleId":"s1"}，断言 HTTP 状态码为 201，响应 JSON 含 joinedAt 和 position 字段且 position 为 1。
- 排班未满时加入候补返回 409。；验证：创建容量为 2 且当前仅 1 条有效预约的排班，病人调用 POST /api/waitlist，断言 HTTP 状态码为 409。
- 同一病人同一排班只能有一条等待记录。；验证：病人 B 加入候补成功后再次调用 POST /api/waitlist 且 scheduleId 相同，断言 HTTP 状态码为 409。
- 取消预约后按加入时间从早到晚自动补位，最早候补转正并生成新预约。；验证：容量为 1 的排班中病人 A 预约成功，病人 B 先加入候补、病人 C 后加入候补；病人 A 调用 POST /api/appointments/{id}/cancel 后，取消接口同步完成候补补位并返回 200；随后调用 GET /api/waitlist?scheduleId=s1，断言 HTTP 状态码为 200：病人会话仅返回本人记录（每条记录 patientId 等于当前病人），管理员会话返回该排班全部记录（含病人 B、C）；断言病人 B 的记录 status 为 promoted、病人 C 的记录 status 为 waiting；调用 GET /api/appointments/mine（病人 B 会话）断言存在该排班 status 为 booked 的预约。候补记录字段至少包含 id、scheduleId、patientId、status（waiting/promoted）、position、joinedAt。GET /api/waitlist 支持可选查询参数 scheduleId（格式为字符串，非法返回 400），按角色过滤：病人仅返回本人记录，管理员返回全部记录。
- 最早候补病人存在时间冲突时跳过并尝试下一位。；验证：容量为 1 的排班 S1 中病人 A 预约成功，病人 B 加入候补；另创建与 S1 时间重叠的排班 S2 并由病人 B 预约成功；病人 C 随后加入 S1 候补；病人 A 取消 S1 预约后，断言病人 B 的候补记录仍为 waiting 且 position 保持原值不变，病人 C 的候补记录为 promoted，且 S1 的 bookedCount 为 1。被跳过的候补记录不删除、不重排 position，仅在下一次该排班发生取消释放号源时按原 position 顺序重新尝试补位；若其时间冲突已解除则可被补位，否则继续跳过。；探针：`可执行验证步骤：1) 以管理员会话调用 POST /api/schedules 创建容量为 1 的排班 S1（2030-03-05 09:00-09:30）并断言 201；2) 以病人 A 会话调用 POST /api/appointments 预约 S1 并断言 201；3) 以病人 B 会话调用 POST /api/waitlist 加入 S1 候补并断言 201；4) 以管理员会话调用 POST /api/schedules 创建与 S1 时间重叠的排班 S2（2030-03-05 09:15-09:45）并断言 201；5) 以病人 B 会话调用 POST /api/appointments 预约 S2 并断言 201；6) 以病人 C 会话调用 POST /api/waitlist 加入 S1 候补并断言 201；7) 以病人 A 会话调用 POST /api/appointments/{A的预约id}/cancel 并断言 200；8) 以管理员会话调用 GET /api/waitlist?scheduleId=S1 并断言 200，响应中病人 B 记录 status 为 waiting 且 position 保持原值，病人 C 记录 status 为 promoted；9) 以管理员会话调用 GET /api/schedules/S1 并断言 200 且 booked`
- 找不到合适候补时排班保持未满。；验证：容量为 1 的排班中病人 A 预约成功，唯一候补病人 B 存在时间冲突预约；病人 A 取消后，调用 GET /api/schedules/s1 断言 bookedCount 为 0，且病人 B 候补记录仍为 waiting。候补记录不自动过期：即使 APP_NOW 超过排班 startTime，未转正的候补记录仍保持 waiting，直到转正或病人主动退出。
- 补位不使排班超过容量。；验证：容量为 1 的排班中病人 A 预约成功、病人 B 加入候补；病人 A 取消后，调用 GET /api/schedules/s1 断言 bookedCount 为 1 且不超过 capacity。

## 结构化设计结果
```json
{
  "artifact": "design-v1",
  "endpoints": [
    {
      "id": "waitlist.join",
      "method": "POST",
      "path": "/api/waitlist",
      "success_status": 201,
      "error_statuses": [
        400,
        401,
        403,
        409
      ],
      "request": {
        "body": {
          "scheduleId": "string, required"
        }
      },
      "response": {
        "model": "WaitlistRecord",
        "fields": [
          "id",
          "scheduleId",
          "patientId",
          "status",
          "position",
          "joinedAt"
        ]
      }
    },
    {
      "id": "waitlist.list",
      "method": "GET",
      "path": "/api/waitlist",
      "success_status": 200,
      "error_statuses": [
        400,
        401
      ],
      "request": {
        "query": {
          "scheduleId": "string, optional"
        }
      },
      "response": {
        "type": "array",
        "items": "WaitlistRecord"
      }
    },
    {
      "id": "appointment.cancel",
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
          "param": "string, required"
        }
      },
      "response": {
        "model": "Appointment",
        "fields": [
          "id",
          "scheduleId",
          "patientId",
          "status",
          "note"
        ]
      }
    },
    {
      "id": "schedule.get",
      "method": "GET",
      "path": "/api/schedules/{param}",
      "success_status": 200,
      "error_statuses": [
        401,
        404
      ],
      "request": {
        "path": {
          "param": "string, required"
        }
      },
      "response": {
        "model": "Schedule",
        "fields": [
          "id",
          "doctorId",
          "date",
          "startTime",
          "endTime",
          "capacity",
          "bookedCount"
        ]
      }
    }
  ],
  "entities": [
    {
      "name": "WaitlistRecord",
      "fields": {
        "id": "string",
        "scheduleId": "string",
        "patientId": "string",
        "status": "string (waiting|promoted)",
        "position": "integer",
        "joinedAt": "string (ISO datetime)"
      }
    },
    {
      "name": "Appointment",
      "fields": {
        "id": "string",
        "scheduleId": "string",
        "patientId": "string",
        "status": "string (booked|cancelled|completed)",
        "note": "string"
      }
    },
    {
      "name": "Schedule",
      "fields": {
        "id": "string",
        "doctorId": "string",
        "date": "string (YYYY-MM-DD)",
        "startTime": "string (HH:mm)",
        "endTime": "string (HH:mm)",
        "capacity": "integer",
        "bookedCount": "integer"
      }
    }
  ],
  "public_api": [
    "src.m4.models.WaitlistRecord",
    "src.m4.models.Appointment",
    "src.m4.models.Schedule",
    "src.m4.service.join_waitlist(schedule_id: str, patient_id: str, data_dir: str | None = None, now: str | None = None) -> dict",
    "src.m4.service.list_waitlist(schedule_id: str | None = None, role: str = 'patient', user_id: str | None = None, data_dir: str | None = None) -> list[dict]",
    "src.m4.service.cancel_appointment(appointment_id: str, actor_id: str, actor_role: str, data_dir: str | None = None, now: str | None = None) -> dict",
    "src.m4.service.get_schedule(schedule_id: str, data_dir: str | None = None) -> dict"
  ],
  "design_notes": [
    "AC-M4-01: POST /api/waitlist 在排班满员时创建 WaitlistRecord，返回 201 及 joinedAt、position（从 1 开始）。",
    "AC-M4-04: POST /api/appointments/{id}/cancel 同步执行补位：按 position 升序尝试候补，跳过时间冲突者，最早可补位者转正并生成 booked 预约；GET /api/waitlist 按角色过滤（病人仅本人，管理员全部）。",
    "AC-M4-05: 被跳过的候补记录保持 waiting 且 position 不变，不删除不重排；下次取消释放号源时按原 position 顺序重试。",
    "补位不超容量：补位前检查 bookedCount < capacity，补位后 bookedCount 不超过 capacity；无合适候补时排班保持未满。",
    "错误码：非法参数 400，未登录 401，越权 403，找不到对象 404，状态冲突（未满员加入候补、重复候补、重复取消等）409。",
    "所有时间比较使用 APP_NOW 业务时间口径；候补记录不自动过期。"
  ]
}
```
