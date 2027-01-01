# 「租户、账号与鉴权」方案与接口设计

## 设计目标
给出「租户、账号与鉴权」的接口、数据结构与错误码约定

## 设计要求
写 docs/design-m1.md：接口表、字段表、异常分支

## 验收条款
- 同一用户名可在不同租户下作为独立账号登录：平台管理员 POST /api/tenants 返回 201 创建 tenant-a 与 tenant-b；POST /api/tenants/{tenantId}/users 返回 201 分别创建 username=alice；两个 alice 分别 POST /api/auth/login 返回 200，随后 GET /api/auth/me 返回 200 且 tenant_id 不同。；验证：用平台管理员会话依次调用 POST /api/tenants 两次，记录两个 tenantId；分别调用 POST /api/tenants/{tenantId}/users 创建 username=alice、password=Passw0rd!；分别调用 POST /api/auth/login，检查 HTTP 状态码 200 且响应体 has tenant_id；分别用各自登录 Cookie 调用 GET /api/auth/me，检查 HTTP 状态码 200 且两个 tenant_id 分别等于两个 tenantId。
- 未登录访问受保护接口返回 401：无会话 Cookie 调用 GET /api/tickets 返回 401 且 JSON error.code=UNAUTHENTICATED；无会话 Cookie 调用 GET /api/auth/me 返回 401。；验证：清空 Cookie 后执行 GET /api/tickets，检查 HTTP 状态码 401、Content-Type 包含 application/json、error.code 等于 UNAUTHENTICATED；再执行 GET /api/auth/me，检查 HTTP 状态码 401。
- 租户 A 账号读取租户 B 工单返回 404 且不泄露存在性：tenant-b 员工登录后 POST /api/tickets 返回 201 得到 ticketId；tenant-a 坐席登录后 GET /api/tickets/{ticketId} 返回 404，响应 JSON 不含该工单 title 与 description；GET /api/tickets 返回 200 且 items 中不含该 ticketId。；验证：在 tenant-b 以员工登录调用 POST /api/tickets 创建 title=tenant-b-secret 的工单，记录 ticketId；以 tenant-a 坐席登录调用 GET /api/tickets/{ticketId}，检查 HTTP 状态码 404、响应体不包含字符串 tenant-b-secret；再调用 GET /api/tickets，检查 HTTP 状态码 200 且 items 数组无 id 等于该 ticketId 的元素。
- M1 模块的公开接口在独立测试中可完成核心行为（不启动应用服务）

