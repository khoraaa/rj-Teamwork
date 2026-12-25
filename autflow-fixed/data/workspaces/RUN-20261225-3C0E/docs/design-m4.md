# 「M4 我的预约与取消」方案与接口设计

## 设计目标
给出「M4 我的预约与取消」的接口、数据结构与错误码约定

## 设计要求
写 docs/design-m4.md：接口表、字段表、异常分支

## 验收条款
- GET /api/reservations/mine 返回 200，只包含当前学生的完整预约记录。；验证：以 2025001 和 2025002 分别登录，各自创建一条不同时段的预约；再以 2025001 调用 GET /api/reservations/mine；断言 200、响应为数组、每条含完整预约字段；断言所有记录的 studentId=="2025001"，且不包含 2025002 所创建预约的 id。
- GET /api/reservations/{id} 对本人返回 200，对他人返回 403，对不存在返回 404，未登录返回 401。；验证：以 2025001 登录创建预约得到 id=R；以 2025001 调用 GET /api/reservations/R 断言 200 且字段完整；以 2025002 调用 GET /api/reservations/R 断言 403；以 2025001 调用 GET /api/reservations/NO_SUCH_ID 断言 404；不携带 Cookie 调用 GET /api/reservations/R 断言 401。
- POST /api/reservations/{id}/cancel 在开始前取消本人预约返回 200、status=canceled，并立即可被他人重新预约；重复取消返回 409。；验证：在 T=2030-05-20 09:50:00 下以 2025001 创建 2030-05-20 10:00–11:00 的 A-105 预约得到 id=R；调用 POST /api/reservations/R/cancel 断言 200，并通过 GET /api/reservations/R 断言 status=="canceled"；立即以 2025002 对同一教室/日期/时段调用 POST /api/reservations 断言 201；再以 2025001 调用 POST /api/reservations/R/cancel 断言 409。
- POST /api/reservations/{id}/cancel 对已开始、已签到、已释放、非本人、不存在分别返回 409、409、409、403、404。判定顺序约定：cancel 先做身份与存在性校验（401/404/403），再判定状态；对 reserved 记录，若当前时间 >= start 则返回 409（已开始），若当前时间 >= start+15min 则记录已由惰性检查置为 released，同样返回 409；因此重启并设置 APP_NOW=2030-05-20T10:05:00 后调用 cancel 无论是否先触发惰性释放，结果均为 409。；验证：在 T=09:50 创建 10:00 预约 R1，将服务时间推进到 10:05（重启服务并设置 APP_NOW=2030-05-20T10:05:00），调用 POST /api/reservations/R1/cancel 断言 409；在 T=09:50 创建 10:00 预约 R2 并用正确 code 调用 POST /api/reservations/R2/checkin 断言 200，再调用 POST /api/reservations/R2/cancel 断言 409；在 T=09:50 创建 10:00 预约 R3，将服务时间推进到 10:16（APP_NOW=2030-05-20T10:16:00）后调用 GET /api/reservations/R3 触发惰性释放并断言 status=="released"，再调用 POST /api/reservations/R3/cancel 断言 409；另创建未来预约 R4，以 2025002 调用 POST /api/reservations/R4/cancel 断言 403；以 2025001 调用 POST /api/reservations/NO_SUCH_ID/cancel 断言 404。
- M4 模块的公开接口在独立测试中可完成核心行为（不启动应用服务）

