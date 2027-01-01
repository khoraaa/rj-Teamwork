# 「SLA 工作日历、节假日与扫描告警」方案与接口设计

## 设计目标
给出「SLA 工作日历、节假日与扫描告警」的接口、数据结构与错误码约定

## 设计要求
写 docs/design-sla.md：接口表、字段表、异常分支

## 验收条款
- 节假日不推进 SLA：租户管理员 PUT /api/work-hours 返回 200 配置周一至周五 09:00-18:00；POST /api/holidays 返回 201 配置 2025-01-07；在 APP_NOW=2025-01-06T17:45:00Z 创建 P1 工单返回 201，GET /api/tickets/{ticketId} 返回 200 且 first_response_due_at=2025-01-08T09:15:00Z。；验证：以租户管理员调用 PUT /api/work-hours，请求体设置 weekdays=1,2,3,4,5、start=09:00、end=18:00，检查 HTTP 状态码 200；调用 POST /api/holidays 设置 date=2025-01-07，检查 HTTP 状态码 201；在 APP_NOW=2025-01-06T17:45:00Z 以员工调用 POST /api/tickets 创建 priority=P1 工单，检查 HTTP 状态码 201；调用 GET /api/tickets/{ticketId}，检查 first_response_due_at 字符串等于 2025-01-08T09:15:00Z。
- 挂起默认不暂停 SLA：P1 工单在 APP_NOW=2025-01-06T09:00:00Z 创建后 first_response_due_at=2025-01-06T09:30:00Z；坐席在 09:10 调用 POST /api/tickets/{ticketId}/suspend 返回 200，再调用 POST /api/tickets/{ticketId}/resume 返回 200；GET /api/tickets/{ticketId} 返回 200，first_response_due_at 仍等于 2025-01-06T09:30:00Z。；验证：在 APP_NOW=2025-01-06T09:00:00Z 创建 P1 工单，记录 first_response_due_at；将 APP_NOW 设为 2025-01-06T09:10:00Z 后调用 POST /api/tickets/{ticketId}/suspend，检查 HTTP 状态码 200；将 APP_NOW 设为 2025-01-06T09:20:00Z 后调用 POST /api/tickets/{ticketId}/resume，检查 HTTP 状态码 200；调用 GET /api/tickets/{ticketId}，检查 first_response_due_at 等于 2025-01-06T09:30:00Z。
- 扫描产生已超期告警：在 APP_NOW=2025-01-06T09:00:00Z 创建 P1 工单，APP_NOW=2025-01-06T10:00:00Z 时租户管理员调用 POST /api/sla/scan 返回 200；GET /api/sla/alerts 返回 200 且包含该 ticketId 的 alert_type=OVERDUE。；验证：在 APP_NOW=2025-01-06T09:00:00Z 创建 P1 工单，记录 ticketId；将 APP_NOW 设为 2025-01-06T10:00:00Z，以租户管理员调用 POST /api/sla/scan，检查 HTTP 状态码 200；调用 GET /api/sla/alerts，检查 HTTP 状态码 200 且 alerts 数组中存在 ticket_id 等于该 ticketId 且 alert_type 等于 OVERDUE 的元素。
- M5 模块的公开接口在独立测试中可完成核心行为（不启动应用服务）

