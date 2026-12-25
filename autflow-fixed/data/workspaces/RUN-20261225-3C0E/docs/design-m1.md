# 「M1 学生身份确认」方案与接口设计

## 设计目标
给出「M1 学生身份确认」的接口、数据结构与错误码约定

## 设计要求
写 docs/design-m1.md：接口表、字段表、异常分支

## 验收条款
- POST /api/session 参数缺失返回 400，非白名单或姓名不匹配返回 403，且不产生有效 sid 会话。；验证：依次调用 POST /api/session：body={} 断言 400；body={"studentId":"2025001"} 断言 400；body={"studentId":"2025099","name":"张三"} 断言 403；body={"studentId":"2025001","name":"李四"} 断言 403。对 403 响应断言 Set-Cookie 不含有效 sid；再以该响应 Cookie 调用 GET /api/reservations/mine 断言 401。
- 未登录调用 GET /api/classrooms、POST /api/reservations、GET /api/reservations/mine、GET /api/reservations/{id}、POST /api/reservations/{id}/cancel、POST /api/reservations/{id}/checkin 均返回 401。；验证：不携带 Cookie，依次调用 GET /api/classrooms?building=A&date=2030-05-21&start=10:00&end=12:00、POST /api/reservations、GET /api/reservations/mine、GET /api/reservations/any-id、POST /api/reservations/any-id/cancel、POST /api/reservations/any-id/checkin；断言每个响应 HTTP 状态码均为 401。
- M1 模块的公开接口在独立测试中可完成核心行为（不启动应用服务）

