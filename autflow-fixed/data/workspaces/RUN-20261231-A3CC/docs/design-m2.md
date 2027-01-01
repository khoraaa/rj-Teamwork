# 「入库计划与多次收货上架」方案与接口设计

## 设计目标
给出「入库计划与多次收货上架」的接口、数据结构与错误码约定

## 设计要求
写 docs/design-m2.md：接口表、字段表、异常分支

## 验收条款
- 货主调用 POST /api/inbound-orders 提交仓库、SKU、计划数量和预计到货日期后返回 201，状态为 planned；创建后可用 GET /api/inbound-orders/{id} 读取同字段。；验证：以货主令牌 POST /api/inbound-orders，body 含 warehouseId、skuId、plannedQuantity=10、expectedArrivalDate=2025-03-15；断言 201、id 非空、status=planned；再 GET /api/inbound-orders/{id} 断言 200 且字段一致。
- 仓管员可分多次调用 POST /api/inbound-orders/{id}/receive，每次生成一个独立批次并写入正库存流水；请求体字段 receivedQuantity、productionDate、expiryDate、location 均为必填，每次收货独立校验日期（规则同 AC-2.4），批次号由系统生成且唯一，批次 SKU 继承入库计划的 skuId、ownerId 继承计划货主、warehouseId 继承计划仓库；计划 10 先收 4 后状态为 partially_received，再收 6 后状态为 received，并出现两个批次。；验证：创建计划数量 10 的入库计划；仓管员发送第一次 POST /api/inbound-orders/{id}/receive，body 含 receivedQuantity=4、productionDate=2025-03-01、expiryDate=2025-09-01、location=A-01，断言 200、计划 status=partially_received；发送第二次 receivedQuantity=6、location=A-02，断言 200、计划 status=received；调用 GET /api/batches?inboundOrderId={id} 断言 2 条且数量分别为 4 和 6；调用 GET /api/stock-ledger?batchId={第一批id} 断言存在 delta=4。
- 累计实收超过计划数量返回 409 且 code=OVER_RECEIVE，计划累计实收与批次数量不增加。；验证：创建计划数量 5 的入库计划，先收 3；再 POST /api/inbound-orders/{id}/receive 收 3；断言第二次状态码 409 且 code=OVER_RECEIVE；GET 计划与批次，断言累计实收仍为 3 且批次数不增加。
- 只有 planned 可取消：POST /api/inbound-orders/{id}/cancel 对 planned 返回 200 且状态 cancelled；已有任意收货后调用返回 409 且 code=CANNOT_CANCEL，状态保持 partially_received 或 received。；验证：创建两个计划；对未收货计划调用 POST /api/inbound-orders/{id}/cancel，断言 200、后续 GET status=cancelled；对已收货 1 件的计划调用同一路径，断言 409、code=CANNOT_CANCEL，且 GET status 不变、批次仍存在。
- M2 模块的公开接口在独立测试中可完成核心行为（不启动应用服务）

