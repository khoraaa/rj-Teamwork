# 「出库单与 FEFO 分配」方案与接口设计

## 设计目标
给出「出库单与 FEFO 分配」的接口、数据结构与错误码约定

## 设计要求
写 docs/design-fefo.md：接口表、字段表、异常分支

## 验收条款
- 货主调用 POST /api/outbound-orders 创建单 SKU、单仓库、指定数量的出库单返回 201 且状态 created；随后调用 POST /api/outbound-orders/{id}/allocate 返回 200，响应体含 status 与 allocatedQuantity：可用库存充足时 status=allocated 且 allocatedQuantity=quantity；可用库存不足但大于 0 时 status=partially_allocated 且 allocatedQuantity=可用总量；可用库存为 0 时仍返回 200、status=created 且 allocatedQuantity=0（不产生任何 allocation 记录）。；验证：以货主令牌 POST /api/outbound-orders，body 含 warehouseId、skuId、quantity=5；断言 201、status=created；调用 POST /api/outbound-orders/{id}/allocate，断言 200，后续 GET /api/outbound-orders/{id} 的 status 为 created、partially_allocated 或 allocated 之一且 allocatedQuantity 为整数。
- FEFO 顺序正确：同仓同 SKU 三个可用批次到期日 2025-01-10、2025-01-20、2025-06-01，可用量分别 5、10、10；创建数量 12 的出库单并分配后状态 allocated，锁定第一批 5、第二批 7，第三个批次锁定量 0。；验证：准备上述三批库存（reserved=0）；创建数量 12 的出库单并 POST allocate；断言 200、订单 status=allocated、allocatedQuantity=12；调用 GET /api/outbound-orders/{id} 读取 allocations，断言按 expiryDate 升序且锁定数量依次为 5、7；调用 GET /api/batches/{第一批id} 断言 reserved=5，第三批 reserved=0。
- 库存不足默认允许部分锁定：可用总量 12 时创建数量 20 的出库单并分配返回 200、状态 partially_allocated、allocatedQuantity=12、未分配 8；再次分配返回 200 且不超锁；补入可用库存 8 后再次分配变为 allocated。allocations 数组元素形状固定为 {batchId, quantity, released}；唯一约束为 (orderId, batchId) 唯一：再次分配时对已有批次累加 quantity（更新原记录，不新增重复记录），不修改历史 released 记录；同一批次的有效记录（released=false）数量之和等于该批次当前 reserved。AC-3.2 验证中「读取 allocations 断言按 expiryDate 升序且锁定数量依次为 5、7」按此口径判定：每个批次仅一条有效记录，quantity 分别为 5 和 7。；验证：验证步骤（可直接执行）：①准备同仓同 SKU 可用批次，可用总量合计 12（reserved=0）；②以货主令牌 POST /api/outbound-orders 创建 quantity=20 的出库单，断言 201、status=created；③调用 POST /api/outbound-orders/{id}/allocate，断言 200、响应 status=partially_allocated、allocatedQuantity=12；④GET /api/outbound-orders/{id}，断言未分配数量为 8（quantity-allocatedQuantity=8）；⑤再次调用 POST allocate，断言 200 且 allocatedQuantity 仍为 12（不超锁）；⑥补入可用库存 8（新增批次或增加可用量），再次调用 POST allocate，断言 200、status=allocated、allocatedQuantity=20；⑦GET /api/outbound-orders/{id} 读取 allocations，断言每个元素含 batchId、quantity、released 三个字段，同一 batchId 仅一条有效记录（released=false），且各批次有效记录 quantity 之和等于该批次当前 reserved。；探针：`可执行验证步骤：①准备同仓同 SKU 可用批次，可用总量=12（reserved=0）；②货主令牌 POST /api/outbound-orders 创建 quantity=20 的出库单，断言 201、status=created；③POST /api/outbound-orders/{id}/allocate，断言 200、响应 status=partially_allocated、allocatedQuantity=12；④GET /api/outbound-orders/{id}，断言 allocatedQuantity=12、未分配=8，allocations 每条含 {batchId, quantity, released} 且 released=false 的有效记录 quantity 之和=12；⑤再次 POST allocate，断言 200 且 allocatedQuantity 仍为 12（不超锁），allocations 中同一 batchId 仅一条有效记录（quantity 累加而非新增重复行）；⑥补入可用库存 8（新增批次或释放 reserved），再次 POST allocate，断言 200、status=allocated、allocatedQuantity=20；⑦GET /api/batches 断言各批次 reserved 之和=20 且`
- 已 allocated 的订单再次 POST /api/outbound-orders/{id}/allocate 返回 409 且 code=INVALID_STATE；过期批次和盘点冻结批次不参与分配。盘点冻结的判定依据为批次字段 frozen=true：POST /api/count-tasks 创建盘点任务时，对任务范围内 reserved>0 的批次置 frozen=true（若任务范围内存在 reserved>0 批次，按 API-28 直接返回 409 BATCH_LOCKED 且不创建任务、不置 frozen）；任务提交/审批完成后置回 false；GET /api/batches 返回 frozen 字段；分配时排除 status=expired 或 frozen=true 的批次。；验证：准备一个 allocated 订单，调用 POST allocate 断言 409、code=INVALID_STATE；另准备一个 status=expired 批次和一个处于盘点冻结的可用批次，创建新出库单并 POST allocate，断言 200 且 GET 订单 allocations 不含这两个批次 id。
- 并发分配不超卖：同一批次可用量 5，10 个不同出库单各数量 1 并发调用 POST /api/outbound-orders/{id}/allocate，所有响应不为 500，批次 reserved 不超过 5，总锁定数量不超过 5，可用量不小于 0。；验证：准备单批次 quantity=5、reserved=0；创建 10 个数量为 1 的不同出库单；并发发送 10 个 POST allocate；断言所有状态码属于 200 或 409；GET 批次断言 quantity=5、reserved<=5、quantity-reserved>=0；汇总所有订单 allocatedQuantity 断言等于 5。
- 同一出库单并发分配最多一个成功：对同一 created 或 partially_allocated 订单同时发送 2 个 POST /api/outbound-orders/{id}/allocate，响应状态集合为 200 与 409，只新增一组分配记录。；验证：准备可用批次与一个数量 5 的出库单；并发发送 2 个 POST allocate；断言状态码排序后为 200 和 409；GET 订单断言 allocatedQuantity<=5 且 allocations 中同一批次只出现一条有效记录。
- M3 模块的公开接口在独立测试中可完成核心行为（不启动应用服务）

