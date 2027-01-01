# 「角色权限边界与平台隔离」方案与接口设计

## 设计目标
给出「角色权限边界与平台隔离」的接口、数据结构与错误码约定

## 设计要求
写 docs/design-m6.md：接口表、字段表、异常分支

## 验收条款
- 同租户未指派坐席不能处理该工单：租户管理员将工单指派给 agent1 后，agent2 调用 POST /api/tickets/{ticketId}/suspend 返回 403 且 error.code=FORBIDDEN。；验证：在同一租户创建 agent1 与 agent2；租户管理员调用 POST /api/tickets/{ticketId}/assign 指派给 agent1，检查 HTTP 状态码 200；以 agent2 登录调用 POST /api/tickets/{ticketId}/suspend，检查 HTTP 状态码 403 且 error.code 等于 FORBIDDEN。
- 租户管理员不能创建平台租户：租户管理员调用 POST /api/tenants 返回 403 且 error.code=FORBIDDEN。；验证：以租户管理员登录调用 POST /api/tenants，请求体包含 name=illegal-tenant，检查 HTTP 状态码 403 且 error.code 等于 FORBIDDEN。
- 平台管理员不能读取租户工单正文：平台管理员调用 GET /api/tickets/{ticketId} 返回 403 且 error.code=FORBIDDEN，响应 JSON 不含该工单 title。；验证：在任一租户创建 title=tenant-private 的工单，记录 ticketId；以平台管理员登录调用 GET /api/tickets/{ticketId}，检查 HTTP 状态码 403 且响应体文本不包含 tenant-private。
- 员工不能查看同租户其他员工工单：员工 employee2 调用 GET /api/tickets/{ticketId} 读取 employee1 创建的工单，返回 404 且响应 JSON 不含该工单 title。；验证：以 employee1 登录调用 POST /api/tickets 创建 title=employee1-private，检查 HTTP 状态码 201 并记录 ticketId；以 employee2 登录调用 GET /api/tickets/{ticketId}，检查 HTTP 状态码 404 且响应体文本不包含 employee1-private。
- M6 模块的公开接口在独立测试中可完成核心行为（不启动应用服务）

