# 「本地 JSON 持久化与并发安全」方案与接口设计

## 设计目标
给出「本地 JSON 持久化与并发安全」的接口、数据结构与错误码约定

## 设计要求
写 docs/design-json.md：接口表、字段表、异常分支

## 验收条款
- 并发创建工单不丢失：以员工会话并行发起 10 个 POST /api/tickets 请求，10 个请求均返回 201；随后 GET /api/tickets?page=1&page_size=100 返回 200，items 数量比创建前增加 10。；验证：创建前调用 GET /api/tickets?page=1&page_size=100 记录 items 数量 n；对同一员工会话并行执行 10 个 curl 调用 POST /api/tickets，检查每个 HTTP 状态码均等于 201；再次调用 GET /api/tickets?page=1&page_size=100，检查 HTTP 状态码 200 且 items 数量等于 n+10。
- JSON 文件保持可解析：并发创建后执行 jq empty data/tickets.json 退出码为 0，文件含全部新建 ticketId。；验证：在 10 个并发 POST /api/tickets 全部返回 201 后执行命令 jq empty data/tickets.json，检查退出码等于 0；执行 grep 检查 data/tickets.json 中出现的 10 个新建 ticketId 字符串数量等于 10。
- 列表分页与筛选生效：GET /api/tickets?page=1&page_size=2&status=open 返回 200，items 长度小于等于 2，meta.page 等于 1，meta.page_size 等于 2，且所有 items 的 status 等于 open。；验证：在存在至少 3 张 open 工单时调用 GET /api/tickets?page=1&page_size=2&status=open，检查 HTTP 状态码 200；检查响应 JSON 的 meta.page 等于 1、meta.page_size 等于 2、items 数组长度小于等于 2；逐个检查 items 元素的 status 等于 open。
- M9 模块的公开接口在独立测试中可完成核心行为（不启动应用服务）

