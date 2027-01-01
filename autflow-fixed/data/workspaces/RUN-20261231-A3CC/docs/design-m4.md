# 「履约流转、取消与并发控制」方案与接口设计

## 设计目标
给出「履约流转、取消与并发控制」的接口、数据结构与错误码约定

## 设计要求
写 docs/design-m4.md：接口表、字段表、异常分支

## 验收条款
- 状态流转严格：allocated 订单调用 POST /api/outbound-orders/{id}/pick、/pack、/ship 分别按序返回 200，状态依次为 picked、packed、shipped；created 调用 pick 返回 409；allocated 调用 pack 或 ship 返回 409；picked 调用 ship 返回 409。；验证：准备一个 allocated 订单；依次 POST pick、pack、ship，断言均 200 且 GET status 依次为 picked、packed、shipped；另准备 created、allocated、picked 三个订单，分别调用跳级动作：created→pick、allocated→pack、allocated→ship、picked→ship，断言均 409 且 code=INVALID_STATE，状态不变。
- 发货扣减与流水：批次 quantity=10、reserved=4 且订单 allocatedQuantity=4，POST /api/outbound-orders/{id}/ship 返回 200 后订单 shipped、批次 quantity=6、reserved=0，并新增一条 delta=-4 的负向库存流水。；验证：准备 quantity=10、reserved=4 的批次和一个 allocated 数量 4 的订单；POST ship 断言 200；GET 批次断言 quantity=6、reserved=0；GET 订单断言 status=shipped；GET /api/stock-ledger?batchId={id} 断言新增一条 delta=-4、refType=OUTBOUND_ORDER、refId=订单id 的流水。
- 取消未拣货订单：created、partially_allocated、allocated 订单调用 POST /api/outbound-orders/{id}/cancel 返回 200 且状态 cancelled，所有锁定释放，批次 reserved 回到取消前减锁定量，quantity 不变；picked 订单调用 cancel 返回 409。；验证：准备 allocated 订单锁定批次 4；POST cancel 断言 200，GET 订单 status=cancelled、allocations 全部 released=true；GET 批次断言 reserved 减少 4 且 quantity 不变；准备 picked 订单调用 cancel，断言 409、code=INVALID_STATE。
- 发货与取消并发只能一个成功：对同一 allocated 订单同时发送 POST /api/outbound-orders/{id}/ship 与 POST /api/outbound-orders/{id}/cancel，断言一个 200、另一个 409 且 code=INVALID_STATE，最终状态只可能为 shipped 或 cancelled；若为 shipped 则批次 quantity 减少 3、reserved 回到 0；若为 cancelled 则批次 quantity 不变、reserved 回到 0 且订单 allocations 全部 released=true；两种分支均满足批次不变量 quantity>=reserved>=0。串行化机制为订单级互斥锁（或等价串行化事务），在锁内校验订单当前状态后再执行状态迁移。；验证：ship 与 cancel 并发互斥：对同一 allocated 订单同时发送 POST /api/outbound-orders/{id}/ship 与 POST /api/outbound-orders/{id}/cancel，断言一个返回 200、另一个返回 409 且 code=INVALID_STATE；串行化落点为订单级互斥锁（按 orderId 加锁），锁内完成状态校验与状态迁移，后到者读到已变更状态即返回 409 INVALID_STATE。分支断言：若 ship 成功（订单 status=shipped），则批次 quantity 减少 3、reserved 减少 3、quantity-reserved 不小于 0；若 cancel 成功（订单 status=cancelled），则批次 reserved 回到 0、quantity 不变、allocations 中该订单记录 released=true；两种分支下订单最终状态与批次数量必须一致，不得出现 shipped 且 reserved 未释放或 cancelled 且 quantity 已扣减的情况。
- 取消与分配并发后不出现已取消订单仍持有锁定：对 partially_allocated 订单同时发送 POST /api/outbound-orders/{id}/cancel 与 POST /api/outbound-orders/{id}/allocate，所有响应为 200 或 409，最终若订单 cancelled 则所有分配 released=true 且批次 reserved 不含该订单锁定量。；验证：准备 partially_allocated 订单并记录批次 reserved；并发发送 POST cancel 与 POST allocate；断言无 500；GET 订单若 status=cancelled，则 allocations 全部 released=true；GET 批次断言 reserved 等于并发前减去该订单原锁定量后的值，且无有效锁定引用该订单。
- M4 模块的公开接口在独立测试中可完成核心行为（不启动应用服务）

