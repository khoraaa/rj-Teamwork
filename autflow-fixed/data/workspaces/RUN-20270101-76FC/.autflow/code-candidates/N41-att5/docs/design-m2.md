# 「工单创建与期限展示」方案与接口设计

## 设计目标
给出「工单创建与期限展示」的接口、数据结构与错误码约定

## 设计要求
写 docs/design-m2.md：接口表、字段表、异常分支

## 验收条款
- 员工创建工单返回 201 并包含首次响应期限与解决期限：以员工登录调用 POST /api/tickets 提交 title=printer-down、description=无法打印、priority=P1，返回 201 且 ticket 对象含 id、status=new、first_response_due_at、resolution_due_at、version。；验证：在 APP_NOW=2025-01-06T09:00:00Z、工作日 09:00-18:00、无节假日的租户中，以员工登录调用 POST /api/tickets，检查 HTTP 状态码 201；检查响应 JSON 的 status 等于 new，first_response_due_at 与 resolution_due_at 均为 UTC ISO8601 字符串并以 Z 结尾，version 为整数且大于等于 1。
- 优先级默认时长可查询：租户管理员登录 GET /api/sla-policies 返回 200，包含 P1 的 first_response_minutes=30、resolution_minutes=240，以及 P2/P3/P4 的配置项。；验证：以租户管理员登录调用 GET /api/sla-policies，检查 HTTP 状态码 200；检查响应 JSON 中存在 priority=P1 且 first_response_minutes 等于 30、resolution_minutes 等于 240；同时检查 P2、P3、P4 三个 priority 均存在且 first_response_minutes 与 resolution_minutes 为整数。
- M2 模块的公开接口在独立测试中可完成核心行为（不启动应用服务）