## 结构化设计结果
```json
{
  "artifact": "design-v1",
  "endpoints": [
    {
      "id": "m1-auth-login",
      "method": "POST",
      "path": "/api/auth/login",
      "success_status": 200,
      "error_statuses": [
        400,
        401
      ],
      "request": {
        "body": {
          "tenant_id": "string, required",
          "username": "string, required",
          "password": "string, required"
        }
      },
      "response": {
        "body": "AuthActor",
        "headers": {
          "Set-Cookie": "session_id=<session_id>; Path=/; HttpOnly; SameSite=Lax"
        }
      }
    },
    {
      "id": "m1-auth-me",
      "method": "GET",
      "path": "/api/auth/me",
      "success_status": 200,
      "error_statuses": [
        401
      ],
      "request": {
        "cookies": {
          "session_id": "string, required"
        }
      },
      "response": {
        "body": "AuthActor"
      }
    },
    {
      "id": "m1-tenants-list",
      "method": "GET",
      "path": "/api/tenants",
      "success_status": 200,
      "error_statuses": [
        401,
        403
      ],
      "request": {
        "cookies": {
          "session_id": "string, required"
        }
      },
      "response": {
        "body": "TenantList"
      }
    },
    {
      "id": "m1-tenants-create",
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
          "id": "string, optional; if omitted derive from name",
          "name": "string, required"
        }
      },
      "response": {
        "body": "TenantSummary"
      }
    },
    {
      "id": "m1-tenant-users-list",
      "method": "GET",
      "path": "/api/tenants/{tenantId}/users",
      "success_status": 200,
      "error_statuses": [
        401,
        403,
        404
      ],
      "request": {
        "path": {
          "tenantId": "string, required"
        },
        "cookies": {
          "session_id": "string, required"
        }
      },
      "response": {
        "body": "UserList"
      }
    },
    {
      "id": "m1-tenant-users-create",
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
          "role": "string, optional; default employee; allowed employee/agent/tenant_admin"
        }
      },
      "response": {
        "body": "UserPublic"
      }
    },
    {
      "id": "m1-platform-users-list",
      "method": "GET",
      "path": "/api/platform/users",
      "success_status": 200,
      "error_statuses": [
        401,
        403
      ],
      "request": {
        "cookies": {
          "session_id": "string, required"
        }
      },
      "response": {
        "body": "UserList"
      }
    },
    {
      "id": "m1-platform-users-create",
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
          "role": "string, optional; default and only allowed value platform_admin"
        }
      },
      "response": {
        "body": "UserPublic"
      }
    }
  ],
  "entities": [
    {
      "name": "TenantSummary",
      "fields": {
        "id": "string",
        "name": "string",
        "ticket_count": "integer"
      }
    },
    {
      "name": "TenantList",
      "fields": {
        "items": "array<TenantSummary>"
      }
    },
    {
      "name": "UserPublic",
      "fields": {
        "id": "string",
        "user_id": "string",
        "tenant_id": "string",
        "username": "string",
        "role": "string"
      }
    },
    {
      "name": "UserList",
      "fields": {
        "items": "array<UserPublic>"
      }
    },
    {
      "name": "AuthActor",
      "fields": {
        "id": "string",
        "user_id": "string",
        "tenant_id": "string",
        "role": "string"
      }
    },
    {
      "name": "ErrorDetail",
      "fields": {
        "code": "string",
        "message": "string"
      }
    },
    {
      "name": "ErrorResponse",
      "fields": {
        "error": "ErrorDetail"
      }
    }
  ],
  "public_api": [
    "src.m1.models.ApiError",
    "src.m1.service.login_user(tenant_id: str, username: str, password: str, data_dir: str | None = None, now: str | None = None) -> dict",
    "src.m1.service.resolve_actor(session_id: str | None, data_dir: str | None = None, now: str | None = None) -> dict | None",
    "src.m1.service.create_tenant(actor: dict, name: str, tenant_id: str | None = None, data_dir: str | None = None, now: str | None = None) -> dict",
    "src.m1.service.list_tenants(actor: dict, data_dir: str | None = None, now: str | None = None) -> dict",
    "src.m1.service.create_tenant_user(actor: dict, tenant_id: str, username: str, password: str, role: str = \"employee\", data_dir: str | None = None, now: str | None = None) -> dict",
    "src.m1.service.list_tenant_users(actor: dict, tenant_id: str, data_dir: str | None = None, now: str | None = None) -> dict",
    "src.m1.service.create_platform_user(actor: dict, username: str, password: str, role: str = \"platform_admin\", data_dir: str | None = None, now: str | None = None) -> dict",
    "src.m1.service.list_platform_users(actor: dict, data_dir: str | None = None, now: str | None = None) -> dict",
    "src.api.m1.handle_request(method: str, path: str, headers: dict, body: dict | None = None, data_dir: str | None = None, now: str | None = None) -> tuple[int, dict, dict]"
  ],
  "design_notes": [
    "AC-M1-01: POST /api/tenants 由 platform_admin 创建租户并返回 TenantSummary.id；POST /api/tenants/{tenantId}/users 按 (tenant_id, username) 唯一存储，两个租户可分别创建 username=alice；POST /api/auth/login 校验 tenant_id+username+password，响应体 AuthActor 顶层含 tenant_id；GET /api/auth/me 用 session_id Cookie 解析同一 actor，两个 alice 的 tenant_id 分别为两个 tenantId。",
    "AC-M1-02: 所有 M1 受保护接口先调用 resolve_actor(session_id, data_dir, now)；缺失/无效会话返回 401，JSON 体固定为 {\"error\":{\"code\":\"UNAUTHENTICATED\",\"message\":\"...\"}}，Content-Type 为 application/json。/api/tickets 的 401 由工单模块在装配时调用同一 resolve_actor 实现；M1 不定义 /api/tickets 路由。",
    "AC-M1-03: M1 提供 resolve_actor 返回 actor={id,user_id,tenant_id,role} 且 id=user_id；跨租户不可见统一按 NOT_FOUND 处理。GET /api/tenants 只读取 data/tickets.json 按 tenant_id 计数，不读取或返回 title/description；/api/tickets/{ticketId} 的 404 与列表过滤由工单模块使用 actor.tenant_id 实现，M1 不泄露对象存在性。",
    "AC-APP-C05: 登录请求体固定为 tenant_id、username、password；Cookie 名固定为 session_id；actor 固定为 {id,user_id,tenant_id,role}，id 与 user_id 相同；其他模块必须复用 resolve_actor，不另造会话头或认证体系。",
    "AC-APP-C09: 错误码固定：未登录/无效凭据 401 UNAUTHENTICATED；无权限 403 FORBIDDEN；不存在或不可见 404 NOT_FOUND；参数校验/缺少必填字段/同租户重名 400 VALIDATION_ERROR（M1 路由契约未列 409，禁止添加）。所有错误体均为 ErrorResponse。",
    "AC-APP-C11: 页面路由不属于 M1；M1 只提供 resolve_actor，供页面层判断有效会话与角色。未登录页面 302 与角色页面内容由页面装配层实现。",
    "固定数据与种子：运行期读写 data/tenants.json、data/users.json、data/sessions.json；data/tickets.json 仅用于租户 ticket_count 计数。首次使用且 users 不存在时自动写入平台管理员账号 username=platform_admin、password=Passw0rd!、role=platform_admin、tenant_id=\"\"；平台管理员登录时 tenant_id 可为 \"\" 或 \"platform\"。",
    "角色字符串固定为 employee、agent、tenant_admin、platform_admin。平台管理员只能调用租户管理、平台账号接口；租户管理员只能管理本租户用户；普通员工/坐席不能访问租户用户管理接口。POST /api/tenants/{tenantId}/users 不允许创建 platform_admin。",
    "存储与并发：所有写操作使用临时文件+原子替换；测试必须通过 data_dir 注入临时目录、通过 now 注入固定时间；不得依赖工作区默认 data/ 或 monkeypatch.chdir。service 函数返回可 JSON 化 dict；业务错误抛 ApiError，由 src.api.m1.handle_request 统一转换为 JSON 错误响应。"
  ]
}
```
