# 「M2 空教室查询」方案与接口设计

## 设计目标
给出「M2 空教室查询」的接口、数据结构与错误码约定

## 设计要求
写 docs/design-m2.md：接口表、字段表、异常分支

## 验收条款
- GET /api/classrooms 缺少必填参数或参数非法时返回 400 且响应体包含 error 字段，不能返回空数组。；验证：登录后调用 GET /api/classrooms?building=A&date=2030-05-21&start=10:00（缺 end）断言 400 且 JSON 存在非空 error；调用 GET /api/classrooms?building=A&date=2030-05-21&start=12:00&end=10:00 断言 400 且 error 非空；调用 GET /api/classrooms?building=A&date=2030/05/21&start=10:00&end=12:00 断言 400 且 error 非空。
- GET /api/classrooms 查询 2030-05-21 10:00–12:00 返回 200，A-102 因排课被排除，A-105 因空闲被返回。；验证：登录后调用 GET /api/classrooms?building=A&date=2030-05-21&start=10:00&end=12:00；断言 200；断言响应为数组且元素含 id 字段；提取 id 集合，断言 "A-105" 在集合中且 "A-102" 不在集合中；断言集合中每个 id 以 "A-" 开头。
- GET /api/classrooms 的 minCapacity 和 multimedia 过滤返回 200 且只返回满足条件的教室。；验证：按默认种子数据（timetable.json 仅含 A-102 在 2030-05-21 10:00–12:00 一条排课；classrooms.json 含 A-101 至 A-110，A-101 capacity=50、multimedia=true，其余 capacity<=40），登录后调用 GET /api/classrooms?building=A&date=2030-05-22&start=10:00&end=12:00&minCapacity=45；断言 200 且响应为对象数组，元素含 id、capacity、multimedia 字段，返回 id 集合为 ["A-101"]。再调用 GET /api/classrooms?building=A&date=2030-05-22&start=10:00&end=12:00&multimedia=true；断言 200 且返回集合中每个元素的 multimedia 字段为 true，且 "A-101" 在集合中。
- GET /api/classrooms 查询时段超出 08:00–22:00 或起止时间非整点时返回 400。；验证：登录后调用 GET /api/classrooms?building=A&date=2030-05-21&start=07:00&end=09:00 断言 400；调用 GET /api/classrooms?building=A&date=2030-05-21&start=10:30&end=11:30 断言 400；调用 GET /api/classrooms?building=A&date=2030-05-21&start=21:00&end=23:00 断言 400。
- M2 模块的公开接口在独立测试中可完成核心行为（不启动应用服务）