## 结构化设计结果
```json
{
  "artifact": "design-v1",
  "module": "M9",
  "design_notes": [
    "AC-M9-01：create_ticket 在按 data_dir 解析路径分片的进程内 RLock 保护下完成“读取 tickets.json → 追加 → 原子写回”，串行化同文件并发写，避免丢单；10 个并行 POST /api/tickets 均返回 201，随后 list_tickets 的 items 数量为创建前 n+10。",
    "AC-M9-02：data/tickets.json 始终为工单对象 JSON 数组；write_tickets/create_ticket/update_ticket 均先写同目录临时文件再 os.replace，禁止半写文件；并发后 jq empty 退出码为 0，10 个新建 ticketId 各出现一次。",
    "AC-M9-03：list_tickets 先按 tenant_id/created_by/assignee_id/status 精确筛选并计算 total，再按 page/page_size 切片；返回 {items, meta}，meta.page 与 meta.page_size 回显请求值，items 中每个元素 status 等于筛选的 status。",
    "公开接口独立测试：测试直接 import src.json.service 并传 data_dir=临时目录、now=固定时间，不启动 src.app，不依赖工作区默认 data/；服务层返回可 JSON 化 dict，与实体字段一致。",
    "错误处理：服务层抛出 ValidationError/NOT_FOUND/VersionConflictError，分别携带 error.code=VALIDATION_ERROR/NOT_FOUND/VERSION_CONFLICT；API 层统一返回 {\"error\":{\"code\":\"...\",\"message\":\"...\"}}，不得把 409 统一改成 CONFLICT。",
    "数据约定：工单只读写 data/tickets.json 的数组，员工字段统一 created_by，坐席字段 assignee_id；缺省文件不存在时创建 []，不编造种子工单；时间由 now 或当前 UTC 生成，不写死具体日期。",
    "并发更新：update_ticket 在锁内读取当前版本；expected_version 不为 None 且不等于当前 version 时抛 VersionConflictError，返回 409 VERSION_CONFLICT；不存在抛 NotFoundError，返回 404 NOT_FOUND。"
  ],
  "endpoints": [
    {
      "id": "m9-list-tickets",
      "method": "GET",
      "path": "/api/tickets",
      "success_status": 200,
      "error_statuses": [
        401
      ],
      "request": {
        "query": {
          "page": "int, optional, default 1",
          "page_size": "int, optional, default 20",
          "status": "str, optional, exact status filter"
        }
      },
      "response": {
        "items": "Ticket[]",
        "meta": "PageMeta"
      }
    },
    {
      "id": "m9-create-ticket",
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
        "body": "TicketCreateRequest"
      },
      "response": "Ticket"
    },
    {
      "id": "m9-get-ticket",
      "method": "GET",
      "path": "/api/tickets/{ticket_id}",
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
          "ticket_id": "str"
        }
      },
      "response": "Ticket"
    },
    {
      "id": "m9-update-ticket",
      "method": "PATCH",
      "path": "/api/tickets/{ticket_id}",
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
          "ticket_id": "str"
        },
        "body": "TicketUpdateRequest"
      },
      "response": "Ticket"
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
          "description": "P1/P2/P3/P4"
        },
        {
          "name": "status",
          "type": "string",
          "required": true,
          "description": "new/open/pending/resolved/closed"
        },
        {
          "name": "created_by",
          "type": "string",
          "required": true,
          "description": "提交员工用户ID"
        },
        {
          "name": "assignee_id",
          "type": "string|null",
          "required": false,
          "description": "坐席ID"
        },
        {
          "name": "version",
          "type": "integer",
          "required": true,
          "description": "从1开始，每次更新递增"
        },
        {
          "name": "first_response_due_at",
          "type": "string",
          "required": true,
          "description": "UTC ISO8601，以Z结尾"
        },
        {
          "name": "resolution_due_at",
          "type": "string",
          "required": true,
          "description": "UTC ISO8601，以Z结尾"
        },
        {
          "name": "first_response_at",
          "type": "string|null",
          "required": false
        },
        {
          "name": "resolved_at",
          "type": "string|null",
          "required": false
        },
        {
          "name": "closed_at",
          "type": "string|null",
          "required": false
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
        },
        {
          "name": "comments",
          "type": "array",
          "required": false
        },
        {
          "name": "suspended_at",
          "type": "string|null",
          "required": false
        }
      ]
    },
    {
      "name": "TicketListResponse",
      "fields": [
        {
          "name": "items",
          "type": "Ticket[]",
          "required": true
        },
        {
          "name": "meta",
          "type": "PageMeta",
          "required": true
        }
      ]
    },
    {
      "name": "PageMeta",
      "fields": [
        {
          "name": "page",
          "type": "integer",
          "required": true
        },
        {
          "name": "page_size",
          "type": "integer",
          "required": true
        },
        {
          "name": "total",
          "type": "integer",
          "required": true
        }
      ]
    },
    {
      "name": "ErrorResponse",
      "fields": [
        {
          "name": "error",
          "type": "ErrorDetail",
          "required": true
        }
      ]
    },
    {
      "name": "ErrorDetail",
      "fields": [
        {
          "name": "code",
          "type": "string",
          "required": true
        },
        {
          "name": "message",
          "type": "string",
          "required": true
        }
      ]
    },
    {
      "name": "TicketCreateRequest",
      "fields": [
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
          "required": true
        }
      ]
    },
    {
      "name": "TicketUpdateRequest",
      "fields": [
        {
          "name": "expected_version",
          "type": "integer",
          "required": true
        },
        {
          "name": "changes",
          "type": "object",
          "required": true
        }
      ]
    }
  ],
  "public_api": [
    "src.json.service.read_tickets(data_dir: str | Path = \"data\") -> list[dict]",
    "src.json.service.write_tickets(tickets: list[dict], data_dir: str | Path = \"data\") -> None",
    "src.json.service.create_ticket(ticket: dict, data_dir: str | Path = \"data\", now: str | None = None) -> dict",
    "src.json.service.get_ticket(ticket_id: str, data_dir: str | Path = \"data\") -> dict | None",
    "src.json.service.update_ticket(ticket_id: str, changes: dict, expected_version: int | None = None, data_dir: str | Path = \"data\", now: str | None = None) -> dict",
    "src.json.service.list_tickets(data_dir: str | Path = \"data\", page: int = 1, page_size: int = 20, status: str | None = None, tenant_id: str | None = None, created_by: str | None = None, assignee_id: str | None = None) -> dict",
    "src.json.models.Ticket",
    "src.json.models.TicketListResponse",
    "src.json.models.PageMeta",
    "src.json.models.ErrorResponse",
    "src.json.models.ErrorDetail",
    "src.json.models.TicketCreateRequest",
    "src.json.models.TicketUpdateRequest",
    "src.json.models.ValidationError",
    "src.json.models.NotFoundError",
    "src.json.models.VersionConflictError"
  ]
}
```
