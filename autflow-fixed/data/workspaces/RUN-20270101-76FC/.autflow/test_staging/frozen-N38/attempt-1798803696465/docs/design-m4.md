# 「评论、首次响应与客户可见性」方案与接口设计

## 设计目标
给出「评论、首次响应与客户可见性」的接口、数据结构与错误码约定

## 设计要求
写 docs/design-m4.md：接口表、字段表、异常分支

## 验收条款
- 坐席首次评论记录首次响应时间：坐席对指派给自己的工单调用 POST /api/tickets/{ticketId}/comments 返回 201，随后 GET /api/tickets/{ticketId} 返回 200 且 first_response_at 非空。；验证：创建并指派工单给坐席，记录创建后 GET /api/tickets/{ticketId} 的 first_response_at 为 null；坐席调用 POST /api/tickets/{ticketId}/comments 提交 body=已收到，检查 HTTP 状态码 201；再调用 GET /api/tickets/{ticketId}，检查 first_response_at 为 UTC ISO8601 字符串且不等于 null。
- 员工看不到内部评论：坐席调用 POST /api/tickets/{ticketId}/comments 提交 visibility=internal、body=internal-note 返回 201；该工单提交员工调用 GET /api/tickets/{ticketId} 返回 200，响应 JSON 不包含字符串 internal-note。；验证：以坐席登录调用 POST /api/tickets/{ticketId}/comments，请求体包含 visibility=internal、body=internal-note，检查 HTTP 状态码 201；以该工单提交员工登录调用 GET /api/tickets/{ticketId}，检查 HTTP 状态码 200 且响应体文本不包含 internal-note。
- 员工不能解决工单：员工对自己提交的工单调用 POST /api/tickets/{ticketId}/resolve 返回 403 且 error.code=FORBIDDEN。；验证：以员工登录创建工单，记录 ticketId；以同一员工调用 POST /api/tickets/{ticketId}/resolve 并带 resolution_note=客户自行解决，检查 HTTP 状态码 403 且 error.code 等于 FORBIDDEN。
- M4 模块的公开接口在独立测试中可完成核心行为（不启动应用服务）

