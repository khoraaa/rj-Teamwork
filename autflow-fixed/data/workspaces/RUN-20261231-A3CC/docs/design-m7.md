# 「库存流水与库存不变量」方案与接口设计

## 设计目标
给出「库存流水与库存不变量」的接口、数据结构与错误码约定

## 设计要求
写 docs/design-m7.md：接口表、字段表、异常分支

## 验收条款
- 流水字段完整：收货、发货、盘点调整产生的流水均包含 batchId、delta、beforeQuantity、afterQuantity、operatorId、occurredAt、refType、refId；同批次流水 delta 之和等于当前 quantity。；验证：对同一批次依次执行收货 10、分配 3 并发货 3、盘点实盘调整到 9 并审批；调用 GET /api/stock-ledger?batchId={id}&page=1&pageSize=100，断言至少 3 条记录且每条含上述字段；计算所有 delta 之和断言等于 GET /api/batches/{id} 的 quantity=9。
- 任何分配、发货、取消、盘点调整后，GET /api/batches 返回的每条记录满足 quantity>=reserved>=0 且 availableQuantity>=0。；验证：在一组并发分配、发货、取消、盘点审批操作完成后调用 GET /api/batches?page=1&pageSize=500；逐条断言 quantity>=reserved、reserved>=0、quantity-reserved>=0；若存在违例则测试失败。
- 盘亏不能产生负数量：盘点实盘小于账面时审批后批次数量等于实盘数且流水 delta 为负差额；提交负实盘数量返回 400，批次不变。；验证：准备批次 quantity=6；仓管员 POST /api/count-tasks/{id}/count 传 actualQuantity=-1，断言 400、任务实盘不变；改为 actualQuantity=2 并 submit，主管 approve 断言 200；GET 批次断言 quantity=2；GET 流水断言新增 delta=-4 的调整记录。
- 并发收货不超计划且库存不丢失：计划数量 10，同时发送 10 个各收 1 的 POST /api/inbound-orders/{id}/receive，均返回 200，累计实收 10，计划 received；再发 1 个收 1 返回 409，累计仍 10。；验证：创建计划数量 10；并发发送 10 个 POST /api/inbound-orders/{id}/receive 各 receivedQuantity=1；断言 10 个响应均 200；GET 计划断言 receivedQuantity=10、status=received；GET /api/batches?inboundOrderId={id} 断言批次数量合计 10；再发送 1 个收 1 断言 409、累计仍 10。
- M7 模块的公开接口在独立测试中可完成核心行为（不启动应用服务）

