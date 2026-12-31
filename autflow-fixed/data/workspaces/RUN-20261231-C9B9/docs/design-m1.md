# 「身份认证与角色权限」方案与接口设计

## 设计目标
给出「身份认证与角色权限」的接口、数据结构与错误码约定

## 设计要求
写 docs/design-m1.md：接口表、字段表、异常分支

## 验收条款
- 未登录访问受保护接口返回 401。；验证：不携带会话 Cookie 调用 GET /api/appointments/mine，断言 HTTP 状态码为 401 且响应体为 JSON。；探针：`curl -s -o /dev/null -w '%{http_code}' http://localhost:3000/api/appointments/mine`
- 病人调用管理员排班创建接口返回 403。；验证：以病人会话调用 POST /api/schedules，请求体为合法排班 JSON，断言 HTTP 状态码为 403。
- 医生调用审计接口返回 403。；验证：以医生会话调用 GET /api/audit-logs，断言 HTTP 状态码为 403。
- 管理员调用预约创建接口返回 403。；验证：以管理员会话调用 POST /api/appointments，请求体为合法预约 JSON，断言 HTTP 状态码为 403。
- 三类角色登录后默认首页和导航菜单按角色区分。；验证：分别以病人、医生、管理员登录后请求 GET /api/me，断言 HTTP 状态码为 200，响应 JSON 含 role 字段（分别为 patient、doctor、admin）、defaultHome 字段（分别为 /patient、/doctor、/admin）和 menu 数组（元素为菜单项标识字符串，三类角色菜单集合互不相同）；再请求对应首页 HTML，断言页面包含该角色专属导航文本且不包含其他角色专属入口文本。三类角色专属文本清单固定为：病人专属“找医生”“我的预约”“候补”，医生专属“我的排班”“我的病人”，管理员专属“排班管理”“预约总览”“统计审计”；断言病人页包含病人专属文本且不包含医生专属与管理员专属文本，医生页包含医生专属文本且不包含病人专属与管理员专属文本，管理员页包含管理员专属文本且不包含病人专属与医生专属文本。GET /api/me 响应体结构固定为 {role, defaultHome, menu}，menu 为字符串数组。
- M1 模块的公开接口在独立测试中可完成核心行为（不启动应用服务）

