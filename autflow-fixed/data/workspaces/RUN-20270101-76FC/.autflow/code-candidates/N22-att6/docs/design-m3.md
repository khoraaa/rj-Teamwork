# 「工单流转、版本冲突与并发解决」方案与接口设计

## 设计目标
给出「工单流转、版本冲突与并发解决」的接口、数据结构与错误码约定

## 设计要求
写 docs/design-m3.md：接口表、字段表、异常分支

## 验收条款
- 完整合法流转可执行：租户管理员对 new 工单调用 POST /api/tickets/{ticketId}/assign 返回 200；坐席调用 POST /api/tickets/{ticketId}/suspend 返回 200；POST /api/tickets/{ticketId}/resume 返回 200；带 resolution_note 调用 POST /api/tickets/{ticketId}/resolve 返回 200；租户管理员调用 POST /api/tickets/{ticketId}/close 返回 200；调用 POST /api/tickets/{ticketId}/reopen 返回 200。；验证：按顺序调用上述接口，每个接口均检查 HTTP 状态码 200；每次调用后调用 GET /api/tickets/{ticketId} 检查 status 依次为 open、pending、open、resolved、closed、open；resolve 请求体包含 resolution_note=已更换硒鼓。
- 不合法流转返回 409：对 new 工单直接调用 POST /api/tickets/{ticketId}/resolve 返回 409，error.code=INVALID_TRANSITION；对 new 工单调用 POST /api/tickets/{ticketId}/close 返回 409。；验证：创建一张 new 工单，记录 ticketId；调用 POST /api/tickets/{ticketId}/resolve 并带 resolution_note=test，检查 HTTP 状态码 409 且 error.code 等于 INVALID_TRANSITION；调用 POST /api/tickets/{ticketId}/close，检查 HTTP 状态码 409。
- 解决缺少说明返回 400：坐席对自己负责且状态为 open 的工单调用 POST /api/tickets/{ticketId}/resolve，请求体不带 resolution_note，返回 400 且 error.code=VALIDATION_ERROR。；验证：先创建工单并指派给坐席，坐席评论后使 status=open；调用 POST /api/tickets/{ticketId}/resolve 且请求体为空对象，检查 HTTP 状态码 400 且 error.code 等于 VALIDATION_ERROR。
- 同一工单并发解决只能一个成功：对同一 open 工单并行发起两个 POST /api/tickets/{ticketId}/resolve 请求，返回状态码集合为 {200,409}，且 GET /api/tickets/{ticketId} 最终 status=resolved。；验证：使用两个并行 curl 请求同时调用 POST /api/tickets/{ticketId}/resolve，两个请求均带 resolution_note=并发解决 且基于同一 version；检查两个 HTTP 状态码排序后等于 200 和 409；再调用 GET /api/tickets/{ticketId}，检查 status 等于 resolved 且 version 只增加 1。
- 旧版本更新返回 409：坐席读取工单得到 version=1 后，另一请求先 PATCH /api/tickets/{ticketId} 更新为 version=2，随后第一个请求仍以 version=1 调用 PATCH /api/tickets/{ticketId}，返回 409 且 error.code=VERSION_CONFLICT。；验证：调用 GET /api/tickets/{ticketId} 记录 version；调用 PATCH /api/tickets/{ticketId} 带 version=原 version 和 title=更新一，检查 HTTP 状态码 200；再次调用 PATCH /api/tickets/{ticketId} 仍带原 version 和 title=更新二，检查 HTTP 状态码 409 且 error.code 等于 VERSION_CONFLICT；调用 GET /api/tickets/{ticketId} 检查 title 等于 更新一。
- M3 模块的公开接口在独立测试中可完成核心行为（不启动应用服务）