## 结构化设计结果
```json
{
  "artifact": "design-v1",
  "endpoints": [
    {
      "id": "m4-comments-create",
      "method": "POST",
      "path": "/api/tickets/{ticketId}/comments",
      "success_status": 201,
      "error_statuses": [
        400,
        401,
        403,
        404
      ],
      "request": {
        "path_params": {
          "ticketId": "string, required"
        },
        "body": {
          "body": "string, required, 非空评论正文",
          "visibility": "string, optional, default=public, enum=[public, internal]"
        }
      },
      "response": {
        "status": 201,
        "body": "Comment 对象，字段见 entities.Comment；响应头 Content-Type: application/json"
      }
    },
    {
      "id": "m4-ticket-detail",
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
        "path_params": {
          "ticketId": "string, required"
        }
      },
      "response": {
        "status": 200,
        "body": "TicketDetail 对象，字段见 entities.TicketDetail；comments 已按当前 actor 角色过滤，员工不返回 visibility=internal 的评论；first_response_at 为 UTC ISO8601 字符串或 null"
      }
    },
    {
      "id": "m4-ticket-resolve",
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
        "path_params": {
          "ticketId": "string, required"
        },
        "body": {
          "resolution_note": "string, required, 解决说明",
          "version": "integer, optional, 提供时用于乐观版本校验"
        }
      },
      "response": {
        "status": 200,
        "body": "TicketDetail 对象，status=resolved，resolution_note 已写入；comments 按 actor 可见性过滤"
      }
    }
  ],
  "entities": [
    {
      "name": "Comment",
      "description": "工单评论实体，嵌入 data/tickets.json 的 ticket.comments 数组。",
      "fields": {
        "id": "string",
        "ticket_id": "string",
        "tenant_id": "string",
        "author_id": "string",
        "author_role": "string, enum=[employee, agent, tenant_admin, platform_admin]",
        "body": "string",
        "visibility": "string, enum=[public, internal]",
        "created_at": "string, UTC ISO8601 以 Z 结尾"
      }
    },
    {
      "name": "TicketRecord",
      "description": "data/tickets.json 中的工单存储对象，字段沿用共享存储约定。",
      "fields": {
        "id": "string",
        "tenant_id": "string",
        "title": "string",
        "description": "string",
        "priority": "string, enum=[P1,P2,P3,P4]",
        "status": "string, enum=[new,open,pending,resolved,closed]",
        "created_by": "string, 提交员工用户ID",
        "assignee_id": "string | null, 坐席用户ID",
        "version": "integer, 初始>=1，每次变更递增",
        "first_response_due_at": "string | null, UTC ISO8601 以 Z 结尾",
        "resolution_due_at": "string | null, UTC ISO8601 以 Z 结尾",
        "first_response_at": "string | null, UTC ISO8601 以 Z 结尾",
        "resolved_at": "string | null, UTC ISO8601 以 Z 结尾",
        "resolution_note": "string | null",
        "created_at": "string, UTC ISO8601 以 Z 结尾",
        "updated_at": "string, UTC ISO8601 以 Z 结尾",
        "comments": "Comment[]"
      }
    },
    {
      "name": "TicketDetail",
      "description": "GET /api/tickets/{ticketId} 返回的工单详情；comments 为当前 actor 可见评论。",
      "fields": {
        "id": "string",
        "tenant_id": "string",
        "title": "string",
        "description": "string",
        "priority": "string, enum=[P1,P2,P3,P4]",
        "status": "string, enum=[new,open,pending,resolved,closed]",
        "created_by": "string",
        "assignee_id": "string | null",
        "version": "integer",
        "first_response_due_at": "string | null",
        "resolution_due_at": "string | null",
        "first_response_at": "string | null, UTC ISO8601 以 Z 结尾",
        "resolved_at": "string | null",
        "resolution_note": "string | null",
        "created_at": "string",
        "updated_at": "string",
        "comments": "Comment[]，员工仅含 visibility=public 的评论"
      }
    }
  ],
  "public_api": [
    "src.m4.service.ServiceError",
    "src.m4.service.add_comment(actor: dict, ticket_id: str, body: str, visibility: str = \"public\", data_dir: str | None = None, now: str | None = None) -> dict",
    "src.m4.service.get_ticket_detail(actor: dict, ticket_id: str, data_dir: str | None = None) -> dict",
    "src.m4.service.resolve_ticket(actor: dict, ticket_id: str, resolution_note: str, version: int | None = None, data_dir: str | None = None, now: str | None = None) -> dict",
    "src.m4.models.Comment",
    "src.m4.models.TicketRecord",
    "src.m4.models.TicketDetail"
  ],
  "design_notes": [
    "AC-M4-01：add_comment 在 actor.role=agent 且 ticket.assignee_id=actor.id 且 ticket.first_response_at 为空时，以统一业务时间写入 first_response_at；首次评论含 public 或 internal 均记录。随后 get_ticket_detail 返回该字段，满足 GET 详情 first_response_at 非空。",
    "AC-M4-02：internal 评论写入 ticket.comments 且 visibility=internal；get_ticket_detail 对 actor.role=employee 仅返回 visibility=public 的评论，响应 JSON 不出现 internal 评论正文，因此不包含 internal-note。",
    "AC-M4-03：resolve_ticket 对 employee 角色先按工单可见性判断：本人创建的工单返回 403 FORBIDDEN；同租户其他员工工单返回 404 NOT_FOUND；platform_admin 读取或操作租户工单返回 403 FORBIDDEN。",
    "员工权限：employee 只能对自己创建的工单 add_comment，且 visibility 只能为 public；visibility=internal 返回 403 FORBIDDEN；同租户他人或跨租户工单返回 404 NOT_FOUND。",
    "坐席权限：agent 只能处理 assignee_id=actor.id 的工单；未指派给本人的同租户工单返回 403 FORBIDDEN；跨租户返回 404 NOT_FOUND。tenant_admin 可在本租户内读取和评论；平台管理员不得读取租户工单正文，返回 403 FORBIDDEN。",
    "错误协议：ServiceError 暴露 status、code、message；401 UNAUTHENTICATED、400 VALIDATION_ERROR、403 FORBIDDEN、404 NOT_FOUND、409 INVALID_TRANSITION、409 VERSION_CONFLICT。所有错误响应 JSON 固定包含 error.code。",
    "数据与时间：评论嵌入 data/tickets.json 的 comments 数组；写入采用读写锁/版本校验与临时文件原子替换，评论或解决变更递增 ticket.version。now 参数优先，其次 APP_NOW，否则当前 UTC；所有返回时间归一化为 UTC ISO8601 且以 Z 结尾。",
    "接口层映射：POST /api/tickets/{ticketId}/comments 调用 add_comment；GET /api/tickets/{ticketId} 调用 get_ticket_detail；POST /api/tickets/{ticketId}/resolve 调用 resolve_ticket。测试应传入 data_dir 与 now，不依赖工作区默认 data/ 或 chdir。",
    "resolve_ticket 额外约束：缺少 resolution_note 返回 400 VALIDATION_ERROR；status 不在 open/pending 时返回 409 INVALID_TRANSITION；提供 version 且与当前 version 不一致时返回 409 VERSION_CONFLICT；并发解决时后到请求因状态已 resolved 或版本变化返回 409。"
  ]
}
```