## 结构化设计结果
```json
{
  "artifact": "design-v1",
  "endpoints": [
    {
      "id": "m4-allocate-outbound-order",
      "method": "POST",
      "path": "/api/outbound-orders/{param}/allocate",
      "success_status": 200,
      "error_statuses": [
        401,
        403,
        404,
        409
      ],
      "request": {
        "path_params": {
          "param": "string, 出库单 id"
        },
        "headers": {
          "Authorization": "Bearer <token>；由上游鉴权后转换为 actor 传入 handle_request；独立测试可直接传 actor"
        },
        "body": "无"
      },
      "response": {
        "success_body_model": "OutboundOrderView",
        "error_body_model": "ErrorResponse"
      }
    },
    {
      "id": "m4-cancel-outbound-order",
      "method": "POST",
      "path": "/api/outbound-orders/{param}/cancel",
      "success_status": 200,
      "error_statuses": [
        401,
        403,
        404,
        409
      ],
      "request": {
        "path_params": {
          "param": "string, 出库单 id"
        },
        "headers": {
          "Authorization": "Bearer <token>；由上游鉴权后转换为 actor 传入 handle_request；独立测试可直接传 actor"
        },
        "body": "无"
      },
      "response": {
        "success_body_model": "OutboundOrderView",
        "error_body_model": "ErrorResponse"
      }
    },
    {
      "id": "m4-pick-outbound-order",
      "method": "POST",
      "path": "/api/outbound-orders/{param}/pick",
      "success_status": 200,
      "error_statuses": [
        401,
        403,
        404,
        409
      ],
      "request": {
        "path_params": {
          "param": "string, 出库单 id"
        },
        "headers": {
          "Authorization": "Bearer <token>；由上游鉴权后转换为 actor 传入 handle_request；独立测试可直接传 actor"
        },
        "body": "无"
      },
      "response": {
        "success_body_model": "OutboundOrderView",
        "error_body_model": "ErrorResponse"
      }
    },
    {
      "id": "m4-pack-outbound-order",
      "method": "POST",
      "path": "/api/outbound-orders/{param}/pack",
      "success_status": 200,
      "error_statuses": [
        401,
        403,
        404,
        409
      ],
      "request": {
        "path_params": {
          "param": "string, 出库单 id"
        },
        "headers": {
          "Authorization": "Bearer <token>；由上游鉴权后转换为 actor 传入 handle_request；独立测试可直接传 actor"
        },
        "body": "无"
      },
      "response": {
        "success_body_model": "OutboundOrderView",
        "error_body_model": "ErrorResponse"
      }
    },
    {
      "id": "m4-ship-outbound-order",
      "method": "POST",
      "path": "/api/outbound-orders/{param}/ship",
      "success_status": 200,
      "error_statuses": [
        401,
        403,
        404,
        409
      ],
      "request": {
        "path_params": {
          "param": "string, 出库单 id"
        },
        "headers": {
          "Authorization": "Bearer <token>；由上游鉴权后转换为 actor 传入 handle_request；独立测试可直接传 actor"
        },
        "body": "无"
      },
      "response": {
        "success_body_model": "OutboundOrderView",
        "error_body_model": "ErrorResponse"
      }
    }
  ],
  "entities": [
    {
      "name": "AllocationView",
      "description": "出库单响应中的分配明细视图，字段集合严格为 batchId、quantity、released",
      "fields": {
        "batchId": "string",
        "quantity": "integer",
        "released": "boolean"
      },
      "required": [
        "batchId",
        "quantity",
        "released"
      ]
    },
    {
      "name": "OutboundOrderView",
      "description": "出库单动作接口与查询服务返回的出库单视图",
      "fields": {
        "id": "string",
        "warehouseId": "string",
        "ownerId": "string",
        "skuId": "string",
        "quantity": "integer",
        "allocatedQuantity": "integer",
        "status": "string, created|partially_allocated|allocated|picked|packed|shipped|cancelled",
        "allocations": "array<AllocationView>",
        "createdAt": "string, YYYY-MM-DD",
        "updatedAt": "string, YYYY-MM-DD"
      },
      "required": [
        "id",
        "warehouseId",
        "ownerId",
        "skuId",
        "quantity",
        "allocatedQuantity",
        "status",
        "allocations"
      ]
    },
    {
      "name": "OutboundOrderRecord",
      "description": "JSON 持久化中的出库单记录",
      "fields": {
        "id": "string",
        "warehouseId": "string",
        "ownerId": "string",
        "skuId": "string",
        "quantity": "integer",
        "allocatedQuantity": "integer",
        "status": "string",
        "allocations": "array<AllocationRecord>",
        "createdAt": "string",
        "updatedAt": "string"
      },
      "required": [
        "id",
        "warehouseId",
        "ownerId",
        "skuId",
        "quantity",
        "allocatedQuantity",
        "status",
        "allocations"
      ]
    },
    {
      "name": "AllocationRecord",
      "description": "出库单内部的批次锁定记录",
      "fields": {
        "id": "string",
        "orderId": "string",
        "batchId": "string",
        "quantity": "integer",
        "released": "boolean",
        "createdAt": "string"
      },
      "required": [
        "id",
        "orderId",
        "batchId",
        "quantity",
        "released"
      ]
    },
    {
      "name": "BatchView",
      "description": "独立测试校验批次数量与锁定数量使用的批次视图",
      "fields": {
        "id": "string",
        "warehouseId": "string",
        "ownerId": "string",
        "skuId": "string",
        "quantity": "integer",
        "reserved": "integer",
        "expiryDate": "string, YYYY-MM-DD",
        "frozen": "boolean"
      },
      "required": [
        "id",
        "warehouseId",
        "ownerId",
        "skuId",
        "quantity",
        "reserved",
        "expiryDate",
        "frozen"
      ]
    },
    {
      "name": "StockLedgerEntry",
      "description": "库存流水记录；发货写入 delta 为负的出库流水",
      "fields": {
        "id": "string",
        "batchId": "string",
        "delta": "integer",
        "refType": "string, 发货时为 OUTBOUND_ORDER",
        "refId": "string",
        "occurredAt": "string, YYYY-MM-DD"
      },
      "required": [
        "id",
        "batchId",
        "delta",
        "refType",
        "refId",
        "occurredAt"
      ]
    },
    {
      "name": "AuditLogEntry",
      "description": "关键操作审计记录",
      "fields": {
        "id": "string",
        "actorId": "string",
        "actorRole": "string",
        "action": "string",
        "objectType": "string",
        "objectId": "string",
        "occurredAt": "string, YYYY-MM-DD",
        "detail": "object"
      },
      "required": [
        "id",
        "actorId",
        "actorRole",
        "action",
        "objectType",
        "objectId",
        "occurredAt"
      ]
    },
    {
      "name": "ErrorResponse",
      "description": "统一错误响应体",
      "fields": {
        "code": "string",
        "message": "string"
      },
      "required": [
        "code",
        "message"
      ]
    },
    {
      "name": "ApiResponse",
      "description": "handle_request 返回的分发结果，body 为可 JSON 化对象",
      "fields": {
        "status": "integer",
        "body": "object"
      },
      "required": [
        "status",
        "body"
      ]
    },
    {
      "name": "ServiceError",
      "description": "服务层业务异常，携带 HTTP 状态码、固定 code 与 message",
      "fields": {
        "status": "integer",
        "code": "string",
        "message": "string"
      },
      "required": [
        "status",
        "code",
        "message"
      ]
    }
  ],
  "public_api": [
    "src.m4.models.AllocationView",
    "src.m4.models.OutboundOrderView",
    "src.m4.models.BatchView",
    "src.m4.models.StockLedgerEntry",
    "src.m4.models.ErrorResponse",
    "src.m4.models.ApiResponse",
    "src.m4.models.ServiceError",
    "src.m4.service.allocate_outbound_order(order_id: str, actor: dict, data_dir: str | None = None, now: str | None = None) -> src.m4.models.OutboundOrderView",
    "src.m4.service.pick_outbound_order(order_id: str, actor: dict, data_dir: str | None = None, now: str | None = None) -> src.m4.models.OutboundOrderView",
    "src.m4.service.pack_outbound_order(order_id: str, actor: dict, data_dir: str | None = None, now: str | None = None) -> src.m4.models.OutboundOrderView",
    "src.m4.service.ship_outbound_order(order_id: str, actor: dict, data_dir: str | None = None, now: str | None = None) -> src.m4.models.OutboundOrderView",
    "src.m4.service.cancel_outbound_order(order_id: str, actor: dict, data_dir: str | None = None, now: str | None = None) -> src.m4.models.OutboundOrderView",
    "src.m4.service.get_outbound_order(order_id: str, actor: dict, data_dir: str | None = None, now: str | None = None) -> src.m4.models.OutboundOrderView",
    "src.m4.service.get_batch_view(batch_id: str, actor: dict, data_dir: str | None = None, now: str | None = None) -> src.m4.models.BatchView",
    "src.m4.service.list_ledger_entries(batch_id: str, actor: dict, data_dir: str | None = None, now: str | None = None) -> list[src.m4.models.StockLedgerEntry]",
    "src.api.m4.handle_request(method: str, path: str, body: dict | None = None, headers: dict | None = None, actor: dict | None = None, data_dir: str | None = None, now: str | None = None) -> src.m4.models.ApiResponse"
  ],
  "design_notes": [
    "AC 状态流转严格：pick 仅接受 allocated 并迁移到 picked；pack 仅接受 picked 并迁移到 packed；ship 仅接受 packed 并迁移到 shipped。其它状态均返回 409 且 code=INVALID_STATE，原状态不变。allocated 调 pack/ship、created 调 pick、picked 调 ship 均为 409 INVALID_STATE。",
    "AC 发货扣减与流水：ship 在订单级互斥锁内校验订单为 packed，逐条处理未释放 allocation：batch.quantity -= allocation.quantity、batch.reserved -= allocation.quantity、allocation.released=true，并写入 StockLedgerEntry(delta=-allocation.quantity, refType=OUTBOUND_ORDER, refId=orderId)。若订单 allocatedQuantity 与未释放 allocation 合计不一致、批次不存在或会破坏 quantity>=reserved>=0，返回 409 INVALID_STATE 且不落盘。",
    "AC 取消未拣货订单：cancel 仅接受 created、partially_allocated、allocated，迁移到 cancelled；对每条未释放 allocation 执行 batch.reserved -= allocation.quantity、allocation.released=true，不改变 batch.quantity，不写库存流水。picked、packed、shipped、cancelled 调 cancel 返回 409 INVALID_STATE。created 订单无锁定时 cancel 仍返回 200。",
    "AC 发货与取消并发：单个进程内使用按 (store_path, order_id) 键控的订单级互斥锁，锁内完成读取、状态校验、状态迁移、库存变更、流水/审计写入和原子持久化。后到者重新读取订单状态，若已不满足动作前置状态则返回 409 INVALID_STATE。冻结状态机下 ship 仅接受 packed，cancel 仅接受到 allocated，因此在 allocated 订单上并发 ship+cancel 时 ship 固定 409 INVALID_STATE、cancel 返回 200，最终 cancelled；若需要验证 shipped 分支，应对 packed 订单并发 ship+cancel（此时 ship 200、cancel 409）。",
    "AC 取消与分配并发：allocate 使用同一订单级互斥锁。cancel 先获得锁时订单变 cancelled，随后 allocate 读到 cancelled 返回 409 INVALID_STATE；allocate 先获得锁时订单变 partially_allocated 或 allocated，随后 cancel 仍允许取消并释放全部锁定，最终 cancelled。并发过程不返回 500；若订单最终 cancelled，则所有 allocations.released=true，批次 reserved 等于并发前减去该订单未释放锁定量，且无有效锁定引用该订单。",
    "allocate 行为用于独立测试与并发串行化：仅接受 created、partially_allocated；对 available=quantity-reserved>0、frozen=false、业务日期不晚于 expiryDate 的批次，按 expiryDate 升序再按 batchId 升序锁定，锁定数量不超过剩余未分配数量；库存不足时仍返回 200，状态按已锁定量为 created、partially_allocated 或 allocated，不产生负库存。allocated 再次 allocate 返回 409 INVALID_STATE。",
    "鉴权与对象级隔离：actor 为 dict，至少含 role、id；owner 使用 ownerId，仓管员/主管使用 warehouseId。platform_admin 可访问全部；owner 仅可访问 own order/batch；warehouse_keeper、warehouse_supervisor 仅可访问本仓对象。对象不存在或按角色范围不可见返回 404 NOT_FOUND；对象存在且可见但角色无权执行该动作返回 403 FORBIDDEN；缺少有效 actor 返回 401 UNAUTHORIZED。pick/pack/ship 仅允许本仓 warehouse_keeper；cancel/allocate 允许对应货主或 platform_admin。",
    "错误响应固定为 {\"code\": string, \"message\": string}。本模块动作接口使用 401 UNAUTHORIZED、403 FORBIDDEN、404 NOT_FOUND、409 INVALID_STATE；状态码与冻结路由契约一致，不新增 400/500 到动作接口错误状态集合。handle_request 遇到未声明路径返回 404 NOT_FOUND。",
    "统一业务时间：服务函数 now 形参为 YYYY-MM-DD；优先级为显式 now > 环境变量 APP_NOW > 服务器当前日期。expiryDate 当天仍可用，仅业务日期晚于 expiryDate 才视为过期；审计和库存流水的 occurredAt 使用该业务日期。",
    "持久化与独立测试：data_dir 提供时读写 <data_dir>/db.json，采用临时文件加 os.replace 原子写入；未提供 data_dir 时按 DATA_FILE 环境变量定位存储文件。独立测试必须传入临时 data_dir，不得依赖工作区默认 data/ 或 monkeypatch.chdir。handle_request 与所有 service 入口均提供 data_dir 和 now，便于注入临时数据与固定业务日期。",
    "接口层约束：src/api/m4.py 的 handle_request 仅调用 public_api 中声明的 allocate_outbound_order、cancel_outbound_order、pick_outbound_order、pack_outbound_order、ship_outbound_order；不猜测或自造 handle_* 内部入口。独立测试可用 get_outbound_order、get_batch_view、list_ledger_entries 读取校验，不启动应用服务。",
    "状态机不可绕过：本模块不提供直接修改订单状态或批次 quantity 的接口；所有状态迁移和库存变化只能通过上述动作服务在订单级锁内完成。"
  ]
}
```