## 结构化设计结果
```json
{
  "artifact": "design-v1",
  "endpoints": [
    {
      "id": "M4-01-GET-MINE",
      "method": "GET",
      "path": "/api/reservations/mine",
      "success_status": 200,
      "error_statuses": [
        401
      ],
      "request": {
        "path_params": {},
        "query": {},
        "body": null,
        "auth": "需要有效 sid 会话；由集成层解析为 student_id 后调用 M4 服务。未登录或无效会话返回 401。"
      },
      "response": {
        "success": {
          "type": "array",
          "items": "Reservation",
          "description": "仅包含当前 studentId 的预约记录，每条包含 Reservation 的全部字段，不包含他人预约 id。"
        },
        "error": {
          "type": "object",
          "model": "ErrorResponse",
          "description": "错误体为 {\"error\": \"非空错误说明\"}。"
        }
      }
    },
    {
      "id": "M4-02-GET-DETAIL",
      "method": "GET",
      "path": "/api/reservations/{param}",
      "success_status": 200,
      "error_statuses": [
        401,
        403,
        404
      ],
      "request": {
        "path_params": {
          "param": "预约 id，字符串，必填。"
        },
        "query": {},
        "body": null,
        "auth": "需要有效 sid 会话；由集成层解析为 student_id 后调用 M4 服务。未登录或无效会话返回 401。"
      },
      "response": {
        "success": {
          "type": "object",
          "model": "Reservation",
          "description": "仅本人可读取的完整预约记录。"
        },
        "error": {
          "type": "object",
          "model": "ErrorResponse",
          "description": "未登录 401、不存在 404、非本人 403，错误体为 {\"error\": \"非空错误说明\"}。"
        }
      }
    },
    {
      "id": "M4-03-POST-CANCEL",
      "method": "POST",
      "path": "/api/reservations/{param}/cancel",
      "success_status": 200,
      "error_statuses": [
        401,
        403,
        404,
        409
      ],
      "request": {
        "path_params": {
          "param": "预约 id，字符串，必填。"
        },
        "query": {},
        "body": null,
        "auth": "需要有效 sid 会话；由集成层解析为 student_id 后调用 M4 服务。未登录或无效会话返回 401。"
      },
      "response": {
        "success": {
          "type": "object",
          "model": "Reservation",
          "description": "取消成功后的完整预约记录，status 必为 canceled。"
        },
        "error": {
          "type": "object",
          "model": "ErrorResponse",
          "description": "未登录 401、不存在 404、非本人 403、已开始/已签到/已释放/重复取消 409，错误体为 {\"error\": \"非空错误说明\"}。"
        }
      }
    }
  ],
  "entities": [
    {
      "name": "Reservation",
      "description": "M4 返回的完整预约记录；与 data/reservations.json 中单条预约对象字段集合一致。",
      "fields": [
        {
          "name": "id",
          "type": "string",
          "required": true,
          "description": "预约唯一标识。"
        },
        {
          "name": "studentId",
          "type": "string",
          "required": true,
          "description": "预约学生学号；M4 仅允许本人读取与取消。"
        },
        {
          "name": "classroomId",
          "type": "string",
          "required": true,
          "description": "教室编号，如 A-105。"
        },
        {
          "name": "date",
          "type": "string",
          "required": true,
          "description": "预约日期，格式 YYYY-MM-DD。"
        },
        {
          "name": "start",
          "type": "string",
          "required": true,
          "description": "预约开始时间，格式 HH:MM。"
        },
        {
          "name": "end",
          "type": "string",
          "required": true,
          "description": "预约结束时间，格式 HH:MM。"
        },
        {
          "name": "status",
          "type": "string",
          "required": true,
          "description": "状态枚举，只允许 reserved、checked_in、canceled、released、expired；本轮不产生 expired。"
        },
        {
          "name": "code",
          "type": "string",
          "required": true,
          "description": "6 位预约码，供 M5 到场签到使用。"
        }
      ]
    },
    {
      "name": "ErrorResponse",
      "description": "M4 错误响应外壳。",
      "fields": [
        {
          "name": "error",
          "type": "string",
          "required": true,
          "description": "非空错误说明。"
        }
      ]
    }
  ],
  "public_api": [
    "src.m4.models.Reservation",
    "src.m4.models.AuthRequiredError",
    "src.m4.models.ForbiddenError",
    "src.m4.models.NotFoundError",
    "src.m4.models.ConflictError",
    "src.m4.service.get_my_reservations(student_id: str, data_dir: str = \"data\", now: str | None = None) -> list[dict]",
    "src.m4.service.get_reservation(student_id: str, reservation_id: str, data_dir: str = \"data\", now: str | None = None) -> dict",
    "src.m4.service.cancel_reservation(student_id: str, reservation_id: str, data_dir: str = \"data\", now: str | None = None) -> dict",
    "src.api.m4.handle_request(method: str, path: str, query: dict[str, list[str]] | None = None, body: dict | None = None, student_id: str | None = None, data_dir: str = \"data\", now: str | None = None) -> tuple[int, list[dict] | dict, dict[str, str]]"
  ],
  "design_notes": [
    "AC-M4-01 由 GET /api/reservations/mine -> src.m4.service.get_my_reservations 满足：先对 data/reservations.json 执行惰性释放检查，再过滤 studentId 等于当前登录学生的记录；成功返回 list[dict]，每个 dict 字段集合与 Reservation 实体完全一致；不包含他人预约 id；未登录由 handle_request 在 student_id 缺失时返回 401。",
    "AC-M4-02 由 GET /api/reservations/{param} -> src.m4.service.get_reservation 满足：判定顺序为未登录 401 -> 不存在 404 -> 非本人 403 -> 本人 200；成功返回可 JSON 化的 Reservation dict，包含 id/studentId/classroomId/date/start/end/status/code 全部字段。",
    "AC-M4-03 由 POST /api/reservations/{param}/cancel -> src.m4.service.cancel_reservation 满足：判定顺序为未登录 401 -> 不存在 404 -> 非本人 403 -> 惰性释放与状态判断 -> 开始时间判断 -> 成功 200；仅 status==reserved 且当前时间早于 start 的本人预约可取消；成功后写回 status=canceled 并返回更新后的完整 Reservation dict；重复取消、已签到、已释放、已开始均返回 409。",
    "取消后时段立即释放：M4 不删除预约记录，只将 status 置为 canceled；M3 冲突检测应以占用状态（reserved/checked_in）判断，因此 canceled 记录立即可被其他学生重新预约。M4 取消成功后原子写回 data/reservations.json。",
    "惰性释放约定：读取我的预约、读取单条预约、取消预约前，均对 data/reservations.json 中 status==reserved 且当前时间 >= 预约 start + 15 分钟的记录置为 released 并原子持久化；因此超时后 GET 单条预约可返回 status==released；超时后 cancel 无论是否先触发惰性释放都返回 409。该行为与 AC-M5-04 的 maintenance 顺序验证兼容：若测试要求统计实际释放数，应先调用 maintenance 接口，再调用 M4 读取接口。",
    "时间与数据目录注入：所有 service 函数均提供 data_dir: str = \"data\" 与 now: str | None = None，测试可注入临时数据目录与固定时间；now 接受 ISO 日期时间字符串（日期与时间以 T 或空格分隔），缺省使用系统当前时间。不得依赖工作区默认 data/ 或 monkeypatch.chdir。",
    "会话边界：M4 不创建或解析 sid Cookie；src.api.m4.handle_request 接收由集成层从 sid 会话解析出的 student_id，student_id 为 None 或空字符串时返回 401。独立测试可直接调用 service 函数并传入 student_id，无需启动应用服务。",
    "错误外壳统一为 {\"error\": \"非空错误说明\"}；成功响应不包装，mine 直接返回数组，详情与取消直接返回 Reservation 对象。错误状态码严格使用 401/403/404/409，不新增 400。数据写入使用模块级锁与临时文件 + os.replace 原子替换，避免 M4 内部读写竞争。"
  ]
}
```