## 结构化设计结果
```json
{
  "artifact": "design-v1",
  "endpoints": [
    {
      "id": "M3-ASSIGN",
      "method": "POST",
      "path": "/api/tickets/{ticketId}/assign",
      "success_status": 200,
      "error_statuses": [
        401,
        403,
        404,
        409
      ],
      "request": {
        "path": {
          "ticketId": "string, required"
        },
        "body": {
          "assignee_id": "string, optional；缺省为 actor.id"
        }
      },
      "response": {
        "status": 200,
        "body": "Ticket"
      }
    },
    {
      "id": "M3-SUSPEND",
      "method": "POST",
      "path": "/api/tickets/{ticketId}/suspend",
      "success_status": 200,
      "error_statuses": [
        401,
        403,
        404,
        409
      ],
      "request": {
        "path": {
          "ticketId": "string, required"
        },
        "body": "可选空对象"
      },
      "response": {
        "status": 200,
        "body": "Ticket"
      }
    },
    {
      "id": "M3-RESUME",
      "method": "POST",
      "path": "/api/tickets/{ticketId}/resume",
      "success_status": 200,
      "error_statuses": [
        401,
        403,
        404,
        409
      ],
      "request": {
        "path": {
          "ticketId": "string, required"
        },
        "body": "可选空对象"
      },
      "response": {
        "status": 200,
        "body": "Ticket"
      }
    },
    {
      "id": "M3-RESOLVE",
      "method": "POST",
      "path": "/api/tickets/{ticketId}/resolve",
      "success_status": 200,
      "error_statuses": [
        400,
        401,
        403,
        404,
        409
      ],
      "request": {
        "path": {
          "ticketId": "string, required"
        },
        "body": {
          "resolution_note": "string, required，非空",
          "version": "integer, optional；提供时用于并发版本校验"
        }
      },
      "response": {
        "status": 200,
        "body": "Ticket"
      }
    },
    {
      "id": "M3-CLOSE",
      "method": "POST",
      "path": "/api/tickets/{ticketId}/close",
      "success_status": 200,
      "error_statuses": [
        401,
        403,
        404,
        409
      ],
      "request": {
        "path": {
          "ticketId": "string, required"
        },
        "body": "可选空对象"
      },
      "response": {
        "status": 200,
        "body": "Ticket"
      }
    },
    {
      "id": "M3-REOPEN",
      "method": "POST",
      "path": "/api/tickets/{ticketId}/reopen",
      "success_status": 200,
      "error_statuses": [
        401,
        403,
        404,
        409
      ],
      "request": {
        "path": {
          "ticketId": "string, required"
        },
        "body": "可选空对象"
      },
      "response": {
        "status": 200,
        "body": "Ticket"
      }
    },
    {
      "id": "M3-GET-TICKET",
      "method": "GET",
      "path": "/api/tickets/{ticketId}",
      "success_status": 200,
      "error_statuses": [
        401,
        403,
        404,
        409
      ],
      "request": {
        "path": {
          "ticketId": "string, required"
        }
      },
      "response": {
        "status": 200,
        "body": "Ticket"
      }
    },
    {
      "id": "M3-PATCH-TICKET",
      "method": "PATCH",
      "path": "/api/tickets/{ticketId}",
      "success_status": 200,
      "error_statuses": [
        400,
        401,
        403,
        404,
        409
      ],
      "request": {
        "path": {
          "ticketId": "string, required"
        },
        "body": {
          "version": "integer, required",
          "title": "string, optional",
          "description": "string, optional",
          "priority": "string, optional，枚举 P1/P2/P3/P4"
        }
      },
      "response": {
        "status": 200,
        "body": "Ticket"
      }
    }
  ],
  "entities": [
    {
      "name": "Ticket",
      "fields": [
        {
          "name": "id",
          "type": "string",
          "required": true
        },
        {
          "name": "tenant_id",
          "type": "string",
          "required": true
        },
        {
          "name": "title",
          "type": "string",
          "required": true
        },
        {
          "name": "description",
          "type": "string",
          "required": true
        },
        {
          "name": "priority",
          "type": "string",
          "required": true,
          "enum": [
            "P1",
            "P2",
            "P3",
            "P4"
          ]
        },
        {
          "name": "status",
          "type": "string",
          "required": true,
          "enum": [
            "new",
            "open",
            "pending",
            "resolved",
            "closed"
          ]
        },
        {
          "name": "version",
          "type": "integer",
          "required": true
        },
        {
          "name": "created_by",
          "type": "string",
          "required": true
        },
        {
          "name": "assignee_id",
          "type": "string|null",
          "required": true
        },
        {
          "name": "first_response_due_at",
          "type": "string|null",
          "required": true
        },
        {
          "name": "resolution_due_at",
          "type": "string|null",
          "required": true
        },
        {
          "name": "first_response_at",
          "type": "string|null",
          "required": true
        },
        {
          "name": "resolved_at",
          "type": "string|null",
          "required": true
        },
        {
          "name": "closed_at",
          "type": "string|null",
          "required": true
        },
        {
          "name": "resolution_note",
          "type": "string|null",
          "required": true
        },
        {
          "name": "created_at",
          "type": "string",
          "required": true
        },
        {
          "name": "updated_at",
          "type": "string",
          "required": true
        }
      ]
    },
    {
      "name": "ErrorResponse",
      "fields": [
        {
          "name": "error",
          "type": "object",
          "required": true,
          "description": "固定含 code:string 与 message:string；code 取 UNAUTHENTICATED/FORBIDDEN/NOT_FOUND/INVALID_TRANSITION/VERSION_CONFLICT/VALIDATION_ERROR"
        }
      ]
    }
  ],
  "public_api": [
    "src.m3.models.Ticket",
    "src.m3.models.M3Error",
    "src.m3.service.get_ticket(ticket_id: str, actor: dict, data_dir: str, now: str | None = None) -> dict",
    "src.m3.service.update_ticket(ticket_id: str, patch: dict, actor: dict, data_dir: str, now: str | None = None) -> dict",
    "src.m3.service.assign_ticket(ticket_id: str, actor: dict, data_dir: str, assignee_id: str | None = None, now: str | None = None) -> dict",
    "src.m3.service.suspend_ticket(ticket_id: str, actor: dict, data_dir: str, now: str | None = None) -> dict",
    "src.m3.service.resume_ticket(ticket_id: str, actor: dict, data_dir: str, now: str | None = None) -> dict",
    "src.m3.service.resolve_ticket(ticket_id: str, actor: dict, data_dir: str, resolution_note: str | None = None, version: int | None = None, now: str | None = None) -> dict",
    "src.m3.service.close_ticket(ticket_id: str, actor: dict, data_dir: str, now: str | None = None) -> dict",
    "src.m3.service.reopen_ticket(ticket_id: str, actor: dict, data_dir: str, now: str | None = None) -> dict",
    "src.api.m3.handle_request(method: str, path: str, actor: dict | None, body: dict | None, data_dir: str, now: str | None = None) -> tuple[int, dict]"
  ],
  "design_notes": [
    "AC-M3-01：assign(new→open)、suspend(open→pending)、resume(pending→open)、resolve(open→resolved)、close(resolved→closed)、reopen(closed/resolved→open) 均返回 200 与 Ticket；按序调用后 GET status 为 open、pending、open、resolved、closed、open；resolve 请求体 resolution_note=已更换硒鼓。",
    "AC-M3-02：非法流转 new→resolve 或 new→close 返回 409，error.code=INVALID_TRANSITION；状态机外的所有非法流转同码。",
    "AC-M3-03：resolve 缺少或空 resolution_note 返回 400，error.code=VALIDATION_ERROR；不改变工单。",
    "AC-M3-04：resolve 在文件锁内重新读取并校验 expected_version；同一 open 工单并发两个 resolve 仅一个 200 且 version+1，另一个 409 VERSION_CONFLICT；最终 status=resolved。",
    "AC-M3-05：PATCH 必须带 version；锁内 version 不匹配返回 409 VERSION_CONFLICT；成功更新字段并 version+1；旧请求 title=更新二 不覆盖 title=更新一。",
    "权限与隔离：actor 为空返回 401 UNAUTHENTICATED；跨租户、不存在或员工非本人不可见返回 404 NOT_FOUND 且不泄露对象；平台管理员读取租户工单 403 FORBIDDEN；坐席仅可流转/PATCH 指派给自己的工单；租户管理员可处理本租户；员工不能流转或 PATCH。",
    "服务层独立测试通过 get_ticket/update_ticket/assign_ticket/suspend_ticket/resume_ticket/resolve_ticket/close_ticket/reopen_ticket 直接验证，必须传 actor、data_dir、now；测试可在 data_dir/tickets.json 预置工单，不依赖应用服务或工作区默认 data/。",
    "HTTP 测试统一调用 src.api.m3.handle_request；返回 (status, payload)，成功 payload 为 Ticket，错误 payload 为 ErrorResponse；接口层只调用 public_api 中服务函数，不另造内部入口。",
    "存储使用 data_dir/tickets.json 的工单对象数组；写入采用文件锁与临时文件原子替换，version 每次成功写入仅增加 1；SLA 时间字段保持 UTC ISO8601 字符串并以 Z 结尾，now 用于生成 updated_at 等时间。"
  ]
}
```
