# 「M3 预约与冲突检测」方案与接口设计

## 设计目标
给出「M3 预约与冲突检测」的接口、数据结构与错误码约定

## 设计要求
写 docs/design-m3.md：接口表、字段表、异常分支

## 验收条款
- 合法预约调用 POST /api/reservations 成功返回 201，并生成包含固定字段、status=reserved、code 为 6 位数字字符串的预约记录。；验证：以 2025001 登录，在时间基准 T=2030-05-20 09:50:00 下调用 POST /api/reservations，body={"classroomId":"A-105","date":"2030-05-21","start":"10:00","end":"12:00","purpose":"小组讨论","headcount":5,"contact":"13800000000"}；断言 201；解析响应，断言 id、studentId、classroomId、date、start、end、purpose、headcount、contact、code、status 字段均存在；断言 studentId=="2025001"、status=="reserved"、code 匹配 ^[0-9]{6}$。
- POST /api/reservations 对教室不存在、人数越界、purpose 空白、contact 非 11 位数字、日期早于当天、非整点或 start>=end 返回 400。；验证：以 2025001 登录，在 T=2030-05-20 09:50:00 下依次调用 POST /api/reservations，基准合法 body 为 {"classroomId":"A-105","date":"2030-05-21","start":"10:00","end":"12:00","purpose":"小组讨论","headcount":5,"contact":"13800000000"}，每次仅替换一个非法字段：classroomId="A-999"（教室不存在，按 Q4 默认返回 400）；headcount=0；headcount=51（人数合法范围 1–50）；purpose=" "（空白）；contact="1380000000"（非 11 位数字）；date="2030-05-19"（早于当天）；start="10:30"（非整点）；start="12:00",end="10:00"（start>=end）；断言每次 HTTP 状态码均为 400。
- POST /api/reservations 对同一教室同一日期半开区间重叠返回 409，相邻时段不冲突返回 201。；验证：以 2025001 登录并创建 A-105 在 2030-05-21 10:00–11:00 的预约，断言 201；再以 2025002 登录调用 POST /api/reservations，body 为同教室同日 10:00–11:00，断言 409；随后调用 POST /api/reservations，body 为同教室同日 11:00–12:00，断言 201。
- POST /api/reservations 并发提交同一教室同一时段时最多一个返回 201，其余返回 409。；验证：以 2025001 登录取得 sid Cookie，复制该 Cookie 并发 10 个 POST /api/reservations，10 个 body 均为 classroomId="A-105"、date="2030-05-21"、start="10:00"、end="11:00" 且其余字段合法；等待全部响应后统计状态码，断言 201 数量==1、409 数量==9、其他状态码数量==0。
- POST /api/reservations 预约与 data/timetable.json 已排课重叠时返回 409（按 Q2 默认选项：校验排课冲突，冲突返回 409；教室不存在按 Q4 默认选项返回 400，与 AC-3.2 一致）。；验证：以 2025001 登录，在 T=2030-05-20 09:50:00 下调用 POST /api/reservations，body={"classroomId":"A-102","date":"2030-05-21","start":"10:00","end":"11:00","purpose":"讨论","headcount":5,"contact":"13800000000"}；断言 HTTP 409。
- M3 模块的公开接口在独立测试中可完成核心行为（不启动应用服务）