## 结构化设计结果
```json
{
  "artifact": "design-v1",
  "module": "m7",
  "title": "库存流水与库存不变量（M7）接口与数据结构设计",
  "files": [
    "src/m7/service.py",
    "src/m7/models.py",
    "src/api/m7.py"
  ],
  "storage_contract": {
    "store_file": {
      "resolution": "data_dir 提供时使用 <data_dir>/store.json；否则使用环境变量 DATA_FILE 指向的文件；两者都未提供时使用 data/store.json",
      "write_mode": "单进程模块级 threading.RLock 串行化读-改-写；写入采用临时文件 + os.replace 原子替换；保留 store 中不属于本模块的其他键（如 warehouses/owners/skus/accounts/inboundOrders/outboundOrders/countTasks/auditLogs/sessions）",
      "keys_read_by_m7": [
        "batches",
        "stockLedger",
        "sessions"
      ],
      "keys_written_by_m7": [
        "batches[].quantity",
        "batches[].availableQuantity",
        "stockLedger[]"
      ]
    },
    "roles": {
      "admin": "平台管理员，可读全部批次与流水",
      "supervisor": "仓库主管，仅可读本仓（warehouseId 匹配）批次与流水",
      "keeper": "仓管员，仅可读本仓（warehouseId 匹配）批次与流水",
      "owner": "货主，仅可读本货主（ownerId 匹配）批次与流水"
    },
    "business_date": "优先使用 now 参数；否则使用环境变量 APP_NOW；否则使用服务器本地日期；格式 YYYY-MM-DD；occurredAt 直接写入该业务日期字符串"
  },
  "endpoints": [
    {
      "id": "M7-EP-01",
      "method": "GET",
      "path": "/api/stock-ledger",
      "success_status": 200,
      "error_statuses": [
        401
      ],
      "request": {
        "path_params": {},
        "headers": {
          "Authorization": "可选；Bearer <token>。未携带 actor 且无法从会话解析出有效用户时返回 401 UNAUTHORIZED"
        },
        "query": {
          "batchId": {
            "type": "integer",
            "required": false,
            "description": "按批次筛选；非整数按无匹配处理（返回空 items，不返回 400），不存在批次返回 200 且 items=[]"
          },
          "warehouseId": {
            "type": "integer",
            "required": false,
            "description": "仓库筛选；非管理员仅能与自身可见范围取交集，不能借筛选越权"
          },
          "ownerId": {
            "type": "integer",
            "required": false,
            "description": "货主筛选；与角色可见范围取交集"
          },
          "refType": {
            "type": "string",
            "required": false,
            "description": "枚举：receive / ship / count_adjust；未知值返回空 items"
          },
          "refId": {
            "type": "string",
            "required": false,
            "description": "业务单据 id（入库单/出库单/盘点任务）"
          },
          "page": {
            "type": "integer",
            "required": false,
            "default": 1,
            "description": "非法值回退为 1；小于 1 回退为 1"
          },
          "pageSize": {
            "type": "integer",
            "required": false,
            "default": 20,
            "description": "非法值回退为 20；范围 1..1000，超过 1000 截断为 1000"
          }
        }
      },
      "response": {
        "status": 200,
        "content_type": "application/json",
        "body": {
          "items": "StockLedgerEntry 数组，按 id 升序（即记账顺序）",
          "page": "integer",
          "pageSize": "integer",
          "total": "integer，筛选后、分页前的总条数"
        }
      }
    },
    {
      "id": "M7-EP-02",
      "method": "GET",
      "path": "/api/batches",
      "success_status": 200,
      "error_statuses": [
        401,
        500
      ],
      "request": {
        "path_params": {},
        "headers": {
          "Authorization": "可选；Bearer <token>。未携带 actor 且无法从会话解析出有效用户时返回 401 UNAUTHORIZED"
        },
        "query": {
          "warehouseId": {
            "type": "integer",
            "required": false,
            "description": "仓库筛选；非管理员仅能与自身可见范围取交集"
          },
          "ownerId": {
            "type": "integer",
            "required": false,
            "description": "货主筛选；与角色可见范围取交集"
          },
          "skuId": {
            "type": "integer",
            "required": false
          },
          "inboundOrderId": {
            "type": "integer",
            "required": false,
            "description": "按来源入库计划筛选（验收条款使用 inboundOrderId 查询批次）"
          },
          "frozen": {
            "type": "boolean",
            "required": false,
            "description": "true/false 字符串；非法值忽略该筛选"
          },
          "expired": {
            "type": "boolean",
            "required": false,
            "description": "true/false 字符串；过期判断以业务日期 now > expiryDate 为真，expiryDate 当天不算过期"
          },
          "page": {
            "type": "integer",
            "required": false,
            "default": 1,
            "description": "非法值回退为 1"
          },
          "pageSize": {
            "type": "integer",
            "required": false,
            "default": 20,
            "description": "范围 1..1000，超过 1000 截断为 1000"
          }
        }
      },
      "response": {
        "status": 200,
        "content_type": "application/json",
        "body": {
          "items": "Batch 数组，按 id 升序；每条包含 quantity、reserved、availableQuantity(=quantity-reserved)、frozen、expired",
          "page": "integer",
          "pageSize": "integer",
          "total": "integer，筛选后、分页前的总条数"
        }
      }
    },
    {
      "id": "M7-EP-03",
      "method": "GET",
      "path": "/api/batches/{param}",
      "success_status": 200,
      "error_statuses": [
        401,
        404
      ],
      "request": {
        "path_params": {
          "param": {
            "name": "batchId",
            "type": "integer",
            "required": true,
            "description": "批次 id；非整数、不存在或不在当前角色可见范围内均返回 404 NOT_FOUND"
          }
        },
        "headers": {
          "Authorization": "可选；Bearer <token>。未携带 actor 且无法从会话解析出有效用户时返回 401 UNAUTHORIZED"
        },
        "query": {}
      },
      "response": {
        "status": 200,
        "content_type": "application/json",
        "body": "Batch 对象（包含 id、warehouseId、ownerId、skuId、inboundOrderId、batchNo、expiryDate、quantity、reserved、availableQuantity、frozen、expired）"
      }
    }
  ],
  "entities": [
    {
      "name": "AllocationItem",
      "module": "src.m7.models",
      "description": "冻结契约响应模型，字段集合严格等于 {batchId, quantity, released}；供分配响应引用，M7 只定义实体，不由 M7 读接口返回",
      "fields": [
        {
          "name": "batchId",
          "type": "integer",
          "required": true
        },
        {
          "name": "quantity",
          "type": "integer",
          "required": true
        },
        {
          "name": "released",
          "type": "integer",
          "required": true
        }
      ]
    },
    {
      "name": "StockLedgerEntry",
      "module": "src.m7.models",
      "description": "库存流水记录（同时覆盖 stockLedger 表列），每次物理数量变化写一条；delta 之和等于对应批次 quantity",
      "fields": [
        {
          "name": "id",
          "type": "integer",
          "required": true,
          "description": "流水自增主键"
        },
        {
          "name": "batchId",
          "type": "integer",
          "required": true
        },
        {
          "name": "warehouseId",
          "type": "integer",
          "required": true,
          "description": "记账时批次所属仓库，用于角色范围过滤"
        },
        {
          "name": "ownerId",
          "type": "integer",
          "required": true,
          "description": "记账时批次所属货主"
        },
        {
          "name": "skuId",
          "type": "integer",
          "required": true
        },
        {
          "name": "delta",
          "type": "integer",
          "required": true,
          "description": "本次变化量，收货为正、发货为负、盘点调整为 actualQuantity - beforeQuantity（可负）"
        },
        {
          "name": "beforeQuantity",
          "type": "integer",
          "required": true
        },
        {
          "name": "afterQuantity",
          "type": "integer",
          "required": true,
          "description": "必须等于 beforeQuantity + delta，且 >= 0"
        },
        {
          "name": "operatorId",
          "type": "integer",
          "required": true,
          "description": "操作人账号 id"
        },
        {
          "name": "occurredAt",
          "type": "string",
          "required": true,
          "description": "业务日期 YYYY-MM-DD（APP_NOW 优先）"
        },
        {
          "name": "refType",
          "type": "string",
          "required": true,
          "description": "固定枚举：receive / ship / count_adjust"
        },
        {
          "name": "refId",
          "type": "string",
          "required": true,
          "description": "来源单据 id：receive 对应入库单 id，ship 对应出库单 id，count_adjust 对应盘点任务 id"
        }
      ]
    },
    {
      "name": "Batch",
      "module": "src.m7.models",
      "description": "批次读模型（覆盖 batches 表列，并补充派生只读字段 availableQuantity、expired）；不提供直接修改 quantity/reserved 的 M7 接口",
      "fields": [
        {
          "name": "id",
          "type": "integer",
          "required": true
        },
        {
          "name": "warehouseId",
          "type": "integer",
          "required": true
        },
        {
          "name": "ownerId",
          "type": "integer",
          "required": true
        },
        {
          "name": "skuId",
          "type": "integer",
          "required": true
        },
        {
          "name": "inboundOrderId",
          "type": "integer",
          "required": true,
          "nullable": true
        },
        {
          "name": "batchNo",
          "type": "string",
          "required": true
        },
        {
          "name": "expiryDate",
          "type": "string",
          "required": true,
          "description": "YYYY-MM-DD；业务日期晚于该日期才算过期"
        },
        {
          "name": "quantity",
          "type": "integer",
          "required": true,
          "description": "物理库存，恒 >= 0 且 >= reserved"
        },
        {
          "name": "reserved",
          "type": "integer",
          "required": true,
          "description": "锁定数量，恒 >= 0 且 <= quantity"
        },
        {
          "name": "availableQuantity",
          "type": "integer",
          "required": true,
          "description": "派生字段 quantity - reserved，恒 >= 0"
        },
        {
          "name": "frozen",
          "type": "boolean",
          "required": true,
          "description": "盘点冻结标记，缺省 false"
        },
        {
          "name": "expired",
          "type": "boolean",
          "required": true,
          "description": "派生字段：业务日期 now > expiryDate 时为 true，等于当天为 false"
        }
      ]
    },
    {
      "name": "StockLedgerList",
      "module": "src.m7.models",
      "description": "GET /api/stock-ledger 的分页响应体",
      "fields": [
        {
          "name": "items",
          "type": "array<StockLedgerEntry>",
          "required": true
        },
        {
          "name": "page",
          "type": "integer",
          "required": true
        },
        {
          "name": "pageSize",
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
      "name": "BatchList",
      "module": "src.m7.models",
      "description": "GET /api/batches 的分页响应体",
      "fields": [
        {
          "name": "items",
          "type": "array<Batch>",
          "required": true
        },
        {
          "name": "page",
          "type": "integer",
          "required": true
        },
        {
          "name": "pageSize",
          "type": "integer",
          "required": true
        },
        {
          "name": "total",
          "type": "integer",
          "required": true
        }
      ]
    }
  ],
  "public_api": [
    "src.m7.models.Batch",
    "src.m7.models.StockLedgerEntry",
    "src.m7.models.AllocationItem",
    "src.m7.models.StockLedgerError",
    "src.m7.service.resolve_business_date(now: str | None = None) -> str",
    "src.m7.service.resolve_actor(headers: dict | None = None, *, data_dir: str | None = None) -> dict",
    "src.m7.service.list_stock_ledger(actor: dict | None, batch_id: int | None = None, warehouse_id: int | None = None, owner_id: int | None = None, ref_type: str | None = None, ref_id: str | None = None, page: int = 1, page_size: int = 20, *, data_dir: str | None = None, now: str | None = None) -> dict",
    "src.m7.service.list_batches(actor: dict | None, warehouse_id: int | None = None, owner_id: int | None = None, sku_id: int | None = None, inbound_order_id: int | None = None, frozen: bool | None = None, expired: bool | None = None, page: int = 1, page_size: int = 20, *, data_dir: str | None = None, now: str | None = None) -> dict",
    "src.m7.service.get_batch(actor: dict | None, batch_id: int, *, data_dir: str | None = None, now: str | None = None) -> dict",
    "src.m7.service.record_ledger_entry(batch_id: int, delta: int, operator_id: int, ref_type: str, ref_id: str, *, now: str | None = None, data_dir: str | None = None) -> dict",
    "src.m7.service.verify_invariants(*, data_dir: str | None = None) -> dict",
    "src.api.m7.handle_request(method: str, path: str, query: dict | None = None, body: dict | None = None, *, headers: dict | None = None, actor: dict | None = None, data_dir: str | None = None, now: str | None = None) -> tuple[int, dict]"
  ],
  "error_contract": {
    "shell": "所有错误返回 JSON，字段固定为 code 与 message（非空字符串）；不新增其他外壳",
    "codes": {
      "VALIDATION_ERROR": {
        "status": 400,
        "when": "服务层参数非法，如 now 格式不是 YYYY-MM-DD、record_ledger_entry 的 refType 不在枚举内、refId 为空、operator_id 非正整数、batch_id 非整数等"
      },
      "UNAUTHORIZED": {
        "status": 401,
        "when": "actor 缺失/结构不合法/角色未知，或 Authorization 头缺失、令牌无法匹配 store.sessions"
      },
      "FORBIDDEN": {
        "status": 403,
        "when": "M7 读接口不使用 403；对象存在但不在角色可见范围时按对象级隔离返回 404。该固定码保留给其他模块角色不匹配场景"
      },
      "NOT_FOUND": {
        "status": 404,
        "when": "GET /api/batches/{batchId} 的批次不存在或不在当前角色可见范围（跨货主、跨仓、越权）"
      },
      "INVALID_STATE": {
        "status": 409,
        "when": "record_ledger_entry 将破坏不变量：afterQuantity < 0、afterQuantity < 当前 reserved、批次当前 quantity 与该批次已有流水 delta 之和不一致（并发/数据冲突）"
      },
      "INTERNAL_ERROR": {
        "status": 500,
        "when": "仅 GET /api/batches 在读取 store 失败（文件不可解析等内部错误）时返回，不暴露堆栈"
      }
    },
    "exception": "服务层错误统一抛出 src.m7.models.StockLedgerError(code, status, message)；src.api.m7.handle_request 捕获后返回 (status, {'code': code, 'message': message})"
  },
  "design_notes": [
    "对应 docs/design-m7.md：本 JSON 的 endpoints/entities/error_contract 即接口表、字段表与异常分支；实现按此文件落地，不新增其他 .py 文件。",
    "【AC：流水字段完整】收货、发货、盘点调整三类物理数量变化必须统一调用 src.m7.service.record_ledger_entry(batch_id, delta, operator_id, ref_type, ref_id, ...)：receive 生成正 delta，ship 生成负 delta，count_adjust 生成 actualQuantity-beforeQuantity 的差额 delta（可为负）。写入的每条 StockLedgerEntry 均包含 batchId、delta、beforeQuantity、afterQuantity、operatorId、occurredAt、refType、refId，并附带 id、warehouseId、ownerId、skuId 副本用于范围过滤。",
    "【AC：delta 求和等于 quantity】record_ledger_entry 是批次 quantity 的唯一写入口：读取当前 quantity 作为 beforeQuantity，afterQuantity=beforeQuantity+delta，同时把 batch.quantity 写入 afterQuantity，availableQuantity 写为 afterQuantity-reserved，并在同一把锁与同一次原子写入中追加流水，保证任意时刻 sum(delta)==quantity。验收场景（收货 10、分配 3 并发货 3、盘点调整到 9 并审批）中，ship 由出库模块先把对应 reserved 释放后再调用 delta=-3；count_adjust 由盘点模块以 delta=9-7=2 调用；GET /api/stock-ledger?batchId={id}&page=1&pageSize=100 返回 >=3 条且每条含全部必需字段，delta 求和等于 GET /api/batches/{id} 的 quantity=9。",
    "【AC：quantity>=reserved>=0 与 availableQuantity>=0】record_ledger_entry 在写入前校验 afterQuantity>=0 且 afterQuantity>=batch.reserved，否则抛 409 INVALID_STATE 且不落盘、不写流水，批次保持不变；list_batches/get_batch 响应中的 availableQuantity 恒由 quantity-reserved 计算返回，不做取 0 截断，使违例可被测试直接发现；verify_invariants 可离线扫描所有批次返回 {ok, violations} 供测试与维护使用。",
    "【AC：盘亏不产生负数量】负实盘在盘点模块由参数校验返回 400 VALIDATION_ERROR 且不改任务与批次；审批通过时以 delta=actualQuantity-beforeQuantity 调用 record_ledger_entry，只要 actualQuantity>=0 且 afterQuantity>=reserved(=0) 即落账（quantity=2 且流水 delta=-4），afterQuantity<0 则被 record_ledger_entry 拒绝为 409 INVALID_STATE，从而批次数量不会为负。",
    "【AC：并发收货不超计划且库存不丢失】M7 通过模块级 threading.RLock 串行化 record_ledger_entry 的读-改-写与原子替换写文件（临时文件 + os.replace），并发调用时每个请求读到上一个请求提交后的 quantity，流水与批次数量成对追加，不出现丢失更新；计划累计数量与 409 超收判定由入库模块在同一锁或同一数据文件写入中完成，M7 保证账实一致。",
    "【范围隔离】list_stock_ledger/list_batches 先按 actor 过滤再分页：admin 全量；supervisor、keeper 仅 warehouseId 等于自身 warehouseId；owner 仅 ownerId 等于自身 ownerId。非管理员传入的 warehouseId/ownerId 查询参数只能缩小范围，不能扩大。get_batch 对不存在或越权批次统一抛 404 NOT_FOUND（与全局 401/404 契约一致，不返回 403）。列表不返回任何角色不可见记录。",
    "【统一业务时间】resolve_business_date(now) 优先使用传入 now，其次环境变量 APP_NOW（严格 YYYY-MM-DD），否则服务器本地日期；写入流水的 occurredAt 直接等于该业务日期，满足 occurredAt 日期部分等于 APP_NOW。expired 派生规则为 now > expiryDate，expiryDate 当天仍为 false（仍可用），过期检查的其他业务入口（分配、发货前惰性检查、维护接口）由对应模块复用该日期语义。",
    "【HTTP 分发入口与测试注入】唯一分发入口为 src.api.m7.handle_request(method, path, query, body, headers, actor, data_dir, now) -> (status, body)：匹配 GET /api/stock-ledger、GET /api/batches、GET /api/batches/{batchId}；方法不符返回 404 NOT_FOUND，未知路径返回 404 NOT_FOUND。接口层只调用 public_api 声明的 resolve_actor、list_stock_ledger、list_batches、get_batch。所有函数都支持 data_dir 与 now 注入，独立测试可指向临时目录与固定业务日期，不依赖工作区默认 data/，也不得 monkeypatch.chdir。",
    "【会话解析假设】resolve_actor(headers, data_dir) 读取 store.sessions 中形如 {'token','userId','role','warehouseId','ownerId'} 的记录匹配 Authorization: Bearer <token>；集成阶段由应用在调用 M7 时直接传入 actor 亦可。令牌缺失、未知或 actor 缺少 userId/role 或 role 不在 admin/supervisor/keeper/owner 时抛 401 UNAUTHORIZED。",
    "【状态码】M7 只有读接口，成功一律 200（不使用 201）；GET /api/stock-ledger 错误仅 401；GET /api/batches 错误为 401 与内部读取失败的 500 INTERNAL_ERROR；GET /api/batches/{batchId} 错误为 401 与 404。查询参数非法（page/pageSize/筛选值非整数或越界）不返回 400/500，按默认值或空结果处理，避免超出冻结错误状态集。",
    "【AllocationItem 对齐】冻结契约要求的响应模型 {batchId, quantity, released} 由 src.m7.models.AllocationItem 精确定义，字段集合不多不少；M7 的读接口不返回该模型，出库分配模块按该实体序列化响应。",
    "【record_ledger_entry 返回值】delta != 0 时返回已写入的流水 dict（字段与 StockLedgerEntry 一致）；delta == 0 时不写流水也不改批次，返回 {'recorded': False, 'batchId': int, 'delta': 0, 'quantity': 当前数量}。所有返回均为可 JSON 化的 dict，与 public_api 声明的 -> dict 一致。",
    "【缺口】M7 不实现入库收货、出库发货/取消、盘点审批的接口与状态机（分别由入库、出库、盘点模块负责），这些模块必须在任何物理数量变化处调用 record_ledger_entry 才能满足 delta 求和验收；本条作为跨模块集成契约记录，测试若发现某模块直接改写 batch.quantity 未写流水，则属该模块缺陷而非 M7 接口缺口。"
  ]
}
```