## 结构化设计结果
```json
{
  "artifact": "design-v1",
  "endpoints": [
    {
      "id": "GET /api/classrooms",
      "method": "GET",
      "path": "/api/classrooms",
      "success_status": 200,
      "error_statuses": [
        400,
        401
      ],
      "request": {
        "query": {
          "building": {
            "type": "string",
            "required": true,
            "description": "楼栋标识，非空字符串；固定种子数据中教室楼栋为 A。"
          },
          "date": {
            "type": "string",
            "required": true,
            "format": "YYYY-MM-DD",
            "description": "查询日期，必须严格为 YYYY-MM-DD 格式；例如验收固定日期 2030-05-21。"
          },
          "start": {
            "type": "string",
            "required": true,
            "format": "HH:MM",
            "description": "查询开始时间，必须为整点且位于 08:00–22:00 范围内。"
          },
          "end": {
            "type": "string",
            "required": true,
            "format": "HH:MM",
            "description": "查询结束时间，必须为整点且位于 08:00–22:00 范围内，并且 start < end。"
          },
          "minCapacity": {
            "type": "integer",
            "required": false,
            "description": "可选最小容量过滤条件；必须是整数且不小于 0。"
          },
          "multimedia": {
            "type": "boolean",
            "required": false,
            "description": "可选多媒体条件过滤；仅接受 true 或 false。"
          }
        }
      },
      "response": {
        "200": {
          "type": "array",
          "items": "Classroom",
          "description": "空闲教室数组；每个元素字段集合恰为 id、capacity、multimedia。"
        },
        "400": {
          "type": "object",
          "fields": {
            "error": "string"
          },
          "description": "缺少必填参数或参数非法时返回，error 必须非空，不得返回空数组。"
        },
        "401": {
          "type": "object",
          "fields": {
            "error": "string"
          },
          "description": "未登录或会话无效时返回，error 必须非空。"
        }
      }
    }
  ],
  "entities": [
    {
      "name": "Classroom",
      "fields": {
        "id": "string",
        "capacity": "integer",
        "multimedia": "boolean"
      },
      "required": [
        "id",
        "capacity",
        "multimedia"
      ],
      "description": "GET /api/classrooms 成功响应数组元素的精确字段集合，字段集合恰为 {id, capacity, multimedia}。"
    }
  ],
  "public_api": [
    "src.m2.models.Classroom",
    "src.m2.models.ClassroomsQueryError",
    "src.m2.service.list_classrooms(building: str, date: str, start: str, end: str, min_capacity: int | None = None, multimedia: bool | None = None, data_dir: str | None = None, now: str | None = None) -> list[dict[str, object]]",
    "src.m2.service.query_classrooms(query: dict[str, str], data_dir: str | None = None, now: str | None = None) -> list[dict[str, object]]",
    "src.api.m2.handle_request(method: str, path: str, query: dict[str, str] | None = None, session: dict[str, object] | None = None, data_dir: str | None = None, now: str | None = None) -> tuple[int, list[dict[str, object]] | dict[str, object]]"
  ],
  "design_notes": [
    "AC-M2-01（缺少必填参数或参数非法返回 400 且响应含非空 error）：GET /api/classrooms 的 building、date、start、end 为必填；缺失 end、start>=end、date 非 YYYY-MM-DD、时间非整点、时间超出 08:00–22:00、minCapacity 非整数或 multimedia 非布尔值时，service 抛出 ClassroomsQueryError，src.api.m2.handle_request 捕获后返回 (400, {\"error\": \"非空错误说明\"})，不得返回空数组。",
    "验收条款：2030-05-21 10:00–12:00 查询应排除 A-102 并返回 A-105。list_classrooms/query_classrooms 读取 classrooms.json、timetable.json、reservations.json，按 building 过滤，并排除同一日期与查询区间重叠的排课教室，以及 status 为 reserved 或 checked_in 且同一日期区间重叠的预约教室；排课固定记录 classroomId=A-102,date=2030-05-21,start=10:00,end=12:00，因此 A-102 被排除，A-105 在没有冲突时返回。",
    "验收条款：minCapacity 与 multimedia 过滤返回 200 且只返回满足条件的教室。查询先应用建筑、排课/预约占用过滤，再应用 minCapacity<=capacity 与多媒体精确匹配；固定种子中 A-101 capacity=50 且 multimedia=true，其余教室 capacity<=40，因此 2030-05-22 10:00–12:00 查询 minCapacity=45 返回的 id 集合为 [\"A-101\"]，multimedia=true 返回元素均满足 multimedia 为 true 且包含 A-101。",
    "验收条款：时段超出 08:00–22:00 或起止时间非整点返回 400。时间解析要求 HH:MM 且分钟部分为 00，08:00<=start<end<=22:00；07:00–09:00、10:30–11:30、21:00–23:00 均由参数校验返回 400，且响应体包含非空 error。",
    "验收条款：M2 公开接口可在独立测试中完成核心行为。list_classrooms 与 query_classrooms 均接受 data_dir 参数读取临时数据目录，接受 now 作为统一时钟注入参数；当前查询按请求 date/start/end 与数据记录比较，不依赖运行机器真实日期。独立测试应传入 data_dir，不依赖工作区默认 data/。",
    "公开导出与返回结构：src.m2.models.Classroom 定义实体字段 id、capacity、multimedia；list_classrooms 和 query_classrooms 成功时返回可 JSON 化的 list[dict]，每个 dict 的键集合恰为 id、capacity、multimedia，与实体和 200 响应模型一致，不返回 Classroom 模型实例。ClassroomsQueryError 提供非空 error: str 属性，用于 400 参数错误。",
    "HTTP 分发约定：src.api.m2.handle_request 是 M2 的唯一最终分发入口，只处理 GET /api/classrooms。它接收已解析的 query、可选 session、data_dir、now；session 为空或不含 studentId 时返回 (401, {\"error\": \"unauthorized\"})，否则调用 query_classrooms 并在 ClassroomsQueryError 时返回 (400, {\"error\": exc.error})。真实 HTTP 的 sid Cookie 解析和会话校验由上层 app/M1 完成并传入 session；本模块不另造会话头或鉴权入口。",
    "数据状态变化：M2 是只读查询模块，不修改 data/classrooms.json、data/timetable.json、data/reservations.json 或任何业务状态；仅排除占用记录。取消或释放后的预约不计入占用，因此取消后时段立即重新可查。",
    "缺口说明：本模块不实现 /api/session 的 Cookie 登录、不实现预约创建/取消/签到/自动释放，也不实现 /api/health；这些由对应模块和 src.app 统一入口完成。M2 仅保证 GET /api/classrooms 的 200、400、401 分支与公开查询函数。"
  ]
}
```