## 结构化设计结果
```json
{
  "artifact": "design-v1",
  "module": "M3 预约与冲突检测",
  "version": "1.0",
  "endpoints": [
    {
      "id": "m3.create_reservation",
      "method": "POST",
      "path": "/api/reservations",
      "success_status": 201,
      "error_statuses": [
        400,
        401,
        409
      ],
      "request": {
        "content_type": "application/json",
        "required": true,
        "body": {
          "classroomId": {
            "type": "string",
            "required": true,
            "description": "教室编号，必须存在于 data/classrooms.json；不存在返回 400"
          },
          "date": {
            "type": "string",
            "required": true,
            "format": "YYYY-MM-DD",
            "description": "预约日期；早于 now 对应当天返回 400"
          },
          "start": {
            "type": "string",
            "required": true,
            "format": "HH:MM",
            "description": "开始时间；必须为整点且满足 start < end"
          },
          "end": {
            "type": "string",
            "required": true,
            "format": "HH:MM",
            "description": "结束时间；必须为整点且满足 start < end"
          },
          "purpose": {
            "type": "string",
            "required": true,
            "description": "预约用途；去除空白后不得为空"
          },
          "headcount": {
            "type": "integer",
            "required": true,
            "minimum": 1,
            "maximum": 50,
            "description": "人数，必须为 1 到 50 的整数"
          },
          "contact": {
            "type": "string",
            "required": true,
            "pattern": "^[0-9]{11}$",
            "description": "联系电话，必须为 11 位数字字符串"
          }
        }
      },
      "response": {
        "201": {
          "description": "预约创建成功；返回完整预约记录，status 固定为 reserved，code 为 6 位数字字符串",
          "schema": "Reservation",
          "fields": [
            "id",
            "studentId",
            "classroomId",
            "date",
            "start",
            "end",
            "purpose",
            "headcount",
            "contact",
            "code",
            "status"
          ]
        },
        "400": {
          "description": "请求体字段缺失、类型错误、格式非法、教室不存在、人数越界、purpose 空白、contact 非 11 位数字、日期早于当天、非整点或 start >= end",
          "schema": "ErrorResponse",
          "fields": {
            "error": "非空错误说明字符串"
          }
        },
        "401": {
          "description": "未登录、session 缺失或 session 中缺少 studentId",
          "schema": "ErrorResponse",
          "fields": {
            "error": "非空错误说明字符串"
          }
        },
        "409": {
          "description": "目标教室同一日期与已有有效预约或 data/timetable.json 排课发生半开区间重叠",
          "schema": "ErrorResponse",
          "fields": {
            "error": "非空错误说明字符串"
          }
        }
      }
    }
  ],
  "entities": [
    {
      "name": "Reservation",
      "description": "预约记录，持久化于 data/reservations.json，也是 POST /api/reservations 成功响应的对象结构。M3 创建时 status 固定为 reserved。",
      "fields": {
        "id": {
          "type": "string",
          "required": true,
          "description": "唯一预约 ID"
        },
        "studentId": {
          "type": "string",
          "required": true,
          "description": "预约学生学号，来自已认证会话"
        },
        "classroomId": {
          "type": "string",
          "required": true,
          "description": "教室编号，必须属于固定教室集合"
        },
        "date": {
          "type": "string",
          "required": true,
          "format": "YYYY-MM-DD"
        },
        "start": {
          "type": "string",
          "required": true,
          "format": "HH:MM",
          "description": "整点开始时间"
        },
        "end": {
          "type": "string",
          "required": true,
          "format": "HH:MM",
          "description": "整点结束时间"
        },
        "purpose": {
          "type": "string",
          "required": true,
          "description": "非空预约用途"
        },
        "headcount": {
          "type": "integer",
          "required": true,
          "minimum": 1,
          "maximum": 50
        },
        "contact": {
          "type": "string",
          "required": true,
          "pattern": "^[0-9]{11}$"
        },
        "code": {
          "type": "string",
          "required": true,
          "pattern": "^[0-9]{6}$",
          "description": "6 位数字字符串预约码"
        },
        "status": {
          "type": "string",
          "required": true,
          "enum": [
            "reserved",
            "checked_in",
            "canceled",
            "released",
            "expired"
          ],
          "description": "业务状态枚举；M3 创建时写入 reserved"
        }
      }
    },
    {
      "name": "ReservationCreateRequest",
      "description": "POST /api/reservations 请求体结构。studentId 不在此对象中，由会话提供。",
      "fields": {
        "classroomId": {
          "type": "string",
          "required": true
        },
        "date": {
          "type": "string",
          "required": true,
          "format": "YYYY-MM-DD"
        },
        "start": {
          "type": "string",
          "required": true,
          "format": "HH:MM"
        },
        "end": {
          "type": "string",
          "required": true,
          "format": "HH:MM"
        },
        "purpose": {
          "type": "string",
          "required": true
        },
        "headcount": {
          "type": "integer",
          "required": true,
          "minimum": 1,
          "maximum": 50
        },
        "contact": {
          "type": "string",
          "required": true,
          "pattern": "^[0-9]{11}$"
        }
      }
    },
    {
      "name": "ErrorResponse",
      "description": "M3 错误响应外壳，400/401/409 均返回顶层 error 字段。",
      "fields": {
        "error": {
          "type": "string",
          "required": true,
          "description": "非空错误说明"
        }
      }
    },
    {
      "name": "Classroom",
      "description": "data/classrooms.json 中的教室记录，M3 用于校验 classroomId 是否存在。",
      "fields": {
        "id": {
          "type": "string",
          "required": true
        },
        "building": {
          "type": "string",
          "required": true
        },
        "capacity": {
          "type": "integer",
          "required": true
        },
        "multimedia": {
          "type": "boolean",
          "required": true
        }
      }
    },
    {
      "name": "TimetableEntry",
      "description": "data/timetable.json 中的排课记录，M3 用于检测排课冲突。",
      "fields": {
        "classroomId": {
          "type": "string",
          "required": true
        },
        "date": {
          "type": "string",
          "required": true,
          "format": "YYYY-MM-DD"
        },
        "start": {
          "type": "string",
          "required": true,
          "format": "HH:MM"
        },
        "end": {
          "type": "string",
          "required": true,
          "format": "HH:MM"
        }
      }
    },
    {
      "name": "ClassroomSummary",
      "description": "用于对齐冻结契约中的 /api/classrooms 响应模型字段集合 {capacity,id,multimedia}；该实体不作为 M3 写操作返回对象。",
      "fields": {
        "id": {
          "type": "string",
          "required": true
        },
        "capacity": {
          "type": "integer",
          "required": true
        },
        "multimedia": {
          "type": "boolean",
          "required": true
        }
      }
    }
  ],
  "public_api": [
    "src.m3.service.create_reservation(student_id: str, payload: dict, *, data_dir: str | None = None, now: datetime | None = None) -> dict",
    "src.m3.service.validate_reservation_payload(payload: dict, *, now: datetime | None = None) -> dict",
    "src.m3.service.find_conflict(classroom_id: str, date: str, start: str, end: str, *, data_dir: str | None = None) -> dict | None",
    "src.m3.service.load_reservations(data_dir: str | None = None) -> list[dict]",
    "src.m3.service.load_classrooms(data_dir: str | None = None) -> list[dict]",
    "src.m3.service.load_timetable(data_dir: str | None = None) -> list[dict]",
    "src.api.m3.handle_request(method: str, path: str, body: dict | None = None, *, data_dir: str | None = None, now: datetime | None = None, session: dict | None = None) -> tuple[int, dict]",
    "src.m3.models.ReservationValidationError",
    "src.m3.models.ReservationConflictError"
  ],
  "design_notes": [
    "AC-M3-01（合法预约 201 与固定字段）：src.api.m3.handle_request 处理 POST /api/reservations，先检查 session.studentId，再调用 src.m3.service.create_reservation(student_id, body, data_dir=data_dir, now=now)。成功返回 (201, 预约 dict)，dict 字段严格为 id、studentId、classroomId、date、start、end、purpose、headcount、contact、code、status；studentId 取会话值，status 固定为 reserved，code 由 6 位数字随机字符串生成。",
    "AC-M3-01（持久化）：create_reservation 在模块级临界区内读取 data/reservations.json，追加新预约后先写同目录临时文件再 os.replace 替换目标文件；返回的 dict 与持久化记录一致，id 为唯一非空字符串。",
    "AC-M3-02（参数非法 400）：validate_reservation_payload 校验必填字段、classroomId 非空、date 格式 YYYY-MM-DD 且不早于 now.date()、start/end 格式 HH:MM 且分钟必须为 00、start < end、purpose.strip() 非空、headcount 为 1–50 的整数且排除 bool、contact 匹配 ^[0-9]{11}$；任一失败抛出 ReservationValidationError。create_reservation 进一步校验 classroomId 存在于 data/classrooms.json，不存在同样抛出 ReservationValidationError；handle_request 捕获后返回 (400, {\"error\": ...})。",
    "AC-M3-03（冲突 409 与相邻可预约）：find_conflict 对同一 classroomId、同一 date 使用半开区间重叠判断 start < other.end and other.start < end；已有预约仅 status 为 reserved 或 checked_in 视为占用，canceled/released/expired 不占用；同时检查 data/timetable.json 的排课记录，排课任何状态均按时间占用处理。存在任一类重叠返回冲突描述 dict，否则返回 None；create_reservation 捕获到冲突抛出 ReservationConflictError，handle_request 返回 (409, {\"error\": ...})。相邻时段如 10:00–11:00 与 11:00–12:00 不重叠，返回 201。",
    "AC-M3-04（并发原子性）：create_reservation 使用模块级 threading.Lock 保护“读取 reservations.json → 检查预约冲突与排课冲突 → 追加记录 → 原子写回”完整临界区。并发 10 个相同教室同日同段的 POST 中，仅首个进入临界区的请求返回 201，其余在锁内看到已写入记录后返回 409。",
    "AC-M3-05（排课冲突）：find_conflict 读取 data/timetable.json，按 classroomId、date、start、end 半开区间与请求时段比较；固定课表 A-102 / D+1 / 10:00–12:00 会与请求 10:00–11:00 重叠，因此 POST /api/reservations 返回 409。",
    "AC-M1-03（未登录 401）：src.api.m3.handle_request 在参数校验前检查 session；session 为 None 或缺少非空 studentId 时直接返回 (401, {\"error\": \"unauthorized\"})，不读取或写入 reservations.json。",
    "测试注入约定：handle_request 与 service 层均提供可选 data_dir 与 now 参数；独立测试应传入临时数据目录和固定时间基准，不得依赖工作区默认 data/ 或 monkeypatch.chdir。service 层在 data_dir 为 None 时默认使用相对路径 data/，now 为 None 时使用当前时间。",
    "public_api 返回类型一致性：create_reservation 返回与 Reservation 字段一致的 JSON 化 dict，不返回模型实例；validate_reservation_payload 返回规范化后的请求 dict；find_conflict 返回 {\"source\": \"reservation\"|\"timetable\", \"record\": 对应记录 dict} 或 None；load_* 返回 list[dict]；handle_request 返回 (HTTP 状态码 int, 响应体 dict) 二元组。",
    "路由范围：handle_request 仅实现 POST /api/reservations 的 M3 分发；其他方法或路径返回 (404, {\"error\": \"not found\"}) 作为模块桶兜底，不属于 POST /api/reservations 的冻结错误契约。M3 不实现 /api/session、/api/classrooms、/api/reservations/mine、取消、签到或释放接口。"
  ]
}
```
