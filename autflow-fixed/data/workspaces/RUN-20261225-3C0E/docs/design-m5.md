# 「M5 到场签到与自动释放」方案与接口设计

## 设计目标
给出「M5 到场签到与自动释放」的接口、数据结构与错误码约定

## 设计要求
写 docs/design-m5.md：接口表、字段表、异常分支

## 验收条款
- 窗口内使用正确预约码调用 POST /api/reservations/{id}/checkin 返回 200，status 变为 checked_in。；验证：在 T=2030-05-20 09:50:00 下以 2025001 创建 2030-05-20 10:00–11:00 的 A-105 预约得到 id=R 和 code=C；调用 POST /api/reservations/R/checkin，body={"code":C}；断言 200 且响应 status=="checked_in"；再调用 GET /api/reservations/R 断言 status=="checked_in"。
- POST /api/reservations/{id}/checkin 按固定顺序校验：未登录 401 → 不存在 404 → 非本人 403 → 非 reserved 409 → 预约码错误 400 → 不在窗口 409；预约码错误先于时间窗口错误。；验证：准备 10:00–11:00 预约 R（code=C）。不携带 Cookie 调用 POST /api/reservations/NO_SUCH_ID/checkin，body={"code":"000000"} 断言 401；以 2025001 调用 POST /api/reservations/NO_SUCH_ID/checkin 断言 404；以 2025002 调用 POST /api/reservations/R/checkin，body 使用与 C 不同的 6 位码，断言 403；取消 R 后以 2025001 调用 POST /api/reservations/R/checkin，body 使用错误码，断言 409；在 T=09:30 创建 10:00 预约 R2，将时间设为 09:40，以 2025001 调用 POST /api/reservations/R2/checkin，body 使用错误码，断言 400；再以正确 code 调用同一路径断言 409；在 T=09:30 创建 10:00 预约 R3，将时间设为 09:45:00，以正确 code 调用 POST /api/reservations/R3/checkin 断言 200。
- reserved 预约在开始后 15 分钟仍未签到时自动变为 released，惰性检查无需人工触发；释放后 POST /api/reservations/{id}/checkin 返回 409。；验证：在 T=09:50 以 2025001 创建 10:00–11:00 预约 R；将服务时间推进到 10:16:00（重启服务并设置 APP_NOW=2030-05-20T10:16:00）；不调用维护接口，直接调用 GET /api/reservations/R（触发每次请求前惰性检查，惰性检查覆盖所有受保护接口的请求入口）；断言 200 且 status=="released"；随后调用 POST /api/reservations/R/checkin，body={"code":C}，断言 409。
- 本轮所有流程不产生 status=expired。；验证：执行签到、取消、自动释放流程后，读取 data/reservations.json 并通过 GET /api/reservations/mine 汇总记录；断言每条记录的 status 属于 {reserved, checked_in, canceled, released}，且不存在 status=="expired"。
- M5 模块的公开接口在独立测试中可完成核心行为（不启动应用服务）

