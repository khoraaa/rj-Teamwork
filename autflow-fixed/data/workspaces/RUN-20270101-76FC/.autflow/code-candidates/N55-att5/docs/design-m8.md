# 「浏览器角色工作台隔离」方案与接口设计

## 设计目标
给出「浏览器角色工作台隔离」的接口、数据结构与错误码约定

## 设计要求
写 docs/design-m8.md：接口表、字段表、异常分支

## 验收条款
- 甲方员工工作台页面只出现我的工单与新建工单：员工登录后 GET /app/employee 返回 200，HTML 包含“我的工单”和“新建工单”，不包含“统计”、“审计”、“待处理队列”、“租户管理”。；验证：以员工会话执行 GET /app/employee，检查 HTTP 状态码 200；对响应体执行 grep，要求同时包含字符串 我的工单 与 新建工单，且不包含 统计、审计、待处理队列、租户管理 四个字符串，grep 检查退出码为 0。
- 租户坐席工作台页面只出现待处理队列与我负责的工单：坐席登录后 GET /app/agent 返回 200，HTML 包含“待处理队列”和“我负责的工单”，不包含“租户管理”、“全局配置”、“审计”。；验证：以坐席会话执行 GET /app/agent，检查 HTTP 状态码 200；对响应体执行 grep，要求同时包含字符串 待处理队列 与 我负责的工单，且不包含 租户管理、全局配置、审计 三个字符串，grep 检查退出码为 0。
- 租户管理员工作台页面出现本租户工单、成员、SLA 策略、统计、审计：租户管理员登录后 GET /app/tenant-admin 返回 200，HTML 包含“本租户工单”、“成员”、“SLA 策略”、“统计”、“审计”，不包含“平台账号”。；验证：以租户管理员会话执行 GET /app/tenant-admin，检查 HTTP 状态码 200；对响应体执行 grep，要求同时包含字符串 本租户工单、成员、SLA 策略、统计、审计，且不包含 平台账号，grep 检查退出码为 0。
- 平台管理员工作台页面出现租户管理、平台账号、全局配置：平台管理员登录后 GET /app/platform-admin 返回 200，HTML 包含“租户管理”、“平台账号”、“全局配置”，不包含“待处理队列”。；验证：以平台管理员会话执行 GET /app/platform-admin，检查 HTTP 状态码 200；对响应体执行 grep，要求同时包含字符串 租户管理、平台账号、全局配置，且不包含 待处理队列，grep 检查退出码为 0。
- M8 模块的公开接口在独立测试中可完成核心行为（不启动应用服务）

