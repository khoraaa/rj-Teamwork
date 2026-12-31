# 「医生就诊完成与预约查询」方案与接口设计

## 设计目标
给出「医生就诊完成与预约查询」的接口、数据结构与错误码约定

## 设计要求
写 docs/design-m5.md：接口表、字段表、异常分支

## 验收条款
- 医生完成自己排班上的预约成功，状态变为已完成并记录备注。；验证：以医生会话调用 POST /api/appointments/{id}/complete，请求体为 {"note":"已就诊"}，断言 HTTP 状态码为 200，响应 JSON 的 status 为 completed 且 note 为“已就诊”。
- 完成就诊未填写备注返回 400。；验证：以医生会话调用 POST /api/appointments/{id}/complete，请求体为 {"note":""}，断言 HTTP 状态码为 400。
- 医生完成非自己排班上的预约返回 403。；验证：以医生 d2 会话调用 POST /api/appointments/{id}/complete 完成医生 d1 排班上的预约，断言 HTTP 状态码为 403。
- 已取消或已完成的预约不能再次完成，返回 409。；验证：对已取消预约调用 POST /api/appointments/{id}/complete，断言 HTTP 状态码为 409；对已完成预约再次调用同一接口，断言 HTTP 状态码为 409。
- 病人只能查看自己的预约。；验证：以病人 A 会话调用 GET /api/appointments/mine，断言 HTTP 状态码为 200 且响应中每条记录的 patientId 均为病人 A。
- 医生可按日期查看自己排班的预约。；验证：以医生会话调用 GET /api/appointments?date=2030-03-05，断言 HTTP 状态码为 200 且响应中每条记录的 doctorId 等于当前医生；以管理员会话调用同一接口断言返回全部预约；以病人会话调用 GET /api/appointments 断言 HTTP 状态码为 403（病人查看自己的预约只能使用 GET /api/appointments/mine，调用 GET /api/appointments 属于越权）。接口按角色自动过滤：医生仅返回本人排班预约，管理员返回全部，病人返回 403；date 为可选查询参数，格式为 YYYY-MM-DD，格式非法返回 400。
- 管理员可查看全部预约。；验证：以管理员会话调用 GET /api/appointments，断言 HTTP 状态码为 200 且响应包含不同医生、不同病人的预约记录。
- M5 模块的公开接口在独立测试中可完成核心行为（不启动应用服务）