## 结构化设计结果
```json
{
  "artifact": "design-v1",
  "module": "M5 到场签到与自动释放",
  "files": [
    "src/m5/service.py",
    "src/m5/models.py",
    "src/api/m5.py"
  ],
  "endpoints": [
    {
      "id": "reservation_checkin",
      "method": "POST",
      "path": "/api/reservations/{id}/checkin",
      "success_status": 200,
      "error_statuses": [
        400,
        401,
        403,
        404,
        409
      ],
      "request": {
        "auth": {
          "type": "session_cookie",
          "cookieName": "sid",
          "required": true,
          "note": "sid Cookie 由 app 层解析为已认证学生身份，并以 student_id 参数传入 src.api.m5.handle_request；student_id 为 None 即视作未登录"
        },
        "path_params": {
          "id": {
            "type": "string",
            "required": true,
            "description": "预约 id（如 R）；不限制格式，查不到即 404"
          }
        },
        "query_params": {},
        "body": {
          "code": {
            "type": "string",
            "required": true,
            "description": "6 位数字预约码；缺失、非字符串、非 6 位数字或与记录 code 不一致均为 400（该判断排在 401/404/403/非 reserved 409 之后）"
          }
        }
      },
      "response": {
        "success": {
          "status": 200,
          "description": "返回签到后的完整预约记录 JSON，其中 status 为 checked_in；键集合与 entities 中 Reservation 完全一致",
          "model": "dict（键集合与 entities.Reservation 完全一致：id、studentId、classroomId、date、start、end、status、code、createdAt）"
        },
        "errors": [
          {
            "status": 401,
            "body": {
              "error": "unauthorized"
            },
            "trigger": "未登录（student_id 为 None 或空字符串）；此分支不触发任何数据写入"
          },
          {
            "status": 404,
            "body": {
              "error": "reservation not found"
            },
            "trigger": "data/reservations.json 中不存在该 id 的记录"
          },
          {
            "status": 403,
            "body": {
              "error": "forbidden"
            },
            "trigger": "记录 studentId 与当前已登录 student_id 不一致"
          },
          {
            "status": 409,
            "body": {
              "error": "reservation not reserved"
            },
            "trigger": "记录 status 不等于 reserved（canceled/checked_in/released，含本请求入口惰性释放后的记录）"
          },
          {
            "status": 400,
            "body": {
              "error": "invalid code"
            },
            "trigger": "body 缺少 code，或 code 非字符串、非 6 位数字、与记录 code 不一致"
          },
          {
            "status": 409,
            "body": {
              "error": "not in checkin window"
            },
            "trigger": "当前时间不在 [预约开始时刻 - 15 分钟, 预约开始时刻 + 15 分钟) 内"
          }
        ],
        "error_precedence": [
          "401",
          "404",
          "403",
          "409(reservation not reserved)",
          "400(invalid code)",
          "409(not in checkin window)"
        ]
      }
    },
    {
      "id": "maintenance_release_expired",
      "method": "POST",
      "path": "/api/maintenance/release-expired",
      "success_status": 200,
      "error_statuses": [],
      "request": {
        "auth": {
          "type": "none",
          "required": false,
          "note": "仅监听 localhost，无鉴权、无频率限制、无需 Cookie"
        },
        "path_params": {},
        "query_params": {},
        "body": {}
      },
      "response": {
        "success": {
          "status": 200,
          "description": "released 为本次调用实际将 status 由 reserved 变为 released 的记录数（不包含此前已被惰性释放的记录）；幂等，重复调用返回 released=0",
          "model": "dict（键集合与 entities.ReleaseExpiredResponse 完全一致：released）"
        },
        "errors": []
      }
    }
  ],
  "entities": [
    {
      "name": "Reservation",
      "kind": "持久化记录（data/reservations.json 元素）与签到 200 响应体",
      "description": "预约记录。M3 创建，M4 查询/取消，M5 只做 status 由 reserved 到 checked_in 或 released 的迁移，不新增或删除字段。",
      "fields": [
        {
          "name": "id",
          "type": "string",
          "required": true,
          "description": "预约 id（如 R）"
        },
        {
          "name": "studentId",
          "type": "string",
          "required": true,
          "description": "预约学生学号，如 2025001"
        },
        {
          "name": "classroomId",
          "type": "string",
          "required": true,
          "description": "教室编号，如 A-105"
        },
        {
          "name": "date",
          "type": "string",
          "required": true,
          "description": "预约日期 YYYY-MM-DD"
        },
        {
          "name": "start",
          "type": "string",
          "required": true,
          "description": "开始时间 HH:MM 或 HH:MM:SS"
        },
        {
          "name": "end",
          "type": "string",
          "required": true,
          "description": "结束时间 HH:MM 或 HH:MM:SS"
        },
        {
          "name": "status",
          "type": "string",
          "required": true,
          "description": "只允许 reserved、checked_in、canceled、released、expired；本模块仅产生 checked_in 与 released，永不写入 expired"
        },
        {
          "name": "code",
          "type": "string",
          "required": true,
          "description": "6 位数字预约码"
        },
        {
          "name": "createdAt",
          "type": "string",
          "required": false,
          "description": "创建时间 ISO 8601 字符串，由 M3 写入；M5 只读透传，不修改、不补写"
        }
      ]
    },
    {
      "name": "ReleaseExpiredResponse",
      "kind": "POST /api/maintenance/release-expired 的 200 响应体",
      "description": "自动释放统计结果。",
      "fields": [
        {
          "name": "released",
          "type": "integer",
          "required": true,
          "description": "本次调用实际由 reserved 变为 released 的记录数，>=0"
        }
      ]
    },
    {
      "name": "ErrorResponse",
      "kind": "所有 4xx 响应体外壳",
      "description": "统一错误响应外壳，只有 error 一个键，值非空字符串；与冻结契约一致，不另造包装。",
      "fields": [
        {
          "name": "error",
          "type": "string",
          "required": true,
          "description": "非空错误标识，如 unauthorized、forbidden、reservation not found、reservation not reserved、invalid code、not in checkin window"
        }
      ]
    },
    {
      "name": "ClassroomSummary",
      "kind": "跨模块只读契约实体（由 M2 实现 /api/classrooms 路由）",
      "description": "对应冻结响应模型必须包含的字段集合 {capacity,id,multimedia}，本模块不提供 /api/classrooms 路由、不读写教室数据，仅用于实体对齐以避免与冻结契约冲突。",
      "fields": [
        {
          "name": "id",
          "type": "string",
          "required": true,
          "description": "教室编号，如 A-101"
        },
        {
          "name": "capacity",
          "type": "integer",
          "required": true,
          "description": "教室容量"
        },
        {
          "name": "multimedia",
          "type": "boolean",
          "required": true,
          "description": "是否多媒体教室"
        }
      ]
    }
  ],
  "public_api": [
    "src.m5.models.Reservation",
    "src.m5.service.checkin_reservation(reservation_id: str, code: str | None, student_id: str | None, data_dir: str | None = None, now: datetime | str | None = None) -> tuple[int, dict]",
    "src.m5.service.release_expired(data_dir: str | None = None, now: datetime | str | None = None) -> dict",
    "src.m5.service.lazy_release_expired(data_dir: str | None = None, now: datetime | str | None = None) -> int",
    "src.m5.service.find_reservation(reservation_id: str, data_dir: str | None = None) -> dict | None",
    "src.api.m5.handle_request(method: str, path: str, body: dict | None = None, student_id: str | None = None, data_dir: str | None = None, now: datetime | str | None = None) -> tuple[int, dict]"
  ],
  "design_notes": [
    "AC-M5-01（窗口内正确码签到 200 且 status=checked_in）：src.m5.service.checkin_reservation 按固定顺序校验通过后，把目标记录 status 由 reserved 改为 checked_in 并原子写回 <data_dir>/reservations.json，返回 (200, 记录 dict)，dict 键集合与实体 Reservation 完全一致；随后 GET /api/reservations/{id}（M4）读同一文件即可看到 checked_in。src.api.m5.handle_request 对 POST /api/reservations/{id}/checkin 直接返回该 (status, payload)。",
    "AC-M5-02（固定校验顺序 401→404→403→409(非 reserved)→400(码错)→409(不在窗口)）：checkin_reservation 先判 student_id 为空/None 返回 (401, {error: unauthorized})；再按 id 查记录，查不到返回 (404, {error: reservation not found})；再比对 studentId 返回 (403, {error: forbidden})；再判 status != reserved 返回 (409, {error: reservation not reserved})；再校验 code（缺失/null/非字符串/非 6 位数字/不等于记录 code）返回 (400, {error: invalid code})；最后才判窗口，不在窗口返回 (409, {error: not in checkin window})。因此已取消记录用错误码签到得 409，提前 20 分钟用错误码得 400、用正确码得 409，提前 15 分钟整用正确码得 200。",
    "签到窗口与释放阈值：预约开始时刻 = 预约 date 与 start 合成的本地 datetime（start 兼容 HH:MM 与 HH:MM:SS）；签到窗口为 [开始时刻 - 15 分钟, 开始时刻 + 15 分钟)，左闭右开；自动释放阈值为 开始时刻 + 15 分钟（now >= 阈值且 status==reserved 即置 released）。常量 15 分钟定义在 src/m5/models.py，不随配置变化。",
    "AC-M5-03（超时未签到自动释放为 released，惰性检查无需人工触发，释放后签到 409）：checkin_reservation 在通过 401 判定后、进入 404/403/409/400 判定之前，先调用内部同一释放逻辑，把所有满足 now >= 开始时刻 + 15 分钟且 status==reserved 的记录改为 released 并写盘，然后再读取目标记录继续校验；因此时间推进到 10:16 后直接调用签到（正确码）会先被惰性释放，再因 status!=reserved 返回 409。",
    "AC-M5-04（POST /api/maintenance/release-expired）：src.api.m5.handle_request 匹配 POST /api/maintenance/release-expired 时调用 src.m5.service.release_expired，后者读取 <data_dir>/reservations.json，仅统计本次由 reserved 变为 released 的记录数并写回，返回 dict {released: int}；不要求会话，重复调用返回 {released: 0}（幂等），此前已被惰性释放的记录不计入 released。",
    "惰性检查覆盖所有受保护接口请求入口：src.m5.service.lazy_release_expired(data_dir, now) 执行同一释放逻辑并返回释放条数（不改变返回结构、不写 expired）；app 层（src.app）在 /api/reservations/{id}、/api/reservations/mine、/api/reservations/{id}/cancel、/api/reservations/{id}/checkin 等受保护请求入口先调用它，即可满足 AC-M5-03 验证中「直接 GET /api/reservations/R 断言 status==released」。该函数与 release_expired 共用同一内部实现，不产生额外路由。",
    "AC-M5-05（status 枚举、不产生 expired）：本模块只写 checked_in 与 released 两个状态值，从不写 expired，也不新增/删除记录；reservations.json 中其余字段（id、studentId、classroomId、date、start、end、code、createdAt）原样保留，未含 createdAt 的记录不补写。",
    "持久化、并发与错误处理：数据文件固定为 <data_dir>/reservations.json（data_dir 默认取环境变量 DATA_DIR，否则为工作区 data/）；读取容错（文件不存在视为空列表），写入用同目录临时文件 + os.replace 原子替换，UTF-8、ensure_ascii=False；进程内用 threading.Lock 串行化读-改-写，防止并发签到/释放互相覆盖。所有错误响应体形如 {error: 非空字符串}，不新增包装键。",
    "时间与测试可注入性：service 函数与 handle_request 的 now 参数接受 datetime 或 ISO 8601 字符串（如 2030-05-20T10:16:00），为 None 时取环境变量 APP_NOW（若设置）否则取当前时间；data_dir 参数接受临时目录，使独立测试不启动应用服务、不依赖工作区默认 data/ 即可完成签到、自动释放、校验顺序与 release-expired 幂等验证。",
    "跨模块与分发入口约定：src.app 负责解析 sid Cookie 得到 studentId 并作为 student_id 传入 src.api.m5.handle_request；本模块不解析 Cookie、不新增会话头。handle_request 只匹配 POST /api/reservations/{id}/checkin 与 POST /api/maintenance/release-expired 两条路由，其他方法/路径返回 (404, {error: not found})，不注册规格外路由；本模块不实现 GET /api/reservations/{id}、/mine、/cancel 与 /api/classrooms。",
    "冻结响应模型 {capacity,id,multimedia} 由 M2 的 /api/classrooms 承担，本模块不在任何响应中返回该模型；entities.ClassroomSummary 仅作跨模块只读实体对齐，M5 代码中不实现、不引用。",
    "验收时间基准统一使用 T=2030-05-20 09:50:00，推进时间通过 now 参数或 APP_NOW（例如 2030-05-20T10:16:00）注入；设计说明与测试不得把当前机器真实日期当作窗口判断依据。"
  ]
}
```
