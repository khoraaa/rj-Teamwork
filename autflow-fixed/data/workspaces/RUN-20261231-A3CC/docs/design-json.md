# 「本地 JSON 持久化与单进程并发安全」方案与接口设计

## 设计目标
给出「本地 JSON 持久化与单进程并发安全」的接口、数据结构与错误码约定

## 设计要求
写 docs/design-json.md：接口表、字段表、异常分支

## 验收条款
- 库存文件不出现负数量：在并发分配、发货、取消与盘点审批混合操作后，数据文件与 GET /api/batches 中所有批次 quantity>=reserved>=0。；验证：准备多批次和多订单，并发执行 allocate、ship、cancel 与 count approve 混合请求；等待完成后读取 DATA_FILE 中 batches 数组并调用 GET /api/batches?page=1&pageSize=500，分别断言每条 quantity>=reserved 且 reserved>=0；存在任一负值即失败。
- M10 模块的公开接口在独立测试中可完成核心行为（不启动应用服务）

## 结构化设计结果
```json
{
  "artifact": "design-v1",
  "endpoints": [],
  "entities": [
    {
      "name": "BatchRecord",
      "fields": {
        "id": "string",
        "batchNo": "string",
        "warehouseId": "string",
        "ownerId": "string",
        "skuId": "string",
        "quantity": "integer",
        "reserved": "integer",
        "expiryDate": "string (YYYY-MM-DD)",
        "frozen": "boolean",
        "receivedAt": "string (YYYY-MM-DD)",
        "createdAt": "string (YYYY-MM-DD)",
        "updatedAt": "string (YYYY-MM-DD)"
      },
      "required": [
        "id",
        "batchNo",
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
      "name": "LedgerEntry",
      "fields": {
        "id": "string",
        "batchId": "string",
        "delta": "integer",
        "type": "string",
        "occurredAt": "string (YYYY-MM-DD)",
        "refType": "string",
        "refId": "string",
        "operatorId": "string",
        "warehouseId": "string",
        "ownerId": "string",
        "note": "string"
      },
      "required": [
        "id",
        "batchId",
        "delta",
        "type",
        "occurredAt"
      ]
    },
    {
      "name": "JsonStoreData",
      "fields": {
        "version": "integer",
        "updatedAt": "string (YYYY-MM-DD)",
        "warehouses": "array",
        "owners": "array",
        "skus": "array",
        "accounts": "array",
        "inboundOrders": "array",
        "outboundOrders": "array",
        "batches": "array<BatchRecord>",
        "allocations": "array",
        "countTasks": "array",
        "stockLedger": "array<LedgerEntry>",
        "auditLogs": "array",
        "sessions": "array"
      },
      "required": [
        "version",
        "batches",
        "stockLedger"
      ]
    },
    {
      "name": "AllocationResult",
      "fields": {
        "batchId": "string",
        "quantity": "integer",
        "released": "integer"
      },
      "required": [
        "batchId",
        "quantity",
        "released"
      ]
    },
    {
      "name": "ErrorResponse",
      "fields": {
        "code": "string",
        "message": "string"
      },
      "required": [
        "code",
        "message"
      ]
    }
  ],
  "public_api": [
    "src.json.models.BatchRecord",
    "src.json.models.LedgerEntry",
    "src.json.models.JsonStoreData",
    "src.json.models.AllocationResult",
    "src.json.models.JsonStoreError",
    "src.json.models.JsonValidationError",
    "src.json.models.JsonIntegrityError",
    "src.json.models.JsonStorageError",
    "src.json.service.resolve_data_file(data_file: str | None = None) -> str",
    "src.json.service.create_default_store(now: str | None = None) -> dict",
    "src.json.service.ensure_store(data_file: str | None = None, now: str | None = None) -> dict",
    "src.json.service.read_store(data_file: str | None = None) -> dict",
    "src.json.service.write_store(data: dict, data_file: str | None = None) -> None",
    "src.json.service.transaction(mutator: Callable[[dict], dict], data_file: str | None = None, now: str | None = None) -> dict",
    "src.json.service.validate_store(data: dict) -> None",
    "src.json.service.atomic_write_json(path: str, data: dict) -> None",
    "src.json.service.read_json_file(path: str) -> dict",
    "src.json.service.list_batches(data_file: str | None = None) -> list[dict]",
    "src.api.json.success_response(data: dict, status: int = 200) -> tuple[int, dict]",
    "src.api.json.error_response(code: str, message: str, status: int) -> tuple[int, dict]",
    "src.api.json.parse_json_body(raw_body: bytes | str | None) -> dict"
  ],
  "design_notes": [
    "范围与路由：本模块不新增、不占用冻结 HTTP 路由，endpoints 为空；不提供 HTTP handler，HTTP 分发统一由 src.app:create_app 完成。src/api/json.py 只提供 JSON 响应体拼装与请求体解析辅助，不猜测业务路由。M10 独立测试只能通过带 data_file 与 now 的 src.json.service 公开入口验证数据行为，不启动应用服务、不依赖工作区默认 data/、不 monkeypatch.chdir；对应验收条款“M10 模块的公开接口在独立测试中可完成核心行为（不启动应用服务）”。",
    "数据文件解析：resolve_data_file 的优先级为显式 data_file 参数 > 环境变量 DATA_FILE > 默认 data/app_data.json，并返回绝对路径。create_default_store 生成 JsonStoreData 默认根结构，updatedAt 取 now 参数、否则 APP_NOW、否则服务器当前日期，格式 YYYY-MM-DD；设计不写死任何具体日期。",
    "数据文件字段：根对象保留 version、updatedAt、warehouses、owners、skus、accounts、inboundOrders、outboundOrders、batches、allocations、countTasks、stockLedger、auditLogs、sessions；额外键可保留。batches 每项为 BatchRecord，quantity 与 reserved 为整数；stockLedger 每项为 LedgerEntry，delta 为整数，occurredAt 的日期部分使用统一业务日期。",
    "单进程并发与事务：按数据文件绝对路径维护全局 threading.RLock。transaction 的固定流程为：加锁 -> ensure_store 读取或创建默认文件 -> 调用 mutator(store) -> 设置 updatedAt -> validate_store -> atomic_write_json -> 返回 mutator 返回的 dict。mutator 必须原地修改传入 store，并返回可 JSON 化的 dict 作为调用结果；事务提交的是 store。mutator 抛异常或校验失败时不落盘。read_store 与 write_store 也在同一把路径锁下执行，保证单进程内库存更新串行化。",
    "原子写入：atomic_write_json 在目标文件同目录创建临时文件，写入 JSON 后 flush/fsync，再用 os.replace 原子替换目标文件，finally 中删除仍存在的临时文件；正常或异常路径均不留下 .tmp 残留。实现只使用 Python 标准库，不连接真实数据库、消息队列、对象存储、第三方 WMS/ERP/物流接口或条码硬件。",
    "不变量校验：validate_store 检查 data 为 dict、batches 为 list、stockLedger 为 list；逐批检查 quantity 与 reserved 均为非 bool 整数且 quantity >= reserved >= 0；对存在至少一条 stockLedger 记录的批次，按 batchId 汇总 delta 必须等于该批次 quantity。违反时抛出 JsonIntegrityError，其 code=INVALID_STATE、status=409，文件不写入；读取到损坏文件时同样拒绝返回负库存。",
    "错误分支与返回结构：JsonValidationError 映射 400 且 code=VALIDATION_ERROR；JsonIntegrityError 映射 409 且 code=INVALID_STATE；JsonStorageError 用于文件不可读/不可写等存储故障，status=500、code=STORAGE_ERROR；JsonStoreError 为公共基类。error_response 返回 (status, {\"code\": code, \"message\": message})，success_response 返回 (status, data)，创建 201、动作 200 由调用方传入。401/403/404 的固定 code UNAUTHORIZED/FORBIDDEN/NOT_FOUND 由鉴权与路由层使用；本模块不新增冻结契约未列出的 400/401/403/404/409 状态码。",
    "验收条款对齐 1（库存文件不出现负数量）：并发分配、发货、取消与盘点审批混合操作必须通过 transaction 提交到同一 DATA_FILE；事务内 validate_store 在任何写入前拒绝 quantity<reserved 或 reserved<0 的状态。测试读取 DATA_FILE 中 batches 数组并调用 GET /api/batches?page=1&pageSize=500 后，分别断言每条 quantity>=reserved 且 reserved>=0；本模块保证数据文件与批次查询读取的是同一原子写入结果。",
    "验收条款对齐 2（M10 公开接口独立完成核心行为）：独立测试使用 resolve_data_file、create_default_store、ensure_store、read_store、write_store、transaction、validate_store、atomic_write_json、read_json_file、list_batches，并显式传入临时 data_file 与固定 now；可验证原子写入、并发串行化、负库存拒绝与流水汇总不变量，无需启动 src.app:create_app。",
    "接口表：models 提供 BatchRecord、LedgerEntry、JsonStoreData、AllocationResult 与异常类型；service 提供路径解析、默认数据、读写、事务、校验、原子写、原始 JSON 读取与批次列表；api/json 提供 success_response、error_response、parse_json_body。所有函数签名、参数默认值与返回类型以 public_api 为准，接口层不得自造未声明的 handle_*_request 或依赖未声明的返回结构。"
  ]
}
```