## 结构化设计结果
```json
{
  "artifact": "design-v1",
  "endpoints": [
    {
      "id": "M5-COMPLETE-APPOINTMENT",
      "method": "POST",
      "path": "/api/appointments/{id}/complete",
      "success_status": 200,
      "error_statuses": [
        400,
        401,
        403,
        404,
        409
      ],
      "request": {
        "path_params": {
          "id": "string，预约 ID，必填"
        },
        "body": {
          "note": "string，就诊备注，必填且去除首尾空白后不能为空"
        }
      },
      "response": {
        "status": "completed",
        "note": "string，已保存的就诊备注",
        "id": "string，预约 ID",
        "patientId": "string，病人 ID",
        "scheduleId": "string，排班 ID",
        "doctorId": "string，医生 ID",
        "date": "string，YYYY-MM-DD",
        "startTime": "string，HH:mm",
        "endTime": "string，HH:mm"
      }
    },
    {
      "id": "M5-LIST-APPOINTMENTS",
      "method": "GET",
      "path": "/api/appointments",
      "success_status": 200,
      "error_statuses": [
        400,
        401,
        403
      ],
      "request": {
        "query": {
          "date": "string，可选，格式 YYYY-MM-DD；格式非法返回 400"
        }
      },
      "response": {
        "items": [
          {
            "id": "string，预约 ID",
            "patientId": "string，病人 ID",
            "scheduleId": "string，排班 ID",
            "doctorId": "string，医生 ID",
            "date": "string，YYYY-MM-DD",
            "startTime": "string，HH:mm",
            "endTime": "string，HH:mm",
            "status": "string，booked/cancelled/completed",
            "note": "string，完成就诊备注，未完成时为空字符串"
          }
        ]
      }
    },
    {
      "id": "M5-LIST-MY-APPOINTMENTS",
      "method": "GET",
      "path": "/api/appointments/mine",
      "success_status": 200,
      "error_statuses": [
        400,
        401,
        403
      ],
      "request": {
        "query": {
          "date": "string，可选，格式 YYYY-MM-DD；格式非法返回 400"
        }
      },
      "response": {
        "items": [
          {
            "id": "string，预约 ID",
            "patientId": "string，当前病人 ID",
            "scheduleId": "string，排班 ID",
            "doctorId": "string，医生 ID",
            "date": "string，YYYY-MM-DD",
            "startTime": "string，HH:mm",
            "endTime": "string，HH:mm",
            "status": "string，booked/cancelled/completed",
            "note": "string，完成就诊备注，未完成时为空字符串"
          }
        ]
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
        "doctorId": "string",
        "date": "string",
        "startTime": "string",
        "endTime": "string",
        "status": "string",
        "note": "string"
      }
    },
    {
      "name": "AppointmentListResponse",
      "fields": {
        "items": "array<Appointment>"
      }
    },
    {
      "name": "CompleteAppointmentRequest",
      "fields": {
        "note": "string"
      }
    }
  ],
  "public_api": [
    "src.m5.models.Appointment",
    "src.m5.models.AppointmentListResponse",
    "src.m5.models.CompleteAppointmentRequest",
    "src.m5.service.complete_appointment(appointment_id: str, note: str, actor: dict, data_dir: str | None = None, now: str | None = None) -> dict",
    "src.m5.service.list_appointments(actor: dict, date: str | None = None, data_dir: str | None = None, now: str | None = None) -> dict",
    "src.m5.service.list_my_appointments(actor: dict, date: str | None = None, data_dir: str | None = None, now: str | None = None) -> dict",
    "src.api.m5.handle_request(method: str, path: str, query: dict, body: dict, session: dict | None = None, data_dir: str | None = None, now: str | None = None) -> tuple[int, dict]"
  ],
  "design_notes": [
    "AC-M5-01：POST /api/appointments/{id}/complete 仅允许医生角色；医生只能完成自己排班上的预约，成功后预约 status 变为 completed 并保存 note，返回 200 及包含 status、note 的预约 JSON。",
    "AC-M5-02：complete 请求体 note 缺失、非字符串或去除首尾空白后为空时返回 400，不修改预约状态。",
    "AC-M5-03：医生 d2 完成医生 d1 排班上的预约返回 403；未登录返回 401；预约不存在返回 404。",
    "AC-M5-05：GET /api/appointments/mine 仅允许病人角色，按当前会话 patientId 过滤，返回 items 中每条记录的 patientId 均为当前病人；医生或管理员调用返回 403。",
    "AC-M5-06：GET /api/appointments 按角色自动过滤：医生仅返回本人排班预约，管理员返回全部，病人返回 403；date 为可选 YYYY-MM-DD，格式非法返回 400。",
    "AC-M5-07：管理员调用 GET /api/appointments 返回全部预约，包含不同医生、不同病人的记录。",
    "状态冲突：已取消或已完成的预约再次调用 complete 返回 409；预约不存在返回 404；非法参数返回 400；未登录返回 401；越权返回 403。",
    "数据访问：service 函数接受可选 data_dir 与 now 参数，独立测试可注入临时数据目录和固定业务时间，不依赖工作区默认 data/ 或 monkeypatch.chdir。",
    "HTTP 分发：src.api.m5.handle_request 为 M5 唯一最终分发入口，接口层只调用 public_api 中声明的 service 函数，不自行猜测内部入口。",
    "返回结构：service 与 handle_request 均返回可 JSON 化的 dict；列表接口统一返回 {\"items\": [...]}，完成接口返回预约 dict。"
  ]
}
```