## 结构化设计结果
```json
{
  "artifact": "design-v1",
  "endpoints": [
    {
      "id": "m2_create_ticket",
      "method": "POST",
      "path": "/api/tickets",
      "success_status": 201,
      "error_statuses": [
        400,
        401,
        403,
        404
      ],
      "request": {
        "auth": "使用 M1 解析后的 actor={id,user_id,tenant_id,role}；未登录由接口层返回 401",
        "body": {
          "title": "string，必填，非空",
          "description": "string，必填",
          "priority": "string，必填，枚举 P1|P2|P3|P4"
        }
      },
      "response": {
        "status": 201,
        "body": {
          "$ref": "Ticket"
        },
        "notes": "直接返回工单对象，包含 id、status=new、first_response_due_at、resolution_due_at、version"
      }
    },
    {
      "id": "m2_list_sla_policies",
      "method": "GET",
      "path": "/api/sla-policies",
      "success_status": 200,
      "error_statuses": [
        401
      ],
      "request": {
        "auth": "使用 M1 解析后的 actor={id,user_id,tenant_id,role}；未登录返回 401",
        "query": {}
      },
      "response": {
        "status": 200,
        "body": {
          "$ref": "SlaPolicyList"
        },
        "notes": "返回当前租户 P1-P4 的 first_response_minutes 与 resolution_minutes"
      }
    }
  ],
  "entities": [
    {
      "name": "Ticket",
      "fields": {
        "id": "string",
        "tenant_id": "string",
        "title": "string",
        "description": "string",
        "priority": "string",
        "status": "string",
        "created_by": "string",
        "assignee_id": "string|null",
        "first_response_due_at": "string",
        "resolution_due_at": "string",
        "first_response_at": "string|null",
        "resolved_at": "string|null",
        "closed_at": "string|null",
        "version": "integer",
        "created_at": "string",
        "updated_at": "string"
      },
      "required": [
        "id",
        "tenant_id",
        "title",
        "description",
        "priority",
        "status",
        "created_by",
        "first_response_due_at",
        "resolution_due_at",
        "version",
        "created_at",
        "updated_at"
      ],
      "notes": "共享工单对象；status 创建时为 new；created_by 为员工用户 ID；version 初始为 1"
    },
    {
      "name": "SlaPolicy",
      "fields": {
        "priority": "string",
        "first_response_minutes": "integer",
        "resolution_minutes": "integer"
      },
      "required": [
        "priority",
        "first_response_minutes",
        "resolution_minutes"
      ],
      "notes": "priority 为 P1/P2/P3/P4；P1 默认 first_response_minutes=30、resolution_minutes=240"
    },
    {
      "name": "SlaPolicyList",
      "fields": {
        "items": "array<SlaPolicy>"
      },
      "required": [
        "items"
      ],
      "notes": "共享 SLA 策略列表结构 {items:[]}"
    },
    {
      "name": "TicketCreateRequest",
      "fields": {
        "title": "string",
        "description": "string",
        "priority": "string"
      },
      "required": [
        "title",
        "description",
        "priority"
      ],
      "notes": "POST /api/tickets 请求体；priority 仅允许 P1-P4"
    },
    {
      "name": "ErrorResponse",
      "fields": {
        "error": {
          "code": "string",
          "message": "string"
        }
      },
      "required": [
        "error"
      ],
      "notes": "所有 /api/* 错误统一结构；code 使用 UNAUTHENTICATED/FORBIDDEN/NOT_FOUND/VALIDATION_ERROR 等冻结语义"
    }
  ],
  "public_api": [
    "src.m2.service.ServiceError",
    "src.m2.models.Ticket",
    "src.m2.models.SlaPolicy",
    "src.m2.models.SlaPolicyList",
    "src.m2.models.TicketCreateRequest",
    "src.m2.models.ErrorResponse",
    "src.m2.service.calculate_due_times(start_iso: str, priority: str, work_hours: dict, holidays: list[str], policies: dict) -> dict",
    "src.m2.service.create_ticket(title: str, description: str, priority: str, actor: dict, data_dir: str | None = None, now: str | None = None) -> dict",
    "src.m2.service.list_sla_policies(actor: dict, data_dir: str | None = None) -> dict",
    "src.api.m2.handle_request(method: str, path: str, headers: dict | None = None, body: dict | None = None, actor: dict | None = None, data_dir: str | None = None, now: str | None = None) -> dict"
  ],
  "design_notes": [
    "AC-M2-01：POST /api/tickets 仅允许 employee 创建；成功 201 直接返回 Ticket 对象，status=new、version=1，并包含 first_response_due_at 与 resolution_due_at。时间优先使用 now 参数，其次 APP_NOW，否则当前 UTC；输出为以 Z 结尾的 UTC ISO8601。",
    "期限计算：calculate_due_times 返回 dict{first_response_due_at,resolution_due_at}；读取共享 work_hours={weekdays,start,end,timezone} 与 holidays，按分钟累加并跳过非工作日、非工作时段和节假日。验收场景 APP_NOW=2025-01-06T09:00:00Z、工作日 09:00-18:00、无节假日时，P1 得到 first_response_due_at=2025-01-06T09:30:00Z、resolution_due_at=2025-01-06T13:00:00Z。",
    "AC-M2-02：GET /api/sla-policies 返回 {items:[SlaPolicy,...]}，按 P1-P4 排序，每项含 priority、first_response_minutes、resolution_minutes。策略来自 data/sla.json 的当前 tenant_id.policies；缺失租户配置时仅回退到共享默认常量 P1(30,240)、P2(60,480)、P3(120,960)、P4(240,1920)，不创建独立默认策略文件；文件已有配置时以文件为准。",
    "共享存储与并发：工单读写 data/tickets.json；创建时对文件读-改-写加模块级锁，并使用临时文件 + os.replace 原子写入，避免 10 个并发 POST 丢单或半写文件。created_by 写入 actor.id（与 user_id 相同），assignee_id 初始为 null。",
    "错误处理：ServiceError 携带 status/code/message，接口层转换为 {\"error\":{\"code\":...,\"message\":...}}。参数缺失、非法 priority 或超范围返回 400 VALIDATION_ERROR；无 actor 或未登录返回 401 UNAUTHENTICATED；非 employee 创建返回 403 FORBIDDEN；租户不存在或跨租户不可见返回 404 NOT_FOUND。GET /api/sla-policies 仅要求已登录，未登录 401，不返回 403。",
    "接口层唯一分发入口为 src.api.m2.handle_request，只调用 public_api 声明的 create_ticket/list_sla_policies/ServiceError；返回 dict{status:int,headers:dict,body:dict}。测试可通过 handle_request 或 service 公开函数并显式传入 data_dir、now 注入临时数据与固定时间，不依赖工作区默认 data/ 或 monkeypatch.chdir。"
  ]
}
```
