# 「M6 本地启动与运行入口」方案与接口设计

## 设计目标
给出「M6 本地启动与运行入口」的接口、数据结构与错误码约定

## 设计要求
写 docs/design-m6.md：接口表、字段表、异常分支

## 验收条款
- 启动后 data/students.json、data/classrooms.json、data/timetable.json、data/reservations.json 四个文件存在且为合法 JSON，种子数据符合约定。；验证：启动后检查四个文件存在，并用 JSON 解析器解析成功；按默认数组对象结构解析 students.json，断言含 studentId=2025001/name=张三 和 studentId=2025002/name=李四；解析 classrooms.json，断言含 A-101 至 A-110 共 10 间，A-101 的 capacity=50 且 multimedia=true，其余 capacity<=40；解析 timetable.json，断言含 classroomId=A-102、date=2030-05-21、start=10:00、end=12:00 的记录。

## 结构化设计结果
```json
{
  "artifact": "design-v1",
  "module": "M6 本地启动与运行入口",
  "endpoints": [
    {
      "id": "M6-HEALTH",
      "method": "GET",
      "path": "/api/health",
      "success_status": 200,
      "error_statuses": [],
      "request": {
        "path_params": [],
        "query": [],
        "body": null,
        "required": []
      },
      "response": {
        "model": "HealthResponse",
        "fields": [
          {
            "name": "status",
            "type": "string",
            "required": true,
            "description": "服务就绪时固定为 ok"
          }
        ]
      }
    }
  ],
  "entities": [
    {
      "name": "HealthResponse",
      "fields": [
        {
          "name": "status",
          "type": "string",
          "required": true,
          "description": "固定值 ok"
        }
      ],
      "exact_response": true,
      "description": "GET /api/health 的 JSON 响应体，键集合与实体字段集合完全一致"
    },
    {
      "name": "Student",
      "fields": [
        {
          "name": "studentId",
          "type": "string",
          "required": true,
          "description": "白名单学号，固定种子含 2025001、2025002"
        },
        {
          "name": "name",
          "type": "string",
          "required": true,
          "description": "学生姓名，固定种子含 张三、李四"
        }
      ],
      "data_file": "data/students.json",
      "description": "students.json 数组元素；白名单学生 2025001=张三、2025002=李四"
    },
    {
      "name": "Classroom",
      "fields": [
        {
          "name": "id",
          "type": "string",
          "required": true,
          "description": "教室编号，集合必须恰为 A-101 至 A-110"
        },
        {
          "name": "building",
          "type": "string",
          "required": true,
          "description": "楼栋，固定为 A"
        },
        {
          "name": "capacity",
          "type": "integer",
          "required": true,
          "description": "容量；A-101 为 50，其余不超过 40"
        },
        {
          "name": "multimedia",
          "type": "boolean",
          "required": true,
          "description": "是否有多媒体；A-101 为 true"
        }
      ],
      "data_file": "data/classrooms.json",
      "contains_required_response_fields": [
        "capacity",
        "id",
        "multimedia"
      ],
      "description": "classrooms.json 数组元素；满足固定教室编号集合与属性约束"
    },
    {
      "name": "TimetableEntry",
      "fields": [
        {
          "name": "classroomId",
          "type": "string",
          "required": true,
          "description": "教室编号，只能引用 A-101 至 A-110"
        },
        {
          "name": "date",
          "type": "string",
          "required": true,
          "description": "日期，格式 YYYY-MM-DD；固定种子含 2030-05-21"
        },
        {
          "name": "start",
          "type": "string",
          "required": true,
          "description": "开始时间，格式 HH:MM；固定种子含 10:00"
        },
        {
          "name": "end",
          "type": "string",
          "required": true,
          "description": "结束时间，格式 HH:MM；固定种子含 12:00"
        }
      ],
      "data_file": "data/timetable.json",
      "description": "timetable.json 数组元素；固定种子必须含 classroomId=A-102、date=2030-05-21、start=10:00、end=12:00"
    },
    {
      "name": "Reservation",
      "fields": [
        {
          "name": "id",
          "type": "string",
          "required": true,
          "description": "预约唯一标识"
        },
        {
          "name": "classroomId",
          "type": "string",
          "required": true,
          "description": "教室编号，只能引用 A-101 至 A-110"
        },
        {
          "name": "studentId",
          "type": "string",
          "required": true,
          "description": "预约学生学号"
        },
        {
          "name": "date",
          "type": "string",
          "required": true,
          "description": "预约日期，格式 YYYY-MM-DD"
        },
        {
          "name": "start",
          "type": "string",
          "required": true,
          "description": "开始时间，格式 HH:MM"
        },
        {
          "name": "end",
          "type": "string",
          "required": true,
          "description": "结束时间，格式 HH:MM"
        },
        {
          "name": "code",
          "type": "string",
          "required": true,
          "description": "6 位预约码"
        },
        {
          "name": "status",
          "type": "string",
          "required": true,
          "enum": [
            "reserved",
            "checked_in",
            "canceled",
            "released",
            "expired"
          ],
          "description": "仅允许冻结枚举值；本轮不产生 expired"
        }
      ],
      "data_file": "data/reservations.json",
      "description": "reservations.json 数组元素；初始文件为合法 JSON，可由启动服务保证存在"
    }
  ],
  "public_api": [
    "src.m6.models.HealthResponse",
    "src.m6.models.Student",
    "src.m6.models.Classroom",
    "src.m6.models.TimetableEntry",
    "src.m6.models.Reservation",
    "src.m6.service.ensure_data_files(data_dir: str, seed_dir: str | None = None) -> dict",
    "src.m6.service.validate_data_files(data_dir: str) -> dict",
    "src.m6.service.health_payload() -> dict",
    "src.api.m6.handle_request(method: str, path: str, data_dir: str | None = None, now: str | None = None) -> dict"
  ],
  "design_notes": [
    "对应启动与运行契约：唯一 Python 入口为 src.app:create_app，唯一启动命令为 python -m src.app，监听 localhost:18765；./start.sh 只应转发到该命令，不新增其他启动命令或 Python 入口。M6 不新增 /api/auth/login、/api/rooms 等规格外路由，只提供 GET /api/health 的公共负载与分发入口。",
    "对应验收条款“四个 JSON 数据文件存在且为合法 JSON”：src.m6.service.ensure_data_files(data_dir, seed_dir=None) 在启动时确保 data/students.json、data/classrooms.json、data/timetable.json、data/reservations.json 存在且可被 JSON 解析。data_dir 由调用方注入，测试使用临时目录验证；已存在文件保留不覆盖。返回 dict，键为 students、classrooms、timetable、reservations，值为对应文件路径字符串；这些键值均为可 JSON 化 dict 内容。",
    "对应验收条款“种子数据符合约定”：src.m6.service.validate_data_files(data_dir) 读取并校验四个文件。返回 dict：valid 为 bool；files 为数组，元素含 path、exists、json、error；errors 为字符串数组。校验 students 含 2025001=张三、2025002=李四；classrooms 恰含 A-101 至 A-110 共 10 间，building 为 A，A-101 的 capacity=50 且 multimedia=true，其余 capacity<=40；timetable 含 classroomId=A-102、date=2030-05-21、start=10:00、end=12:00；reservations 为合法 JSON。不得新增楼栋或教室编号。",
    "对应“health 可访问”：GET /api/health 无需会话，成功状态码 200，响应体为 {\"status\":\"ok\"}，与 HealthResponse 字段集合完全一致，无错误状态码。src.m6.service.health_payload() 返回该 dict；src.api.m6.handle_request(method, path, data_dir=None, now=None) 是 M6 唯一的 HTTP 分发入口，返回 dict：status_code 为整数，headers 为响应头 dict，body 为 JSON 化 dict。仅 GET /api/health 返回 status_code=200、body={\"status\":\"ok\"}；其他路径不作为 M6 已声明接口。",
    "错误处理约定：M6 的 /api/health 不产生错误。全局业务接口的参数错误、未授权、禁止、未找到、冲突分别使用冻结契约状态码 400、401、403、404、409，错误响应体为 JSON dict 且包含非空 error 字段；M6 不另造错误外壳，也不扩展任何业务路由。成功响应按各接口冻结响应字段返回。",
    "数据持久化与注入：所有 M6 数据行为通过带 data_dir 参数的 service 公开入口验证，测试不得依赖工作区默认 data/ 或 monkeypatch.chdir。启动集成时由 src.app 创建应用阶段调用 ensure_data_files(data_dir) 并注册 GET /api/health；M6 自身不创建 src.app 文件，不声明 src.app 的公开符号。",
    "验收对齐：启动后四文件存在且 JSON 解析成功由 ensure_data_files 与 validate_data_files 满足；固定学生、教室、课表断言由 validate_data_files 的校验规则或直接读取注入 data_dir 后的文件满足；/api/health 返回 200 由 handle_request 与 health_payload 满足；缺口：无。"
  ]
}
```