## 结构化设计结果
```json
{
  "artifact": "design-v1",
  "endpoints": [
    {
      "id": "M2-POST-INBOUND-ORDERS",
      "method": "POST",
      "path": "/api/inbound-orders",
      "success_status": 201,
      "error_statuses": [
        400,
        401,
        403
      ],
      "request": {
        "headers": {
          "Authorization": "Bearer <token>（由 src.app 鉴权后向 M2 注入 actor）"
        },
        "body": {
          "warehouseId": "string，必填，仓库 id",
          "skuId": "string，必填，SKU id",
          "plannedQuantity": "integer，必填，计划数量，>=1",
          "expectedArrivalDate": "string，必填，YYYY-MM-DD"
        }
      },
      "response": {
        "status": 201,
        "body": "InboundOrder 完整字段：id, warehouseId, skuId, ownerId, plannedQuantity, receivedQuantity, expectedArrivalDate, status, createdAt, updatedAt。初始 status=planned，receivedQuantity=0，ownerId 继承当前货主。"
      }
    },
    {
      "id": "M2-GET-INBOUND-ORDERS",
      "method": "GET",
      "path": "/api/inbound-orders",
      "success_status": 200,
      "error_statuses": [
        401
      ],
      "request": {
        "headers": {
          "Authorization": "Bearer <token>"
        },
        "query": {
          "page": "integer，可选，默认 1，非法值规范化为 1",
          "pageSize": "integer，可选，默认 20，非法值规范化为 20，最大 1000",
          "warehouseId": "string，可选筛选",
          "skuId": "string，可选筛选",
          "status": "string，可选筛选：planned/partially_received/received/cancelled",
          "ownerId": "string，可选筛选；仅平台管理员可实际生效，其他角色强制按自身范围过滤"
        }
      },
      "response": {
        "status": 200,
        "body": "分页外壳：{\"items\": [InboundOrder], \"page\": integer, \"pageSize\": integer, \"total\": integer}。列表按角色范围过滤：货主仅自身 ownerId，仓库主管/仓管员仅本仓，平台管理员全部。"
      }
    },
    {
      "id": "M2-GET-INBOUND-ORDER",
      "method": "GET",
      "path": "/api/inbound-orders/{param}",
      "success_status": 200,
      "error_statuses": [
        401,
        404
      ],
      "request": {
        "headers": {
          "Authorization": "Bearer <token>"
        },
        "path": {
          "param": "string，必填，入库计划 id"
        }
      },
      "response": {
        "status": 200,
        "body": "InboundOrder 完整字段，与创建响应字段集合一致：id, warehouseId, skuId, ownerId, plannedQuantity, receivedQuantity, expectedArrivalDate, status, createdAt, updatedAt。不可见或不存在返回 404 NOT_FOUND。"
      }
    },
    {
      "id": "M2-POST-INBOUND-ORDER-RECEIVE",
      "method": "POST",
      "path": "/api/inbound-orders/{param}/receive",
      "success_status": 200,
      "error_statuses": [
        400,
        401,
        403,
        404,
        409
      ],
      "request": {
        "headers": {
          "Authorization": "Bearer <token>"
        },
        "path": {
          "param": "string，必填，入库计划 id"
        },
        "body": {
          "receivedQuantity": "integer，必填，本次实收数量，>=1",
          "productionDate": "string，必填，YYYY-MM-DD",
          "expiryDate": "string，必填，YYYY-MM-DD",
          "location": "string，必填，非空货位"
        }
      },
      "response": {
        "status": 200,
        "body": "更新后的入库计划字段加本次生成对象：InboundOrder 全字段 + batch（Batch 完整字段） + ledgerEntry（StockLedgerEntry 完整字段）。计划状态按累计实收变为 partially_received 或 received。"
      }
    },
    {
      "id": "M2-POST-INBOUND-ORDER-CANCEL",
      "method": "POST",
      "path": "/api/inbound-orders/{param}/cancel",
      "success_status": 200,
      "error_statuses": [
        401,
        403,
        404,
        409
      ],
      "request": {
        "headers": {
          "Authorization": "Bearer <token>"
        },
        "path": {
          "param": "string，必填，入库计划 id"
        },
        "body": {}
      },
      "response": {
        "status": 200,
        "body": "InboundOrder 完整字段，status=cancelled，updatedAt 更新为当前业务日期。非 planned 返回 409 CANNOT_CANCEL。"
      }
    },
    {
      "id": "M2-GET-BATCHES",
      "method": "GET",
      "path": "/api/batches",
      "success_status": 200,
      "error_statuses": [
        401,
        500
      ],
      "request": {
        "headers": {
          "Authorization": "Bearer <token>"
        },
        "query": {
          "page": "integer，可选，默认 1，非法值规范化为 1",
          "pageSize": "integer，可选，默认 20，非法值规范化为 20，最大 1000",
          "inboundOrderId": "string，可选，按入库计划筛选批次"
        }
      },
      "response": {
        "status": 200,
        "body": "分页外壳：{\"items\": [Batch], \"page\": integer, \"pageSize\": integer, \"total\": integer}。Batch 字段：id, batchNo, inboundOrderId, warehouseId, skuId, ownerId, quantity, reserved, availableQuantity, productionDate, expiryDate, location, expired, createdAt。expired 按 now > expiryDate 计算，当天不算过期。列表按角色对象范围过滤。"
      }
    },
    {
      "id": "M2-GET-STOCK-LEDGER",
      "method": "GET",
      "path": "/api/stock-ledger",
      "success_status": 200,
      "error_statuses": [
        401
      ],
      "request": {
        "headers": {
          "Authorization": "Bearer <token>"
        },
        "query": {
          "page": "integer，可选，默认 1，非法值规范化为 1",
          "pageSize": "integer，可选，默认 20，非法值规范化为 20，最大 1000",
          "batchId": "string，可选，按批次筛选库存流水"
        }
      },
      "response": {
        "status": 200,
        "body": "分页外壳：{\"items\": [StockLedgerEntry], \"page\": integer, \"pageSize\": integer, \"total\": integer}。StockLedgerEntry 字段：id, batchId, warehouseId, skuId, ownerId, delta, type, referenceType, referenceId, occurredAt, quantityAfter。列表按角色对象范围过滤。"
      }
    }
  ],
  "entities": [
    {
      "name": "InboundOrder",
      "fields": [
        "id",
        "warehouseId",
        "skuId",
        "ownerId",
        "plannedQuantity",
        "receivedQuantity",
        "expectedArrivalDate",
        "status",
        "createdAt",
        "updatedAt"
      ],
      "types": {
        "id": "string",
        "warehouseId": "string",
        "skuId": "string",
        "ownerId": "string",
        "plannedQuantity": "integer",
        "receivedQuantity": "integer",
        "expectedArrivalDate": "string",
        "status": "string: planned|partially_received|received|cancelled",
        "createdAt": "string",
        "updatedAt": "string"
      },
      "description": "入库计划。创建响应、详情响应、列表 items 与取消响应均使用该字段集合；状态只能由本模块收货/取消动作流转。"
    },
    {
      "name": "Batch",
      "fields": [
        "id",
        "batchNo",
        "inboundOrderId",
        "warehouseId",
        "skuId",
        "ownerId",
        "quantity",
        "reserved",
        "availableQuantity",
        "productionDate",
        "expiryDate",
        "location",
        "expired",
        "createdAt"
      ],
      "types": {
        "id": "string",
        "batchNo": "string",
        "inboundOrderId": "string",
        "warehouseId": "string",
        "skuId": "string",
        "ownerId": "string",
        "quantity": "integer",
        "reserved": "integer",
        "availableQuantity": "integer",
        "productionDate": "string",
        "expiryDate": "string",
        "location": "string",
        "expired": "boolean",
        "createdAt": "string"
      },
      "description": "收货生成的独立库存批次。quantity=本次及历史累计批次入库数量，reserved 初始为 0，availableQuantity=quantity-reserved；batchNo 由系统生成且唯一。"
    },
    {
      "name": "StockLedgerEntry",
      "fields": [
        "id",
        "batchId",
        "warehouseId",
        "skuId",
        "ownerId",
        "delta",
        "type",
        "referenceType",
        "referenceId",
        "occurredAt",
        "quantityAfter"
      ],
      "types": {
        "id": "string",
        "batchId": "string",
        "warehouseId": "string",
        "skuId": "string",
        "ownerId": "string",
        "delta": "integer",
        "type": "string",
        "referenceType": "string",
        "referenceId": "string",
        "occurredAt": "string",
        "quantityAfter": "integer"
      },
      "description": "库存流水。本模块每次收货写入一条 type=inbound、delta=receivedQuantity、referenceType=inbound_order、referenceId=入库计划 id 的正流水；occurredAt 日期部分等于当前业务日期。"
    },
    {
      "name": "AllocationRelease",
      "fields": [
        "batchId",
        "quantity",
        "released"
      ],
      "types": {
        "batchId": "string",
        "quantity": "integer",
        "released": "integer"
      },
      "description": "冻结契约要求的精确响应模型，字段集合必须恰好为 batchId、quantity、released。供跨模块出库发货释放记录复用；M2 不新增或删改字段。"
    },
    {
      "name": "ErrorResponse",
      "fields": [
        "code",
        "message"
      ],
      "types": {
        "code": "string",
        "message": "string"
      },
      "description": "统一错误响应体，恰好包含 code 与 message。"
    },
    {
      "name": "AuditLogEntry",
      "fields": [
        "id",
        "actorId",
        "action",
        "objectType",
        "objectId",
        "occurredAt",
        "detail"
      ],
      "types": {
        "id": "string",
        "actorId": "string",
        "action": "string",
        "objectType": "string",
        "objectId": "string",
        "occurredAt": "string",
        "detail": "object"
      },
      "description": "关键操作审计记录。M2 对创建入库计划、收货、取消写入该结构，供审计查询读取。"
    }
  ],
  "public_api": [
    "src.m2.models.InboundOrder",
    "src.m2.models.Batch",
    "src.m2.models.StockLedgerEntry",
    "src.m2.models.AllocationRelease",
    "src.m2.models.ErrorResponse",
    "src.m2.models.AuditLogEntry",
    "src.m2.models.DomainError",
    "src.m2.service.create_inbound_order(actor: dict, warehouse_id: str, sku_id: str, planned_quantity: int, expected_arrival_date: str, *, data_dir: str | None = None, now: str | None = None) -> dict",
    "src.m2.service.list_inbound_orders(actor: dict, *, page: int = 1, page_size: int = 20, warehouse_id: str | None = None, sku_id: str | None = None, status: str | None = None, owner_id: str | None = None, data_dir: str | None = None, now: str | None = None) -> dict",
    "src.m2.service.get_inbound_order(actor: dict, inbound_order_id: str, *, data_dir: str | None = None, now: str | None = None) -> dict",
    "src.m2.service.receive_inbound_order(actor: dict, inbound_order_id: str, received_quantity: int, production_date: str, expiry_date: str, location: str, *, data_dir: str | None = None, now: str | None = None) -> dict",
    "src.m2.service.cancel_inbound_order(actor: dict, inbound_order_id: str, *, data_dir: str | None = None, now: str | None = None) -> dict",
    "src.m2.service.list_batches(actor: dict, *, inbound_order_id: str | None = None, page: int = 1, page_size: int = 20, data_dir: str | None = None, now: str | None = None) -> dict",
    "src.m2.service.list_stock_ledger(actor: dict, *, batch_id: str | None = None, page: int = 1, page_size: int = 20, data_dir: str | None = None, now: str | None = None) -> dict",
    "src.api.m2.handle_request(method: str, path: str, headers: dict | None = None, body: dict | None = None, *, actor: dict | None = None, data_dir: str | None = None, now: str | None = None) -> tuple[int, dict]"
  ],
  "design_notes": [
    "AC-1 创建：POST /api/inbound-orders 仅允许 role=owner；body 必填 warehouseId、skuId、plannedQuantity、expectedArrivalDate，校验成功返回 201 和 InboundOrder 完整字段，status=planned、receivedQuantity=0、ownerId 来自 actor.ownerId；随后 GET /api/inbound-orders/{id} 返回同一字段集合。参数非法 400 VALIDATION_ERROR，未登录 401 UNAUTHORIZED，角色不匹配 403 FORBIDDEN。",
    "AC-2 多次收货：POST /api/inbound-orders/{id}/receive 仅允许本仓 role=warehouse_clerk。每次在锁内校验计划状态为 planned/partially_received，校验 receivedQuantity、productionDate、expiryDate、location 必填，生成唯一 batchNo 的独立 Batch 和一条 delta=receivedQuantity 的 StockLedgerEntry；批次继承计划的 warehouseId、skuId、ownerId。累计实收小于计划为 partially_received，等于计划为 received，每次响应均含更新后的计划 status、batch 和 ledgerEntry。",
    "AC-3 超收：收货在单进程写锁内重新读取入库计划并计算 receivedQuantity + 本次数量；若超过 plannedQuantity，返回 409 OVER_RECEIVE，且不修改计划、不新增批次、不写流水。并发两次累计收货只有满足剩余量的请求成功，不出现超收和负库存。",
    "AC-4 取消：POST /api/inbound-orders/{id}/cancel 仅允许计划所属货主；仅 planned 可变为 cancelled 并返回 200。已 partially_received/received/cancelled 返回 409 CANNOT_CANCEL，状态和已有批次保持不变；货主访问他人计划 404 NOT_FOUND，非货主角色访问已存在计划 403 FORBIDDEN。",
    "批次与流水读取：GET /api/batches 支持 inboundOrderId 筛选，GET /api/stock-ledger 支持 batchId 筛选，均返回 {items,page,pageSize,total}。列表按角色范围过滤，不返回不可见数据；批次 expired 由 now > expiryDate 计算，expiryDate 当天仍为 false。",
    "日期与业务时间：所有 service 与 handle_request 均接受 now 参数；未传 now 时读取 APP_NOW，未设置时使用服务器当前日期。收货校验 productionDate 不得晚于当前业务日期，expiryDate 不得早于 productionDate；createdAt、updatedAt、occurredAt 的日期部分使用当前业务日期。收货不主动因 expiryDate 早于业务日期而拦截，过期由查询和下游惰性标记。",
    "错误协议：DomainError 携带 status_code、code、message；错误响应体固定为 {\"code\": string, \"message\": string}。本模块使用 VALIDATION_ERROR(400)、UNAUTHORIZED(401)、FORBIDDEN(403)、NOT_FOUND(404)、INVALID_STATE(409)、OVER_RECEIVE(409)、CANNOT_CANCEL(409)。已取消或已完成的计划再次收货返回 409 INVALID_STATE；planned/partially_received 超收返回 409 OVER_RECEIVE。",
    "鉴权与分发：src.api.m2.handle_request 只作为 M2 的唯一 HTTP 分发入口，src.app 鉴权后通过 actor 注入 {userId, role, ownerId, warehouseId}；独立测试可直接向 service 函数或 handle_request 传 actor。未传 actor 返回 401 UNAUTHORIZED。create 引用的 warehouseId/skuId 不可见或不存在时按创建请求参数非法返回 400 VALIDATION_ERROR，不新增契约未列出的 404 状态。",
    "持久化与并发：所有读写使用 data_dir 下的 inbound_orders.json、batches.json、stock_ledger.json、audit_logs.json；写操作在单进程 RLock 内完成读改写，并使用临时文件加 os.replace 原子写入。所有公开入口接受 data_dir 与 now，独立测试不依赖工作区默认 data/，也不调用 chdir。",
    "跨模块字段：Batch.quantity、Batch.reserved、Batch.availableQuantity 与 StockLedgerEntry.delta/quantityAfter 保持库存不变量；入库流水 delta 之和等于批次 quantity。AllocationRelease 的字段集合精确为 {batchId, quantity, released}，满足冻结精确响应模型约束。"
  ]
}
```