## 结构化设计结果
```json
{
  "artifact": "design-v1",
  "endpoints": [
    {
      "id": "M1-POST-SESSION",
      "method": "POST",
      "path": "/api/session",
      "success_status": 200,
      "error_statuses": [
        400,
        403
      ],
      "request": {
        "contentType": "application/json",
        "body": {
          "studentId": {
            "type": "string",
            "required": true,
            "description": "白名单学号；缺失、非字符串或空字符串返回 400"
          },
          "name": {
            "type": "string",
            "required": true,
            "description": "与 data/students.json 中 studentId 对应的姓名；缺失、非字符串或空字符串返回 400"
          }
        }
      },
      "response": {
        "200": {
          "entity": "SessionResponse",
          "fields": [
            "studentId",
            "name"
          ],
          "description": "响应体顶层回显请求中的 studentId 与 name；同时通过 Set-Cookie 写入 sid=<token>"
        },
        "400": {
          "entity": "ErrorResponse",
          "fields": [
            "error"
          ],
          "description": "参数缺失或类型非法；不创建会话、不设置有效 sid"
        },
        "403": {
          "entity": "ErrorResponse",
          "fields": [
            "error"
          ],
          "description": "学号不在白名单或姓名不匹配；不创建会话、不设置有效 sid"
        }
      }
    }
  ],
  "entities": [
    {
      "name": "Student",
      "module": "src.m1.models",
      "fields": {
        "studentId": "str",
        "name": "str"
      }
    },
    {
      "name": "Session",
      "module": "src.m1.models",
      "fields": {
        "sid": "str",
        "studentId": "str",
        "name": "str"
      }
    },
    {
      "name": "SessionResponse",
      "module": "src.m1.models",
      "fields": {
        "studentId": "str",
        "name": "str"
      }
    },
    {
      "name": "ErrorResponse",
      "module": "src.m1.models",
      "fields": {
        "error": "str"
      }
    }
  ],
  "public_api": [
    "src.m1.models.Student",
    "src.m1.models.Session",
    "src.m1.models.SessionResponse",
    "src.m1.models.ErrorResponse",
    "src.m1.models.InvalidSessionRequestError",
    "src.m1.models.SessionForbiddenError",
    "src.m1.service.SessionStore",
    "src.m1.service.load_students(data_dir: str = \"data\") -> dict[str, dict[str, str]]",
    "src.m1.service.find_student(student_id: str, *, data_dir: str = \"data\") -> src.m1.models.Student | None",
    "src.m1.service.login_student(student_id: str | None, name: str | None, *, data_dir: str = \"data\", session_store: src.m1.service.SessionStore | None = None) -> dict[str, str]",
    "src.m1.service.authenticate_session(sid: str | None, *, session_store: src.m1.service.SessionStore | None = None) -> src.m1.models.Student | None",
    "src.m1.service.authenticate_cookie(cookie_header: str | None, *, session_store: src.m1.service.SessionStore | None = None) -> src.m1.models.Student | None",
    "src.m1.service.error_response(status: int, message: str) -> tuple[int, dict[str, str], dict[str, str]]",
    "src.m1.service.session_success_response(student_id: str, name: str, sid: str) -> tuple[int, dict[str, str], dict[str, str]]",
    "src.m1.service.reset_default_session_store() -> None",
    "src.api.m1.handle_request(method: str, path: str, *, body: dict | None = None, cookie_header: str | None = None, data_dir: str = \"data\", session_store: src.m1.service.SessionStore | None = None, now: datetime.datetime | None = None) -> tuple[int, dict, dict[str, str]]"
  ],
  "design_notes": [
    "AC-M1-01：POST /api/session 由 src.api.m1.handle_request 分发，调用 src.m1.service.login_student 校验并创建会话，再调用 src.m1.service.session_success_response 返回 200、响应体 {\"studentId\": 请求值, \"name\": 请求值} 与 Set-Cookie。Cookie 固定为 sid=<token>; Path=/; HttpOnly; SameSite=Lax；sid 使用 secrets.token_urlsafe(32) 生成，不在响应体中回显。",
    "AC-M1-02：login_student 先校验 studentId 和 name 均为非空字符串且为 str，缺失或非法时抛出 src.m1.models.InvalidSessionRequestError，接口层映射为 400；随后读取 data_dir/students.json，仅当 studentId 存在且姓名完全一致时成功，否则抛出 src.m1.models.SessionForbiddenError，接口层映射为 403。400/403 分支不调用 SessionStore.create，error_response 返回空 headers，因此不产生有效 sid Cookie；以该响应 Cookie 访问受保护接口会因 SessionStore 无对应会话而返回 401。",
    "AC-M1-03：所有受保护接口的接口层在业务处理前必须调用 src.m1.service.authenticate_cookie(cookie_header, session_store=...)。该函数解析 Cookie 中的 sid 并调用 authenticate_session；无 sid、sid 为空或会话不存在时返回 None，接口层必须调用 error_response(401, \"unauthorized\") 返回 401，且不得继续读取业务数据。M1 不注册受保护路由，路由集合仍由唯一入口 src.app:create_app 管理；M1 只贡献 /api/session 与统一认证服务函数。",
    "src.m1.service.SessionStore 提供公开方法 create(student_id: str, name: str) -> str、get(sid: str) -> Session | None、invalidate(sid: str) -> None、clear() -> None。内部用线程锁保护内存字典，禁止写入 data/*.json，避免新增第五个数据文件；服务重启后内存会话丢失，但规格未要求会话持久化。",
    "login_student 成功返回可 JSON 化的 dict，字段固定为 {\"studentId\": str, \"name\": str, \"sid\": str}；sid 仅供接口层构造 Set-Cookie，接口层不得把 sid 放入响应体。find_student 与 authenticate_session、authenticate_cookie 返回 Student 模型或 None；load_students 返回 {studentId: {\"studentId\": str, \"name\": str}} 形式的可 JSON 化 dict。",
    "data_dir 默认值为 \"data\"，所有读取学生白名单的函数都接受 data_dir 以便独立测试注入临时目录；students.json 缺失、JSON 非法或结构不符合数组对象时 load_students 返回空字典，login_student 对任何学号走 403 分支，不产生 500。固定种子只使用 2025001=张三、2025002=李四；2025099 仅作为验收中的非白名单示例。",
    "handle_request 接受已解析的 body 与 Cookie 请求头字符串，并保留 now: datetime.datetime | None = None 以统一独立测试的时钟注入接口；M1 登录不依赖时间。非 POST /api/session 的独立调用返回 404 {\"error\": \"not found\"}，该 404 不属于 /api/session 的契约错误状态，正常应用中不会将其他路由分发给 M1。",
    "错误响应统一为 {\"error\": \"非空消息\"}：400 使用 \"studentId and name are required\"，403 使用 \"student is not allowed\"，401 使用 \"unauthorized\"；403 不区分学号不存在与姓名不匹配，避免泄漏白名单细节。错误响应 headers 均为空对象，不设置 Set-Cookie。",
    "src.api.m1.handle_request 只能调用 public_api 中声明的服务函数完成校验、会话创建与响应拼装；其他接口层也只能调用 public_api 中声明的 authenticate_cookie、error_response 等入口，不得依赖未声明的内部 helper 或自造认证头。",
    "reset_default_session_store 仅用于独立测试隔离默认内存会话存储；生产请求应使用 login_student 与 authenticate_cookie 的默认单例，或在同一测试中显式复用同一个 SessionStore 实例。"
  ]
}
```