## 结构化设计结果
```json
{
  "artifact": "design-v1",
  "endpoints": [
    {
      "id": "auth_login",
      "method": "POST",
      "path": "/api/auth/login",
      "success_status": 200,
      "error_statuses": [
        400
      ],
      "request": {
        "body": {
          "username": "string, 必填",
          "password": "string, 必填"
        }
      },
      "response": {
        "status": 200,
        "body": {
          "user": {
            "id": "string",
            "username": "string",
            "role": "patient|doctor|admin"
          },
          "role": "patient|doctor|admin",
          "defaultHome": "/patient|/doctor|/admin",
          "menu": [
            "string"
          ]
        },
        "headers": {
          "Set-Cookie": "session=<token>; Path=/; HttpOnly; SameSite=Lax"
        }
      }
    },
    {
      "id": "auth_logout",
      "method": "POST",
      "path": "/api/auth/logout",
      "success_status": 200,
      "error_statuses": [
        401
      ],
      "request": {
        "cookie": "session, 必填"
      },
      "response": {
        "status": 200,
        "body": {
          "ok": "boolean"
        },
        "headers": {
          "Set-Cookie": "session=; Path=/; Max-Age=0; HttpOnly; SameSite=Lax"
        }
      }
    },
    {
      "id": "me_get",
      "method": "GET",
      "path": "/api/me",
      "success_status": 200,
      "error_statuses": [
        401
      ],
      "request": {
        "cookie": "session, 必填"
      },
      "response": {
        "status": 200,
        "body": {
          "role": "patient|doctor|admin",
          "defaultHome": "/patient|/doctor|/admin",
          "menu": [
            "string"
          ]
        }
      }
    },
    {
      "id": "schedules_list",
      "method": "GET",
      "path": "/api/schedules",
      "success_status": 200,
      "error_statuses": [
        401
      ],
      "request": {
        "cookie": "session, 必填",
        "query": {
          "doctorId": "string, 可选",
          "departmentId": "string, 可选",
          "date": "YYYY-MM-DD, 可选"
        }
      },
      "response": {
        "status": 200,
        "body": {
          "items": [
            {
              "id": "string",
              "doctorId": "string",
              "departmentId": "string",
              "date": "YYYY-MM-DD",
              "startTime": "HH:mm",
              "endTime": "HH:mm",
              "capacity": "integer",
              "bookedCount": "integer"
            }
          ]
        }
      }
    },
    {
      "id": "schedules_create",
      "method": "POST",
      "path": "/api/schedules",
      "success_status": 201,
      "error_statuses": [
        400,
        401,
        403,
        409
      ],
      "request": {
        "cookie": "session, 必填",
        "body": {
          "doctorId": "string, 必填",
          "departmentId": "string, 可选",
          "date": "YYYY-MM-DD, 必填",
          "startTime": "HH:mm, 必填",
          "endTime": "HH:mm, 必填",
          "capacity": "integer, 必填, 1-50"
        }
      },
      "response": {
        "status": 201,
        "body": {
          "id": "string",
          "doctorId": "string",
          "departmentId": "string",
          "date": "YYYY-MM-DD",
          "startTime": "HH:mm",
          "endTime": "HH:mm",
          "capacity": "integer",
          "bookedCount": "integer"
        }
      }
    },
    {
      "id": "schedules_get",
      "method": "GET",
      "path": "/api/schedules/{param}",
      "success_status": 200,
      "error_statuses": [
        401,
        404
      ],
      "request": {
        "cookie": "session, 必填",
        "path": {
          "param": "scheduleId, string, 必填"
        }
      },
      "response": {
        "status": 200,
        "body": {
          "id": "string",
          "doctorId": "string",
          "departmentId": "string",
          "date": "YYYY-MM-DD",
          "startTime": "HH:mm",
          "endTime": "HH:mm",
          "capacity": "integer",
          "bookedCount": "integer"
        }
      }
    },
    {
      "id": "appointments_list",
      "method": "GET",
      "path": "/api/appointments",
      "success_status": 200,
      "error_statuses": [
        400,
        401,
        403
      ],
      "request": {
        "cookie": "session, 必填",
        "query": {
          "date": "YYYY-MM-DD, 可选"
        }
      },
      "response": {
        "status": 200,
        "body": {
          "items": [
            {
              "id": "string",
              "patientId": "string",
              "scheduleId": "string",
              "doctorId": "string",
              "status": "booked|cancelled|completed",
              "note": "string"
            }
          ]
        }
      }
    },
    {
      "id": "appointments_create",
      "method": "POST",
      "path": "/api/appointments",
      "success_status": 201,
      "error_statuses": [
        400,
        401,
        403,
        409
      ],
      "request": {
        "cookie": "session, 必填",
        "body": {
          "scheduleId": "string, 必填"
        }
      },
      "response": {
        "status": 201,
        "body": {
          "id": "string",
          "patientId": "string",
          "scheduleId": "string",
          "status": "booked"
        }
      }
    },
    {
      "id": "appointments_mine",
      "method": "GET",
      "path": "/api/appointments/mine",
      "success_status": 200,
      "error_statuses": [
        400,
        401,
        403
      ],
      "request": {
        "cookie": "session, 必填"
      },
      "response": {
        "status": 200,
        "body": {
          "items": [
            {
              "id": "string",
              "patientId": "string",
              "scheduleId": "string",
              "status": "booked|cancelled|completed",
              "note": "string"
            }
          ]
        }
      }
    },
    {
      "id": "appointments_cancel",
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
        "cookie": "session, 必填",
        "path": {
          "param": "appointmentId, string, 必填"
        }
      },
      "response": {
        "status": 200,
        "body": {
          "id": "string",
          "patientId": "string",
          "scheduleId": "string",
          "status": "cancelled"
        }
      }
    },
    {
      "id": "appointments_complete",
      "method": "POST",
      "path": "/api/appointments/{param}/complete",
      "success_status": 200,
      "error_statuses": [
        400,
        401,
        403,
        404,
        409
      ],
      "request": {
        "cookie": "session, 必填",
        "path": {
          "param": "appointmentId, string, 必填"
        },
        "body": {
          "note": "string, 必填且非空"
        }
      },
      "response": {
        "status": 200,
        "body": {
          "id": "string",
          "patientId": "string",
          "scheduleId": "string",
          "status": "completed",
          "note": "string"
        }
      }
    },
    {
      "id": "waitlist_list",
      "method": "GET",
      "path": "/api/waitlist",
      "success_status": 200,
      "error_statuses": [
        400,
        401
      ],
      "request": {
        "cookie": "session, 必填",
        "query": {
          "scheduleId": "string, 可选"
        }
      },
      "response": {
        "status": 200,
        "body": {
          "items": [
            {
              "id": "string",
              "scheduleId": "string",
              "patientId": "string",
              "status": "waiting|promoted",
              "position": "integer",
              "joinedAt": "ISO datetime"
            }
          ]
        }
      }
    },
    {
      "id": "waitlist_join",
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
        "cookie": "session, 必填",
        "body": {
          "scheduleId": "string, 必填"
        }
      },
      "response": {
        "status": 201,
        "body": {
          "id": "string",
          "scheduleId": "string",
          "patientId": "string",
          "status": "waiting",
          "position": "integer",
          "joinedAt": "ISO datetime"
        }
      }
    },
    {
      "id": "stats_get",
      "method": "GET",
      "path": "/api/stats",
      "success_status": 200,
      "error_statuses": [
        401,
        403
      ],
      "request": {
        "cookie": "session, 必填"
      },
      "response": {
        "status": 200,
        "body": {
          "bookedCount": "integer",
          "cancelledCount": "integer",
          "completedCount": "integer",
          "waitingCount": "integer",
          "scheduleCount": "integer"
        }
      }
    },
    {
      "id": "audit_logs_get",
      "method": "GET",
      "path": "/api/audit-logs",
      "success_status": 200,
      "error_statuses": [
        401,
        403
      ],
      "request": {
        "cookie": "session, 必填"
      },
      "response": {
        "status": 200,
        "body": {
          "items": [
            {
              "id": "string",
              "action": "string",
              "actorId": "string",
              "actorRole": "patient|doctor|admin",
              "targetId": "string",
              "createdAt": "ISO datetime"
            }
          ]
        }
      }
    },
    {
      "id": "patient_page",
      "method": "GET",
      "path": "/patient",
      "success_status": 200,
      "error_statuses": [
        401
      ],
      "request": {
        "cookie": "session, 必填"
      },
      "response": {
        "status": 200,
        "content_type": "text/html; charset=utf-8",
        "body": "HTML 页面，包含病人专属导航文本“找医生”“我的预约”“候补”，不包含医生专属与管理员专属文本"
      }
    },
    {
      "id": "doctor_page",
      "method": "GET",
      "path": "/doctor",
      "success_status": 200,
      "error_statuses": [
        401
      ],
      "request": {
        "cookie": "session, 必填"
      },
      "response": {
        "status": 200,
        "content_type": "text/html; charset=utf-8",
        "body": "HTML 页面，包含医生专属导航文本“我的排班”“我的病人”，不包含病人专属与管理员专属文本"
      }
    },
    {
      "id": "admin_page",
      "method": "GET",
      "path": "/admin",
      "success_status": 200,
      "error_statuses": [
        401
      ],
      "request": {
        "cookie": "session, 必填"
      },
      "response": {
        "status": 200,
        "content_type": "text/html; charset=utf-8",
        "body": "HTML 页面，包含管理员专属导航文本“排班管理”“预约总览”“统计审计”，不包含病人专属与医生专属文本"
      }
    }
  ],
  "entities": [
    {
      "name": "User",
      "fields": {
        "id": "string",
        "username": "string",
        "password": "string",
        "role": "patient|doctor|admin"
      }
    },
    {
      "name": "Session",
      "fields": {
        "token": "string",
        "userId": "string",
        "role": "patient|doctor|admin",
        "createdAt": "ISO datetime"
      }
    },
    {
      "name": "MeResponse",
      "fields": {
        "role": "patient|doctor|admin",
        "defaultHome": "/patient|/doctor|/admin",
        "menu": [
          "string"
        ]
      }
    },
    {
      "name": "Schedule",
      "fields": {
        "id": "string",
        "doctorId": "string",
        "departmentId": "string",
        "date": "YYYY-MM-DD",
        "startTime": "HH:mm",
        "endTime": "HH:mm",
        "capacity": "integer",
        "bookedCount": "integer"
      }
    },
    {
      "name": "Appointment",
      "fields": {
        "id": "string",
        "patientId": "string",
        "scheduleId": "string",
        "doctorId": "string",
        "status": "booked|cancelled|completed",
        "note": "string"
      }
    },
    {
      "name": "WaitlistEntry",
      "fields": {
        "id": "string",
        "scheduleId": "string",
        "patientId": "string",
        "status": "waiting|promoted",
        "position": "integer",
        "joinedAt": "ISO datetime"
      }
    },
    {
      "name": "Stats",
      "fields": {
        "bookedCount": "integer",
        "cancelledCount": "integer",
        "completedCount": "integer",
        "waitingCount": "integer",
        "scheduleCount": "integer"
      }
    },
    {
      "name": "AuditLog",
      "fields": {
        "id": "string",
        "action": "string",
        "actorId": "string",
        "actorRole": "patient|doctor|admin",
        "targetId": "string",
        "createdAt": "ISO datetime"
      }
    }
  ],
  "public_api": [
    "src.m1.models.User",
    "src.m1.models.Session",
    "src.m1.models.MeResponse",
    "src.m1.models.Schedule",
    "src.m1.models.Appointment",
    "src.m1.models.WaitlistEntry",
    "src.m1.models.Stats",
    "src.m1.models.AuditLog",
    "src.m1.service.login(username: str, password: str, data_dir: str | None = None, now: str | None = None) -> dict",
    "src.m1.service.logout(token: str, data_dir: str | None = None) -> dict",
    "src.m1.service.get_me(token: str, data_dir: str | None = None) -> dict",
    "src.m1.service.require_role(token: str, allowed_roles: list[str], data_dir: str | None = None) -> dict",
    "src.m1.service.role_home(role: str) -> str",
    "src.m1.service.role_menu(role: str) -> list[str]",
    "src.m1.service.render_role_page(role: str) -> str",
    "src.api.m1.handle_request(method: str, path: str, headers: dict | None = None, body: dict | None = None, data_dir: str | None = None, now: str | None = None) -> tuple[int, dict | str, dict]"
  ],
  "design_notes": [
    "AC-M1-01：未携带会话 Cookie 调用 GET /api/appointments/mine 时，handle_request 返回 401 且响应体为 JSON 错误对象；服务层 get_me/require_role 对缺失或无效 token 抛出未授权错误，由分发入口统一映射为 401。",
    "AC-M1-02：POST /api/schedules 仅允许 admin；病人会话调用时 require_role 校验失败，返回 403，且不进入排班创建逻辑。",
    "AC-M1-03：GET /api/audit-logs 仅允许 admin；医生会话调用返回 403。",
    "AC-M1-04：POST /api/appointments 仅允许 patient；管理员会话调用返回 403。",
    "AC-M1-05：GET /api/me 固定返回 {role, defaultHome, menu}；role 为 patient/doctor/admin，defaultHome 分别为 /patient、/doctor、/admin，menu 为字符串数组且三类角色菜单集合互不相同。role_home 与 role_menu 为唯一映射来源。",
    "AC-M1-05 页面：/patient、/doctor、/admin 由 render_role_page 生成 HTML，分别只包含本角色专属导航文本，不包含其他角色专属文本；未登录访问返回 401。",
    "会话协议：登录成功通过 Set-Cookie 下发 session Cookie，后续请求携带该 Cookie；logout 清除会话并返回 200，未登录调用 logout 返回 401。",
    "错误处理：参数错误 400、未登录 401、越权 403、找不到对象 404、状态冲突 409；所有错误响应体均为 JSON，包含 error 字段与 message 字段。",
    "数据与时间：服务层支持 data_dir 与 now 注入，独立测试可使用临时目录和固定 APP_NOW 验证；本地 JSON 写入采用单进程互斥锁与临时文件原子 rename。",
    "接口层 src/api/m1.py 仅调用 public_api 中声明的服务函数，不自行实现认证、角色判断或响应拼装逻辑。"
  ]
}
```