## 结构化设计结果
```json
{
  "artifact": "design-v1",
  "endpoints": [
    {
      "id": "M5-WORKHOURS-GET",
      "method": "GET",
      "path": "/api/work-hours",
      "success_status": 200,
      "error_statuses": [
        401
      ],
      "request": {
        "body": "无"
      },
      "response": {
        "body": "WorkHours{weekdays:list[int],start:str,end:str,timezone:str}"
      }
    },
    {
      "id": "M5-WORKHOURS-PUT",
      "method": "PUT",
      "path": "/api/work-hours",
      "success_status": 200,
      "error_statuses": [
        400,
        401,
        403
      ],
      "request": {
        "body": "WorkHoursInput{weekdays:list[int],start:str,end:str,timezone?:str='UTC'}"
      },
      "response": {
        "body": "WorkHours{weekdays:list[int],start:str,end:str,timezone:str}"
      }
    },
    {
      "id": "M5-HOLIDAYS-GET",
      "method": "GET",
      "path": "/api/holidays",
      "success_status": 200,
      "error_statuses": [
        401
      ],
      "request": {
        "body": "无"
      },
      "response": {
        "body": "HolidayList{holidays:list[str]}"
      }
    },
    {
      "id": "M5-HOLIDAYS-POST",
      "method": "POST",
      "path": "/api/holidays",
      "success_status": 201,
      "error_statuses": [
        400,
        401,
        403
      ],
      "request": {
        "body": "HolidayInput{date:str}"
      },
      "response": {
        "body": "Holiday{date:str}"
      }
    },
    {
      "id": "M5-SLA-SCAN",
      "method": "POST",
      "path": "/api/sla/scan",
      "success_status": 200,
      "error_statuses": [
        401,
        403
      ],
      "request": {
        "body": "无"
      },
      "response": {
        "body": "ScanResult{alerts:list[Alert],first_response_minutes:int,resolution_minutes:int}"
      }
    },
    {
      "id": "M5-SLA-ALERTS-GET",
      "method": "GET",
      "path": "/api/sla/alerts",
      "success_status": 200,
      "error_statuses": [
        401,
        403
      ],
      "request": {
        "body": "无"
      },
      "response": {
        "body": "AlertList{alerts:list[Alert]}"
      }
    }
  ],
  "entities": [
    {
      "name": "WorkHours",
      "fields": {
        "weekdays": "list[int]",
        "start": "str",
        "end": "str",
        "timezone": "str"
      },
      "required": [
        "weekdays",
        "start",
        "end",
        "timezone"
      ],
      "notes": "weekdays 采用 ISO 周一=1..周日=7；时间 HH:MM；默认 timezone=UTC。"
    },
    {
      "name": "Holiday",
      "fields": {
        "date": "str"
      },
      "required": [
        "date"
      ],
      "notes": "日期 YYYY-MM-DD；与 sla.json 的 holidays 日期字符串一致。"
    },
    {
      "name": "HolidayList",
      "fields": {
        "holidays": "list[str]"
      },
      "required": [
        "holidays"
      ]
    },
    {
      "name": "Alert",
      "fields": {
        "ticket_id": "str",
        "alert_type": "str",
        "due_at": "str",
        "created_at": "str"
      },
      "required": [
        "ticket_id",
        "alert_type",
        "due_at",
        "created_at"
      ],
      "notes": "alert_type 仅 DUE_SOON 或 OVERDUE；due_at/created_at 为 UTC ISO8601 且以 Z 结尾。"
    },
    {
      "name": "AlertList",
      "fields": {
        "alerts": "list[Alert]"
      },
      "required": [
        "alerts"
      ]
    },
    {
      "name": "ScanResult",
      "fields": {
        "alerts": "list[Alert]",
        "first_response_minutes": "int",
        "resolution_minutes": "int"
      },
      "required": [
        "alerts",
        "first_response_minutes",
        "resolution_minutes"
      ],
      "notes": "为对齐全局响应模型；后两字段取本租户 P1 策略值，缺失时默认 30/240。"
    },
    {
      "name": "SlaPolicy",
      "fields": {
        "first_response_minutes": "int",
        "resolution_minutes": "int"
      },
      "required": [
        "first_response_minutes",
        "resolution_minutes"
      ]
    },
    {
      "name": "SlaState",
      "fields": {
        "alerts": "list[Alert]",
        "holidays": "list[str]",
        "policies": "dict",
        "work_hours": "WorkHours"
      },
      "required": [
        "alerts",
        "holidays",
        "policies",
        "work_hours"
      ],
      "notes": "对应 data/sla.json 单租户结构；policies 按 P1/P2/P3/P4 索引。"
    },
    {
      "name": "AuditEntry",
      "fields": {
        "actor_id": "str",
        "created_at": "str",
        "ticket_id": "str"
      },
      "required": [
        "actor_id",
        "created_at",
        "ticket_id"
      ],
      "notes": "全局响应模型对齐；本模块不写审计。"
    },
    {
      "name": "StatsOverview",
      "fields": {
        "by_status": "dict",
        "sla_overdue": "int",
        "total": "int"
      },
      "required": [
        "by_status",
        "sla_overdue",
        "total"
      ],
      "notes": "全局响应模型对齐；本模块不实现。"
    },
    {
      "name": "StatusCounts",
      "fields": {
        "closed": "int",
        "new": "int",
        "open": "int",
        "pending": "int",
        "resolved": "int"
      },
      "required": [
        "closed",
        "new",
        "open",
        "pending",
        "resolved"
      ],
      "notes": "全局响应模型对齐；本模块不实现。"
    },
    {
      "name": "TenantSummary",
      "fields": {
        "id": "str",
        "name": "str",
        "ticket_count": "int"
      },
      "required": [
        "id",
        "name",
        "ticket_count"
      ],
      "notes": "全局响应模型对齐；本模块不实现。"
    },
    {
      "name": "TicketStatus",
      "fields": {
        "id": "str",
        "status": "str"
      },
      "required": [
        "id",
        "status"
      ],
      "notes": "全局响应模型对齐；状态仅 new/open/pending/resolved/closed。"
    }
  ],
  "public_api": [
    "src.sla.service.get_work_hours(actor: dict, data_dir: str | None = None) -> dict",
    "src.sla.service.update_work_hours(actor: dict, payload: dict, data_dir: str | None = None) -> dict",
    "src.sla.service.list_holidays(actor: dict, data_dir: str | None = None) -> dict",
    "src.sla.service.add_holiday(actor: dict, payload: dict, data_dir: str | None = None) -> dict",
    "src.sla.service.scan_sla(actor: dict, now: str | None = None, data_dir: str | None = None) -> dict",
    "src.sla.service.list_alerts(actor: dict, data_dir: str | None = None) -> dict",
    "src.sla.service.compute_due_times(tenant_id: str, priority: str, created_at: str, data_dir: str | None = None) -> dict",
    "src.sla.service.get_sla_state(tenant_id: str, data_dir: str | None = None) -> dict",
    "src.sla.models.WorkHours",
    "src.sla.models.Holiday",
    "src.sla.models.Alert",
    "src.sla.models.SlaPolicy",
    "src.sla.models.SlaState",
    "src.sla.models.ScanResult",
    "src.sla.models.SlaError"
  ],
  "design_notes": [
    "AC-M5-01 节假日不推进：PUT /api/work-hours 与 POST /api/holidays 写入 data/sla.json 对应租户的 work_hours/holidays；compute_due_times 从 created_at 起仅累计工作日 [start,end) 内分钟，跳过 weekdays 外与 holidays 日期；created_at 非工作时段则从下一工作时段起算，输出 UTC ISO8601 Z 字符串。",
    "AC-M5-02 挂起默认不暂停：compute_due_times 不读取 suspend 状态，挂起/恢复不修改 first_response_due_at 与 resolution_due_at；扫描只按既有 due 字段判断。",
    "AC-M5-03 扫描告警：POST /api/sla/scan 以 now 参数或环境 APP_NOW（否则当前 UTC）扫描同租户 tickets.json 中非 resolved/closed 工单；now>due 生成 OVERDUE，due-now<=15 分钟生成 DUE_SOON；按 ticket_id+alert_type+due_at 幂等写入 alerts，GET /api/sla/alerts 返回租户 alerts 数组。",
    "权限与错误：actor 缺失抛 SlaError(401,UNAUTHENTICATED)；非 tenant_admin 调用 PUT /api/work-hours、POST /api/holidays、POST /api/sla/scan 抛 SlaError(403,FORBIDDEN)；员工读 alerts 抛 403；参数非法抛 SlaError(400,VALIDATION_ERROR)；响应外壳为 {error:{code,message}}。",
    "数据契约：仅读写 data_dir/sla.json（默认 data/sla.json），按 tenant_id 索引，单租户含 work_hours、holidays、policies、alerts；缺失时 work_hours 默认 weekdays=[1,2,3,4,5],start=09:00,end=18:00,timezone=UTC，holidays=[],alerts=[]；写文件使用临时文件+原子替换。",
    "公共返回均为可 JSON 化 dict，键集合与 entities 一致；get_sla_state 返回 SlaState 结构；服务函数不猜测 HTTP 分发入口，由全局 app 接口层调用上述 public_api。"
  ]
}
```