## 结构化设计结果
```json
{
  "artifact": "design-v1",
  "endpoints": [
    {
      "id": "POST /api/outbound-orders",
      "method": "POST",
      "path": "/api/outbound-orders",
      "success_status": 201,
      "error_statuses": [
        400,
        401,
        403
      ],
      "request": {
        "auth": "需要 Bearer 令牌；actor.role 必须为 owner",
        "body": {
          "warehouseId": {
            "type": "string",
            "required": true,
            "description": "单仓出库的仓库 id"
          },
          "skuId": {
            "type": "string",
            "required": true,
            "description": "单 SKU 出库的 SKU id"
          },
          "quantity": {
            "type": "integer",
            "required": true,
            "minimum": 1,
            "description": "出库数量"
          }
        }
      },
      "response": {
        "status": 201,
        "body": "OutboundOrder JSON：{id, ownerId, warehouseId, skuId, quantity, status='created', allocatedQuantity=0, allocations=[], createdAt}"
      }
    },
    {
      "id": "GET /api/outbound-orders",
      "method": "GET",
      "path": "/api/outbound-orders",
      "success_status": 200,
      "error_statuses": [
        401
      ],
      "request": {
        "auth": "需要 Bearer 令牌",
        "query": {
          "page": {
            "type": "integer",
            "required": false,
            "default": 1
          },
          "pageSize": {
            "type": "integer",
            "required": false,
            "default": 20
          },
          "status": {
            "type": "string",
            "required": false
          },
          "warehouseId": {
            "type": "string",
            "required": false
          },
          "skuId": {
            "type": "string",
            "required": false
          }
        }
      },
      "response": {
        "status": 200,
        "body": "分页对象：{items: OutboundOrder[], page: integer, pageSize: integer, total: integer}；按角色过滤：owner 仅本人，supervisor/clerk 仅本仓，admin 全局"
      }
    },
    {
      "id": "GET /api/outbound-orders/{id}",
      "method": "GET",
      "path": "/api/outbound-orders/{id}",
      "success_status": 200,
      "error_statuses": [
        401,
        404
      ],
      "request": {
        "auth": "需要 Bearer 令牌",
        "path": {
          "id": {
            "type": "string",
            "required": true,
            "description": "出库单 id"
          }
        }
      },
      "response": {
        "status": 200,
        "body": "OutboundOrder JSON：{id, ownerId, warehouseId, skuId, quantity, status, allocatedQuantity, allocations, createdAt}；allocations 元素严格为 {batchId, quantity, released}，按批次 expiryDate 升序再按 batchId 升序排列"
      }
    },
    {
      "id": "POST /api/outbound-orders/{id}/allocate",
      "method": "POST",
      "path": "/api/outbound-orders/{id}/allocate",
      "success_status": 200,
      "error_statuses": [
        401,
        403,
        404,
        409
      ],
      "request": {
        "auth": "需要 Bearer 令牌；actor.role 必须为 owner 且为该出库单货主",
        "path": {
          "id": {
            "type": "string",
            "required": true,
            "description": "出库单 id"
          }
        },
        "body": {}
      },
      "response": {
        "status": 200,
        "body": "OutboundOrder JSON：至少包含 status 与 allocatedQuantity；同时返回 id, ownerId, warehouseId, skuId, quantity, allocations, createdAt。可用量充足 status='allocated'；部分锁定 status='partially_allocated'；可用量为 0 时 status='created' 且 allocatedQuantity=0、allocations 不新增记录"
      }
    }
  ],
  "entities": [
    {
      "name": "Allocation",
      "fields": {
        "batchId": "string",
        "quantity": "integer",
        "released": "boolean"
      },
      "notes": "出库单响应 allocations 数组的元素精确键集合；不可增加或删除字段"
    },
    {
      "name": "OutboundAllocationRecord",
      "fields": {
        "orderId": "string",
        "batchId": "string",
        "quantity": "integer",
        "released": "boolean"
      },
      "unique": [
        "orderId",
        "batchId"
      ],
      "notes": "持久化分配记录；同一 (orderId,batchId) 唯一；再次分配对 released=false 的已有记录累加 quantity，不新增重复行；released=true 的历史记录不修改；同一批次所有 released=false 记录 quantity 之和等于该批次当前 reserved"
    },
    {
      "name": "OutboundOrder",
      "fields": {
        "id": "string",
        "ownerId": "string",
        "warehouseId": "string",
        "skuId": "string",
        "quantity": "integer",
        "status": "string",
        "allocatedQuantity": "integer",
        "allocations": "array<Allocation>",
        "createdAt": "string"
      },
      "status_enum": [
        "created",
        "partially_allocated",
        "allocated",
        "picked",
        "packed",
        "shipped",
        "cancelled"
      ],
      "notes": "本模块创建 created；allocate 仅允许 created 或 partially_allocated 进入，状态只能变为 created/partially_allocated/allocated；allocated 再次分配返回 409 INVALID_STATE"
    },
    {
      "name": "Batch",
      "fields": {
        "id": "string",
        "warehouseId": "string",
        "skuId": "string",
        "quantity": "integer",
        "reserved": "integer",
        "expiryDate": "string",
        "status": "string",
        "frozen": "boolean"
      },
      "notes": "分配只读依赖；availableQuantity=quantity-reserved；排除 status=expired 或 frozen=true；业务日期晚于 expiryDate 才过期，expiryDate 当天仍可用；分配后 reserved 增加，满足 quantity>=reserved>=0"
    },
    {
      "name": "ErrorResponse",
      "fields": {
        "code": "string",
        "message": "string"
      },
      "notes": "所有错误响应统一 JSON 外壳；400 VALIDATION_ERROR，401 UNAUTHORIZED，403 FORBIDDEN，404 NOT_FOUND，409 INVALID_STATE（本模块分配冲突/非法状态）"
    }
  ],
  "public_api": [
    "src.api.fefo.handle_request(request: dict, data_dir: str | None = None, now: str | None = None) -> dict",
    "src.fefo.service.create_outbound_order(actor: dict, warehouse_id: str, sku_id: str, quantity: int, *, data_dir: str | None = None, now: str | None = None) -> dict",
    "src.fefo.service.list_outbound_orders(actor: dict, *, data_dir: str | None = None, now: str | None = None, page: int = 1, page_size: int = 20, status: str | None = None, warehouse_id: str | None = None, sku_id: str | None = None) -> dict",
    "src.fefo.service.get_outbound_order(order_id: str, actor: dict, *, data_dir: str | None = None, now: str | None = None) -> dict",
    "src.fefo.service.allocate_outbound_order(order_id: str, actor: dict, *, data_dir: str | None = None, now: str | None = None) -> dict",
    "src.fefo.models.FefoError"
  ],
  "design_notes": [
    "设计文档摘要（对应 docs/design-fefo.md 的接口表）：POST /api/outbound-orders 创建单 SKU 单仓出库单，成功 201，错误 400/401/403；GET /api/outbound-orders 分页列表，成功 200，错误 401；GET /api/outbound-orders/{id} 详情，成功 200，错误 401/404；POST /api/outbound-orders/{id}/allocate 分配，成功 200，错误 401/403/404/409。唯一启动入口仍为 src.app:create_app；本模块不另造启动命令。",
    "字段约定：POST 创建 body 必填 warehouseId:string、skuId:string、quantity:integer>=1；ownerId 从令牌 actor 派生，不接受客户端传入。OutboundOrder 返回 id、ownerId、warehouseId、skuId、quantity、status、allocatedQuantity、allocations、createdAt。allocations 元素固定为 {batchId, quantity, released}，不得增删字段。",
    "分配算法：仅当订单状态为 created 或 partially_allocated 时执行；读取同 warehouseId、同 skuId 的批次，排除 status=expired 或 frozen=true，并惰性按业务日期判断 expiryDate：业务日期晚于 expiryDate 视为过期，expiryDate 当天仍可用。可用量 availableQuantity=quantity-reserved，仅取 availableQuantity>0 的批次，按 expiryDate 升序、batchId 升序依次锁定，直到满足剩余未分配数量或无可分配批次。",
    "状态与数量：分配前 allocatedQuantity 为所有 released=false 分配记录数量之和；每次锁定 batch.reserved+=take、订单 allocatedQuantity+=take。若锁定后 allocatedQuantity=0 则保持 created；0<allocatedQuantity<quantity 则为 partially_allocated；allocatedQuantity=quantity 则为 allocated。可用量为 0 时对 created 订单仍返回 200、status=created、allocatedQuantity=0，且不产生任何 allocation 记录。已 allocated 订单再次 allocate 返回 409 INVALID_STATE；其他非 created/partially_allocated 状态也返回 409 INVALID_STATE。",
    "唯一约束与重试：OutboundAllocationRecord 以 (orderId,batchId) 唯一；对同一批次再次分配时，若已有 released=false 记录则累加其 quantity，不新增重复记录；released=true 的历史记录不可修改。部分锁定后再次分配只补充不足部分，不超锁。若因订单已取消/发货而存在 released=true 记录，则状态校验先返回 409 INVALID_STATE，不新增或修改该组合。",
    "对象级隔离与权限：actor 形如 {id, role, ownerId, warehouseId}。create 与 allocate 仅允许 owner；非 owner 角色对已存在订单调用 allocate 返回 403 FORBIDDEN。owner 访问或分配他人出库单返回 404 NOT_FOUND；supervisor/clerk 访问非本仓出库单返回 404 NOT_FOUND。GET 列表按角色过滤：owner 仅本人、supervisor/clerk 仅本仓、admin 全局。未携带有效 actor 返回 401 UNAUTHORIZED。",
    "错误处理：所有错误响应为 JSON {code, message}。400 code=VALIDATION_ERROR（创建时 body 缺字段、quantity 非正整数、warehouseId/skuId 不存在等）；401 code=UNAUTHORIZED；403 code=FORBIDDEN（角色不匹配但对象存在或不允许该角色执行动作）；404 code=NOT_FOUND（不存在或对象级越权隔离）；409 code=INVALID_STATE（已 allocated 再次分配、非法状态分配、同一订单并发分配冲突）。本模块不生成 OVER_RECEIVE、CANNOT_CANCEL、BATCH_LOCKED；冻结批次在分配中直接排除，不返回冲突。",
    "并发与持久化：单进程内按 data_dir 使用可重入锁串行化库存更新；分配时在锁内重新读取共享 JSON 状态，更新 reserved、订单与分配记录后原子写入（临时文件+os.replace），不产生 .tmp 残留。不同订单并发分配同一批次时串行扣减可用量，不超卖，库存不足返回 200 而非 500。同一订单并发 allocate 使用非阻塞订单级锁，只有一个请求成功，其余返回 409 INVALID_STATE；顺序重试 partially_allocated 订单仍可 200。",
    "服务层与接口层：src.api.fefo.handle_request 是模块唯一分发入口，只调用 public_api 中声明的 service 函数，不另造 handle_*_request 私有入口。service 函数与 handle_request 均接受可选 data_dir 与 now，便于独立测试注入临时数据和固定业务日期；未传 now 时优先 APP_NOW，再回退服务器日期，格式 YYYY-MM-DD。service 成功返回可 JSON 化 dict，失败抛出 FefoError；handle_request 捕获并转换为统一错误响应。",
    "验收对齐：AC-M3-01 由 POST /api/outbound-orders 返回 201/status=created，以及 POST /api/outbound-orders/{id}/allocate 返回 200 且含 status、allocatedQuantity 满足；可用量为 0 时返回 200、created、0 且无 allocation。AC-M3-02 由 allocate 的 FEFO 排序、部分锁定、唯一 (orderId,batchId) 累加、allocations 固定三字段与同一批次有效记录数量之和等于 reserved 满足。AC-M3-03 由 allocated 再次分配 409 INVALID_STATE、排除 expired 与 frozen=true 批次满足。AC-M3-04 由全局串行锁与原子写保证不超卖且不返回 500。AC-M3-05 由订单级非阻塞锁保证同一订单并发响应为 200 与 409 且仅一组分配记录。",
    "缺口与边界：本模块只覆盖出库单创建、查询和 FEFO 分配；cancel、pick、pack、ship 属于后续履约流转模块，本设计不提供对应端点，也不修改其状态机。本模块不写库存流水（分配只改变 reserved，不改变物理 quantity）；发货扣减数量与流水的实现由后续模块完成。固定数据文件中的仓库、货主、SKU、批次由其他模块维护，本模块只按字段约定读取并更新待分配批次的 reserved 与出库分配记录。"
  ]
}
```