## 结构化设计结果
```json
{
  "artifact": "design-v1",
  "module": "M8 浏览器角色工作台隔离",
  "design_doc": "docs/design-m8.md",
  "endpoints": [
    {
      "id": "EP-M8-01",
      "method": "GET",
      "path": "/app/employee",
      "success_status": 200,
      "error_statuses": [],
      "request": {
        "headers": {
          "Cookie": "session_id=<登录会话ID>（必需；由 POST /api/auth/login 下发，由 M1 会话解析得到 actor={id,user_id,tenant_id,role}）"
        },
        "path_params": {},
        "query": {},
        "body": null,
        "notes": "无业务入参；页面数据范围完全由会话 actor 决定，禁止通过 query 参数扩大可见范围"
      },
      "response": {
        "content_type": "text/html; charset=utf-8",
        "required_strings": [
          "我的工单",
          "新建工单"
        ],
        "forbidden_strings": [
          "统计",
          "审计",
          "待处理队列",
          "租户管理"
        ],
        "sections": [
          {
            "key": "my_tickets",
            "label": "我的工单",
            "list_scope": "tenant_id == actor.tenant_id 且 created_by == actor.id 的工单",
            "visible_fields": [
              "id",
              "title",
              "status",
              "priority",
              "first_response_due_at",
              "resolution_due_at",
              "version"
            ],
            "actions": [
              "查看详情",
              "追加补充说明"
            ]
          },
          {
            "key": "new_ticket",
            "label": "新建工单",
            "form_fields": [
              "title",
              "description",
              "priority"
            ],
            "actions": [
              "提交新建（POST /api/tickets）"
            ]
          }
        ],
        "visible_fields": [
          "id",
          "title",
          "status",
          "priority",
          "first_response_due_at",
          "resolution_due_at"
        ],
        "actions": [
          "新建工单",
          "追加补充说明"
        ],
        "data_source": [
          "GET /api/tickets",
          "POST /api/tickets"
        ]
      }
    },
    {
      "id": "EP-M8-02",
      "method": "GET",
      "path": "/app/agent",
      "success_status": 200,
      "error_statuses": [],
      "request": {
        "headers": {
          "Cookie": "session_id=<登录会话ID>（必需，M1 会话解析 actor）"
        },
        "path_params": {},
        "query": {},
        "body": null,
        "notes": "无业务入参；队列与负责人列表范围由 actor.tenant_id 与 actor.id 限定"
      },
      "response": {
        "content_type": "text/html; charset=utf-8",
        "required_strings": [
          "待处理队列",
          "我负责的工单"
        ],
        "forbidden_strings": [
          "租户管理",
          "全局配置",
          "审计"
        ],
        "sections": [
          {
            "key": "pending_queue",
            "label": "待处理队列",
            "list_scope": "tenant_id == actor.tenant_id 且 status == \"new\" 且未指派（assignee_id 为空）的工单",
            "visible_fields": [
              "id",
              "title",
              "status",
              "priority",
              "first_response_due_at",
              "resolution_due_at"
            ],
            "actions": [
              "接单（指派给本人 POST /api/tickets/{id}/assign）",
              "查看详情"
            ]
          },
          {
            "key": "my_assigned",
            "label": "我负责的工单",
            "list_scope": "tenant_id == actor.tenant_id 且 assignee_id == actor.id 的工单",
            "visible_fields": [
              "id",
              "title",
              "status",
              "priority",
              "first_response_due_at",
              "resolution_due_at",
              "version"
            ],
            "actions": [
              "评论（可见性 public/internal）",
              "挂起",
              "恢复",
              "解决（必须填写说明）"
            ]
          }
        ],
        "visible_fields": [
          "id",
          "title",
          "status",
          "priority",
          "assignee_id",
          "first_response_due_at",
          "resolution_due_at"
        ],
        "actions": [
          "接单",
          "评论",
          "挂起",
          "恢复",
          "解决"
        ],
        "data_source": [
          "GET /api/tickets",
          "POST /api/tickets/{id}/assign",
          "POST /api/tickets/{id}/comments",
          "POST /api/tickets/{id}/suspend",
          "POST /api/tickets/{id}/resume",
          "POST /api/tickets/{id}/resolve"
        ]
      }
    },
    {
      "id": "EP-M8-03",
      "method": "GET",
      "path": "/app/tenant-admin",
      "success_status": 200,
      "error_statuses": [],
      "request": {
        "headers": {
          "Cookie": "session_id=<登录会话ID>（必需，M1 会话解析 actor）"
        },
        "path_params": {},
        "query": {},
        "body": null,
        "notes": "无业务入参；所有区块只作用于 actor.tenant_id 所属租户"
      },
      "response": {
        "content_type": "text/html; charset=utf-8",
        "required_strings": [
          "本租户工单",
          "成员",
          "SLA 策略",
          "统计",
          "审计"
        ],
        "forbidden_strings": [
          "平台账号"
        ],
        "sections": [
          {
            "key": "tenant_tickets",
            "label": "本租户工单",
            "list_scope": "tenant_id == actor.tenant_id 的全部工单",
            "visible_fields": [
              "id",
              "title",
              "status",
              "priority",
              "created_by",
              "assignee_id",
              "first_response_due_at",
              "resolution_due_at",
              "version"
            ],
            "actions": [
              "筛选（status/priority）",
              "查看详情"
            ]
          },
          {
            "key": "members",
            "label": "成员",
            "list_scope": "tenant_id == actor.tenant_id 的账号（GET /api/tenants/{tenantId}/users）",
            "visible_fields": [
              "id",
              "username",
              "role",
              "tenant_id"
            ],
            "actions": [
              "新增成员（POST /api/tenants/{tenantId}/users）"
            ]
          },
          {
            "key": "sla_policy",
            "label": "SLA 策略",
            "list_scope": "actor.tenant_id 的 P1/P2/P3/P4 策略、工作时间与节假日",
            "visible_fields": [
              "priority",
              "first_response_minutes",
              "resolution_minutes",
              "weekdays",
              "start",
              "end",
              "timezone",
              "holidays"
            ],
            "actions": [
              "编辑策略（PUT /api/sla-policies/{priority}）",
              "编辑工作时间（PUT /api/work-hours）",
              "新增节假日（POST /api/holidays）"
            ]
          },
          {
            "key": "stats",
            "label": "统计",
            "list_scope": "actor.tenant_id 的汇总指标（GET /api/stats/overview）",
            "visible_fields": [
              "total",
              "by_status",
              "sla_overdue"
            ],
            "actions": [
              "刷新统计"
            ]
          },
          {
            "key": "audit",
            "label": "审计",
            "list_scope": "actor.tenant_id 的审计日志（GET /api/audit-logs）",
            "visible_fields": [
              "action",
              "actor_id",
              "ticket_id",
              "created_at"
            ],
            "actions": [
              "查看日志"
            ]
          }
        ],
        "visible_fields": [
          "id",
          "title",
          "status",
          "priority",
          "created_by",
          "assignee_id",
          "total",
          "by_status",
          "sla_overdue"
        ],
        "actions": [
          "筛选工单",
          "管理成员",
          "维护 SLA 策略",
          "查看统计",
          "查看审计"
        ],
        "data_source": [
          "GET /api/tickets",
          "GET /api/tenants/{tenantId}/users",
          "GET /api/sla-policies",
          "GET /api/work-hours",
          "GET /api/holidays",
          "GET /api/stats/overview",
          "GET /api/audit-logs"
        ]
      }
    },
    {
      "id": "EP-M8-04",
      "method": "GET",
      "path": "/app/platform-admin",
      "success_status": 200,
      "error_statuses": [],
      "request": {
        "headers": {
          "Cookie": "session_id=<登录会话ID>（必需，M1 会话解析 actor）"
        },
        "path_params": {},
        "query": {},
        "body": null,
        "notes": "无业务入参；平台视角仅展示租户级汇总，禁止读取任何工单正文"
      },
      "response": {
        "content_type": "text/html; charset=utf-8",
        "required_strings": [
          "租户管理",
          "平台账号",
          "全局配置"
        ],
        "forbidden_strings": [
          "待处理队列"
        ],
        "sections": [
          {
            "key": "tenants",
            "label": "租户管理",
            "list_scope": "全部租户的汇总信息（GET /api/tenants）",
            "visible_fields": [
              "id",
              "name",
              "ticket_count"
            ],
            "actions": [
              "新建租户（POST /api/tenants）",
              "查看租户汇总"
            ]
          },
          {
            "key": "platform_users",
            "label": "平台账号",
            "list_scope": "平台账号列表（GET /api/platform/users）",
            "visible_fields": [
              "id",
              "username",
              "role"
            ],
            "actions": [
              "新建平台账号（POST /api/platform/users）"
            ]
          },
          {
            "key": "global_config",
            "label": "全局配置",
            "list_scope": "平台级只读配置展示（不涉及租户工单数据）",
            "visible_fields": [
              "key",
              "value"
            ],
            "actions": [
              "查看配置"
            ]
          }
        ],
        "visible_fields": [
          "id",
          "name",
          "ticket_count",
          "username",
          "role"
        ],
        "actions": [
          "新建租户",
          "新建平台账号",
          "查看全局配置"
        ],
        "data_source": [
          "GET /api/tenants",
          "POST /api/tenants",
          "GET /api/platform/users",
          "POST /api/platform/users"
        ]
      }
    }
  ],
  "entities": [
    {
      "name": "RolePageSpec",
      "description": "角色工作台页面规格（服务端渲染页面的静态规格表，用于保证页面级隔离而非按钮置灰）",
      "fields": {
        "role": "string（employee|agent|tenant_admin|platform_admin，取自 M1 会话 actor.role）",
        "path": "string（该角色默认首页路径：/app/employee、/app/agent、/app/tenant-admin、/app/platform-admin）",
        "required_labels": "string[]（页面必须出现的区块/导航文字，逐字匹配验收条款）",
        "forbidden_labels": "string[]（该角色页面禁止出现的文字，逐字匹配验收条款）",
        "nav_items": "NavItem[]（该角色导航菜单项；其他角色的菜单项不渲染）",
        "sections": "object[]（页面区块，每项含 key、label、list_scope、visible_fields、actions）",
        "visible_fields": "string[]（该角色列表可见字段白名单）",
        "actions": "string[]（该角色可执行操作白名单）"
      }
    },
    {
      "name": "NavItem",
      "description": "导航菜单项",
      "fields": {
        "key": "string（导航项唯一键）",
        "label": "string（导航文字，必须与验收要求逐字一致）",
        "path": "string（导航目标路径，指向 /app/* 或 /api/* 对应资源页面）"
      }
    },
    {
      "name": "ActorContext",
      "description": "会话上下文（复用 M1 认证协议解析结果，不另造认证体系）",
      "fields": {
        "id": "string（与 user_id 相同）",
        "user_id": "string（与 id 相同）",
        "tenant_id": "string",
        "role": "string（employee|agent|tenant_admin|platform_admin）"
      }
    }
  ],
  "public_api": [],
  "design_notes": [
    "【模块边界】M8（浏览器角色工作台隔离）在本实现计划中没有独立的 Python 实现文件，页面路由 /app/* 由应用装配层 src.app:create_app 承载，因此 public_api 为空数组；本设计不新增任何 src.m8.* 或 src.api.* 之外的文件，接口层只能调用既有模块已冻结的 /api/* 服务能力。",
    "【测试方式】M8 只能通过 HTTP 验证：测试用 src.app:create_app 构造应用（并以应用工厂的数据目录参数 root/data_dir 指向临时目录、不依赖工作区默认 data/，禁止 monkeypatch.chdir），用测试账号登录后携带 Cookie 请求 /app/employee、/app/agent、/app/tenant-admin、/app/platform-admin；测试不得 import 任何未在 public_api 声明的函数，也不得猜测 handle_*_request 之类的内部入口。",
    "【AC-M8-01 对齐】EP-M8-01（GET /app/employee）返回 200、Content-Type text/html; charset=utf-8，响应体必须同时包含字符串「我的工单」「新建工单」，且全文中不出现「统计」「审计」「待处理队列」「租户管理」；禁止字符串的检查范围覆盖模板注释、title、内联 JS 与隐藏 DOM，不能仅靠按钮置灰规避。",
    "【AC-M8-02 对齐】EP-M8-02（GET /app/agent）返回 200，响应体必须同时包含「待处理队列」「我负责的工单」，且不出现「租户管理」「全局配置」「审计」。待处理队列只渲染本租户 status=new 且未指派的工单，我负责的工单只渲染 assignee_id == actor.id 的工单。",
    "【AC-M8-03 对齐】EP-M8-03（GET /app/tenant-admin）返回 200，响应体必须同时包含「本租户工单」「成员」「SLA 策略」「统计」「审计」，且不出现「平台账号」；所有区块的数据查询均以 actor.tenant_id 强制过滤，服务端在渲染前完成范围裁剪。",
    "【AC-M8-04 对齐】EP-M8-04（GET /app/platform-admin）返回 200，响应体必须同时包含「租户管理」「平台账号」「全局配置」，且不出现「待处理队列」；平台管理员页面只渲染租户列表汇总字段 id/name/ticket_count 与平台账号信息，任何区块都不得内嵌工单 title 或 description（与 AC-M6-03、AC-M7-03 一致）。",
    "【页面级隔离实现约定】按路径选择角色模板，按 actor.role 渲染导航与区块集合，按 actor.tenant_id / actor.id 在查询阶段裁剪列表范围与可见字段，按 actor.role 决定渲染哪些操作入口；未授权区块在服务端不生成 DOM，也不下发对应前端脚本，确保隔离不是仅按钮置灰。",
    "【未登录处理】无有效 session_id Cookie 访问任意 /app/* 页面时返回 302 跳转到登录入口（Location 指向登录页，如 /），与 AC-APP-C11 一致；3xx 属于重定向而非契约列出的错误状态码，故本模块四个页面的 error_statuses 均为空数组。",
    "【角色不匹配处理】已登录但 actor.role 与访问路径对应角色不一致时，返回 302 重定向到 actor 角色自己的默认首页（例如 agent 访问 /app/tenant-admin 时跳转 /app/agent），不渲染越权区块，避免任何跨角色数据暴露；同样不计入 error_statuses。",
    "【错误响应结构约定】/app/* 页面路由不返回 JSON 错误外壳，不使用 error.code；其依赖的 /api/* 调用若失败，仍由各业务接口返回冻结契约规定的 JSON 错误（401 UNAUTHENTICATED、403 FORBIDDEN、404 NOT_FOUND、409 INVALID_TRANSITION / VERSION_CONFLICT、400 VALIDATION_ERROR），页面侧仅做导航或提示，不在 HTML 中内联其他租户或平台视角的敏感数据。",
    "【字段白名单约束】各角色页面 visible_fields 与 actions 只能取自本设计列出的集合：员工不得出现解决/指派/关闭入口；坐席不得出现租户成员、SLA 维护、审计入口；租户管理员不得出现平台账号与跨租户入口；平台管理员不得出现任何工单队列入口。",
    "【缺口单列】冻结契约未规定 /app/* 在未登录与角色不匹配时的状态码（仅 AC-APP-C11 允许 302），本设计统一约定为 302 重定向并保持 error_statuses 为空；若后续规格要求 401/403，则需人工同步修订契约与 error_statuses。"
  ]
}
```