## 结构化设计结果
```json
{
  "artifact": "design-v1",
  "endpoints": [
    {
      "id": "M6-ASSIGN",
      "method": "POST",
      "path": "/api/tickets/{ticketId}/assign",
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
          "assignee_id": "string, required",
          "version": "integer, optional; 提供时必须等于当前工单版本，否则 409 VERSION_CONFLICT"
        }
      },
      "response": {
        "model": "TicketScope",
        "fields": [
          "id",
          "tenant_id",
          "created_by",
          "assignee_id",
          "status",
          "title",
          "description",
          "version"
        ]
      }
    },
    {
      "id": "M6-SUSPEND",
      "method": "POST",
      "path": "/api/tickets/{ticketId}/suspend",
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
          "version": "integer, optional"
        }
      },
      "response": {
        "model": "TicketScope",
        "fields": [
          "id",
          "tenant_id",
          "created_by",
          "assignee_id",
          "status",
          "title",
          "description",
          "version"
        ]
      }
    },
    {
      "id": "M6-TICKET-GET",
      "method": "GET",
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
        }
      },
      "response": {
        "model": "TicketScope",
        "fields": [
          "id",
          "tenant_id",
          "created_by",
          "assignee_id",
          "status",
          "title",
          "description",
          "version"
        ]
      }
    },
    {
      "id": "M6-TICKET-LIST",
      "method": "GET",
      "path": "/api/tickets",
      "success_status": 200,
      "error_statuses": [
        401
      ],
      "request": {
        "query": {
          "page": "integer, optional, default 1",
          "page_size": "integer, optional, default 20",
          "status": "string, optional, enum new/open/pending/resolved/closed"
        }
      },
      "response": {
        "model": "TicketList",
        "fields": [
          "items",
          "meta"
        ],
        "items_model": "TicketScope"
      }
    },
    {
      "id": "M6-TENANTS-GET",
      "method": "GET",
      "path": "/api/tenants",
      "success_status": 200,
      "error_statuses": [
        401,
        403
      ],
      "request": {},
      "response": {
        "model": "TenantList",
        "fields": [
          "items"
        ],
        "items_model": "TenantSummary"
      }
    },
    {
      "id": "M6-TENANTS-POST",
      "method": "POST",
      "path": "/api/tenants",
      "success_status": 201,
      "error_statuses": [
        400,
        401,
        403
      ],
      "request": {
        "body": {
          "name": "string, required"
        }
      },
      "response": {
        "model": "Tenant",
        "fields": [
          "id",
          "name",
          "created_at"
        ]
      }
    },
    {
      "id": "M6-TENANT-USERS-GET",
      "method": "GET",
      "path": "/api/tenants/{tenantId}/users",
      "success_status": 200,
      "error_statuses": [
        400,
        401,
        403,
        404
      ],
      "request": {
        "path": {
          "tenantId": "string, required"
        }
      },
      "response": {
        "model": "UserList",
        "fields": [
          "items"
        ],
        "items_model": "User"
      }
    },
    {
      "id": "M6-TENANT-USERS-POST",
      "method": "POST",
      "path": "/api/tenants/{tenantId}/users",
      "success_status": 201,
      "error_statuses": [
        400,
        401,
        403,
        404
      ],
      "request": {
        "path": {
          "tenantId": "string, required"
        },
        "body": {
          "username": "string, required",
          "password": "string, required",
          "role": "string, required, enum employee/agent/tenant_admin"
        }
      },
      "response": {
        "model": "User",
        "fields": [
          "id",
          "tenant_id",
          "username",
          "role",
          "created_at"
        ]
      }
    },
    {
      "id": "M6-PLATFORM-USERS-GET",
      "method": "GET",
      "path": "/api/platform/users",
      "success_status": 200,
      "error_statuses": [
        401,
        403
      ],
      "request": {},
      "response": {
        "model": "UserList",
        "fields": [
          "items"
        ],
        "items_model": "User"
      }
    },
    {
      "id": "M6-PLATFORM-USERS-POST",
      "method": "POST",
      "path": "/api/platform/users",
      "success_status": 201,
      "error_statuses": [
        400,
        401,
        403
      ],
      "request": {
        "body": {
          "username": "string, required",
          "password": "string, required",
          "role": "string, required, enum platform_admin"
        }
      },
      "response": {
        "model": "User",
        "fields": [
          "id",
          "tenant_id",
          "username",
          "role",
          "created_at"
        ]
      }
    }
  ],
  "entities": [
    {
      "name": "Actor",
      "fields": {
        "id": "string",
        "user_id": "string",
        "tenant_id": "string|null",
        "role": "string"
      },
      "required": [
        "id",
        "user_id",
        "tenant_id",
        "role"
      ]
    },
    {
      "name": "Tenant",
      "fields": {
        "id": "string",
        "name": "string",
        "created_at": "string"
      },
      "required": [
        "id",
        "name",
        "created_at"
      ]
    },
    {
      "name": "TenantSummary",
      "fields": {
        "id": "string",
        "name": "string",
        "ticket_count": "integer"
      },
      "required": [
        "id",
        "name",
        "ticket_count"
      ],
      "exact": true
    },
    {
      "name": "User",
      "fields": {
        "id": "string",
        "tenant_id": "string|null",
        "username": "string",
        "role": "string",
        "created_at": "string"
      },
      "required": [
        "id",
        "tenant_id",
        "username",
        "role",
        "created_at"
      ]
    },
    {
      "name": "TicketScope",
      "fields": {
        "id": "string",
        "tenant_id": "string",
        "created_by": "string",
        "assignee_id": "string|null",
        "status": "string",
        "title": "string",
        "description": "string",
        "version": "integer"
      },
      "required": [
        "id",
        "tenant_id",
        "created_by",
        "assignee_id",
        "status",
        "title",
        "description",
        "version"
      ]
    },
    {
      "name": "TicketRef",
      "fields": {
        "id": "string",
        "status": "string"
      },
      "required": [
        "id",
        "status"
      ],
      "exact": true
    },
    {
      "name": "ErrorBody",
      "fields": {
        "code": "string",
        "message": "string"
      },
      "required": [
        "code",
        "message"
      ]
    },
    {
      "name": "ErrorEnvelope",
      "fields": {
        "error": "ErrorBody"
      },
      "required": [
        "error"
      ]
    },
    {
      "name": "AuditEntryCore",
      "fields": {
        "actor_id": "string",
        "created_at": "string",
        "ticket_id": "string"
      },
      "required": [
        "actor_id",
        "created_at",
        "ticket_id"
      ],
      "exact": true
    },
    {
      "name": "AuditEntry",
      "fields": {
        "action": "string",
        "actor_id": "string",
        "ticket_id": "string",
        "created_at": "string"
      },
      "required": [
        "action",
        "actor_id",
        "ticket_id",
        "created_at"
      ]
    },
    {
      "name": "SlaSummary",
      "fields": {
        "alerts": "array",
        "first_response_minutes": "integer",
        "resolution_minutes": "integer"
      },
      "required": [
        "alerts",
        "first_response_minutes",
        "resolution_minutes"
      ],
      "exact": true
    },
    {
      "name": "TenantSlaConfig",
      "fields": {
        "alerts": "array",
        "holidays": "array",
        "policies": "object",
        "work_hours": "object"
      },
      "required": [
        "alerts",
        "holidays",
        "policies",
        "work_hours"
      ],
      "exact": true
    },
    {
      "name": "StatsOverview",
      "fields": {
        "by_status": "object",
        "sla_overdue": "integer",
        "total": "integer"
      },
      "required": [
        "by_status",
        "sla_overdue",
        "total"
      ],
      "exact": true
    },
    {
      "name": "StatusCounts",
      "fields": {
        "closed": "integer",
        "new": "integer",
        "open": "integer",
        "pending": "integer",
        "resolved": "integer"
      },
      "required": [
        "closed",
        "new",
        "open",
        "pending",
        "resolved"
      ],
      "exact": true
    },
    {
      "name": "ServiceError",
      "fields": {
        "status_code": "integer",
        "code": "string",
        "message": "string"
      },
      "required": [
        "status_code",
        "code",
        "message"
      ]
    }
  ],
  "public_api": [
    "src.m6.models.Actor",
    "src.m6.models.Tenant",
    "src.m6.models.TenantSummary",
    "src.m6.models.User",
    "src.m6.models.TicketScope",
    "src.m6.models.TicketRef",
    "src.m6.models.ErrorBody",
    "src.m6.models.ErrorEnvelope",
    "src.m6.models.AuditEntryCore",
    "src.m6.models.AuditEntry",
    "src.m6.models.SlaSummary",
    "src.m6.models.TenantSlaConfig",
    "src.m6.models.StatsOverview",
    "src.m6.models.StatusCounts",
    "src.m6.models.ServiceError",
    "src.m6.service.create_tenant(actor: dict, payload: dict, data_dir: str | None = None, now: str | None = None) -> dict",
    "src.m6.service.list_tenants(actor: dict, data_dir: str | None = None) -> dict",
    "src.m6.service.create_tenant_user(actor: dict, tenant_id: str, payload: dict, data_dir: str | None = None, now: str | None = None) -> dict",
    "src.m6.service.list_tenant_users(actor: dict, tenant_id: str, data_dir: str | None = None) -> dict",
    "src.m6.service.create_platform_user(actor: dict, payload: dict, data_dir: str | None = None, now: str | None = None) -> dict",
    "src.m6.service.list_platform_users(actor: dict, data_dir: str | None = None) -> dict",
    "src.m6.service.list_tickets_for_actor(actor: dict, page: int = 1, page_size: int = 20, status: str | None = None, data_dir: str | None = None) -> dict",
    "src.m6.service.get_ticket_for_actor(actor: dict, ticket_id: str, data_dir: str | None = None) -> dict",
    "src.m6.service.assign_ticket(actor: dict, ticket_id: str, assignee_id: str, data_dir: str | None = None, now: str | None = None) -> dict",
    "src.m6.service.suspend_ticket(actor: dict, ticket_id: str, data_dir: str | None = None, now: str | None = None) -> dict",
    "src.m6.service.authorize_ticket_operation(actor: dict, ticket: dict, operation: str) -> dict"
  ],
  "design_notes": [
    "所有 service 公开入口返回可 JSON 化的 dict；错误通过抛出 src.m6.models.ServiceError 表达，属性为 status_code/code/message。HTTP 层统一转换为 {\"error\":{\"code\":...,\"message\":...}}，不返回工单 title/description。",
    "权限判定顺序：未认证 actor 缺失或无效 -> 401 UNAUTHENTICATED；角色不允许 -> 403 FORBIDDEN（平台管理员读工单、租户管理员建租户、agent2 suspend 已指派给 agent1 的工单）；跨租户或员工不可见 -> 404 NOT_FOUND，与不存在对象一致，避免泄露存在性。",
    "AC-M6-01：assign_ticket 仅允许本租户 tenant_admin 将工单指派给本租户 role=agent 的用户并返回 200；suspend_ticket 校验 assignee_id == actor.id 或 tenant_admin，agent2 操作 agent1 工单抛 403 FORBIDDEN。",
    "AC-M6-02：create_tenant 仅允许 platform_admin；tenant_admin 调用抛 403 FORBIDDEN，不落盘、不返回租户对象。",
    "AC-M6-03：get_ticket_for_actor 对 platform_admin 无条件抛 403 FORBIDDEN，且在读取/拼装 title、description 前短路，响应文本不含工单标题。",
    "AC-M6-04：employee 仅能读取 created_by == actor.id 的工单；同租户其他员工及跨租户读取统一抛 404 NOT_FOUND，不泄露 title。",
    "assign_ticket/suspend_ticket 支持可选 version：请求携带且不等于当前 version 时抛 409 VERSION_CONFLICT；状态非法时抛 409 INVALID_TRANSITION；成功写入使用原子写并递增 version。",
    "所有读写基于 data_dir；未提供时使用运行配置的共享 data/ 目录。独立测试必须传临时 data_dir，不依赖工作区默认数据或 chdir。now 可注入固定业务时间。",
    "list_tickets_for_actor 范围：employee 仅 created_by 本人；agent 为本租户 assignee_id 为空或等于本人；tenant_admin 为本租户；platform_admin 返回空 items 的 200 响应以遵守 GET /api/tickets 契约且不泄露任何工单正文。",
    "创建租户、租户用户、平台用户均为写操作，参数校验失败返回 400 VALIDATION_ERROR；平台级接口角色不符返回 403 FORBIDDEN。"
  ]
}
```
