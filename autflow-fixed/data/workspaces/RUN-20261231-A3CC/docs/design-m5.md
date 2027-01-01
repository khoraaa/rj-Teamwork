# 「统一业务时间与过期检查」方案与接口设计

## 设计目标
给出「统一业务时间与过期检查」的接口、数据结构与错误码约定

## 设计要求
写 docs/design-m5.md：接口表、字段表、异常分支

## 验收条款
- 过期批次不能被分配：存在可用量 10 的未过期批次和可用量 10 的已过期批次，出库单数量 10 分配后只锁定未过期批次；已过期批次 reserved 保持 0。；验证：创建同仓同 SKU 两个批次各 quantity=10；将其中一个 expiryDate 早于 APP_NOW 并调用 GET /api/batches/{id} 触发 expired；创建数量 10 出库单并 POST allocate，断言 200、allocatedQuantity=10；GET 两个批次断言未过期批次 reserved=10，过期批次 reserved=0。
- 维护接口权限与响应：主管调用 POST /api/maintenance/expire-check 返回 200 且响应 expired 为整数并只标记本仓；管理员调用可标记全局；仓管员和货主调用返回 403；主管指定其他仓库调用返回 404 且其他仓批次状态不变。；验证：在两仓各准备一个过期候选批次；主管 A 调用 POST /api/maintenance/expire-check，body 为 warehouseId=A，断言 200 且响应 expired 为整数；主管 A 再以 warehouseId=B 调用，断言 404 且 GET B 仓批次 status 未变；管理员以 warehouseId=B 调用，断言 200；仓管员、货主各调用一次，断言 403。
- 重复过期检查幂等：同一批过期批次首次 POST /api/maintenance/expire-check 返回 expired=N，再次立即调用返回 expired=0 且不新增重复过期审计记录。；验证：准备 2 个业务日期晚于 expiryDate 的本仓批次；主管连续调用两次 POST /api/maintenance/expire-check，断言第一次响应 expired=2、第二次 expired=0；GET /api/audit-logs?action=EXPIRE_MARK&objectType=BATCH 断言两个批次各只有一条本次标记记录。
- 已锁定后到发货前过期默认不强制拦截：订单 allocated 并锁定 expiryDate=2025-01-31 的批次 2 件，随后以 APP_NOW=2025-02-01 调用 POST /api/outbound-orders/{id}/ship 返回 200，批次 quantity 减少 2、reserved 释放，订单 shipped。；验证：以 APP_NOW=2025-01-30 准备 expiryDate=2025-01-31 的批次 quantity=2 并创建数量 2 出库单，POST allocate 断言 200 且 status=allocated；重启或设置 APP_NOW=2025-02-01；直接 POST ship 断言 200、订单 shipped、批次 reserved=0 且 quantity=0。
- M5 模块的公开接口在独立测试中可完成核心行为（不启动应用服务）

## 结构化设计结果
```json
{
  "artifact": "design-v1",
  "endpoints": [
    {
      "id": "maintenance-expire-check",
      "method": "POST",
      "path": "/api/maintenance/expire-check",
      "success_status": 200,
      "error_statuses": [
        400,
        401,
        403,
        404
      ],
      "request": {
        "model": "ExpireCheckRequest",
        "fields": {
          "warehouseId": {
            "type": "string",
            "required": false,
            "description": "要执行过期检查的仓库 id。管理员省略时扫描全局；主管省略时默认其本仓；主管传入非本仓返回 404。"
          }
        }
      },
      "response": {
        "model": "ExpireCheckResponse",
        "fields": {
          "expired": {
            "type": "integer",
            "required": true,
            "description": "本次新标记为 expired 的批次数；重复调用为 0。"
          },
          "scanned": {
            "type": "integer",
            "required": true,
            "description": "本次作用域内扫描的批次数。"
          },
          "warehouseId": {
            "type": "string|null",
            "required": true,
            "description": "实际作用仓库 id；管理员全局扫描时为 null。"
          },
          "businessDate": {
            "type": "string",
            "required": true,
            "description": "本次检查使用的业务日期，格式 YYYY-MM-DD。"
          },
          "markedBatchIds": {
            "type": "array<string>",
            "required": true,
            "description": "本次新标记的批次 id 列表。"
          }
        }
      }
    }
  ],
  "entities": [
    {
      "name": "Batch",
      "kind": "entity",
      "fields": {
        "id": {
          "type": "string",
          "required": true
        },
        "warehouseId": {
          "type": "string",
          "required": true
        },
        "ownerId": {
          "type": "string",
          "required": true
        },
        "skuId": {
          "type": "string",
          "required": true
        },
        "quantity": {
          "type": "integer",
          "required": true
        },
        "reserved": {
          "type": "integer",
          "required": true
        },
        "expiryDate": {
          "type": "string",
          "required": true,
          "description": "格式 YYYY-MM-DD。"
        },
        "status": {
          "type": "string",
          "required": true,
          "description": "未过期批次状态由批次模块定义；M5 只把过期标记写为 expired。"
        },
        "frozen": {
          "type": "boolean",
          "required": false,
          "description": "盘点冻结标记；true 时不可分配。"
        },
        "frozenByCountTaskId": {
          "type": "string|null",
          "required": false,
          "description": "非空时视为盘点冻结；不可分配。"
        },
        "expiredAt": {
          "type": "string|null",
          "required": false
        },
        "expiredBy": {
          "type": "string|null",
          "required": false
        }
      }
    },
    {
      "name": "AuditLog",
      "kind": "entity",
      "fields": {
        "id": {
          "type": "string",
          "required": true
        },
        "action": {
          "type": "string",
          "required": true,
          "description": "过期标记固定为 EXPIRE_MARK。"
        },
        "objectType": {
          "type": "string",
          "required": true,
          "description": "过期标记固定为 BATCH。"
        },
        "objectId": {
          "type": "string",
          "required": true,
          "description": "批次 id。"
        },
        "actorId": {
          "type": "string",
          "required": true
        },
        "actorRole": {
          "type": "string",
          "required": true
        },
        "warehouseId": {
          "type": "string",
          "required": true
        },
        "occurredAt": {
          "type": "string",
          "required": true,
          "description": "格式 YYYY-MM-DDTHH:MM:SS，日期部分等于业务日期。"
        },
        "detail": {
          "type": "object",
          "required": true
        }
      }
    },
    {
      "name": "ExpireCheckRequest",
      "kind": "request",
      "fields": {
        "warehouseId": {
          "type": "string",
          "required": false
        }
      }
    },
    {
      "name": "ExpireCheckResponse",
      "kind": "response",
      "fields": {
        "expired": {
          "type": "integer",
          "required": true
        },
        "scanned": {
          "type": "integer",
          "required": true
        },
        "warehouseId": {
          "type": "string|null",
          "required": true
        },
        "businessDate": {
          "type": "string",
          "required": true
        },
        "markedBatchIds": {
          "type": "array<string>",
          "required": true
        }
      }
    },
    {
      "name": "LazyExpireResult",
      "kind": "service_result",
      "fields": {
        "expired": {
          "type": "integer",
          "required": true
        },
        "scanned": {
          "type": "integer",
          "required": true
        },
        "businessDate": {
          "type": "string",
          "required": true
        },
        "markedBatchIds": {
          "type": "array<string>",
          "required": true
        }
      }
    },
    {
      "name": "PreShipExpireResult",
      "kind": "service_result",
      "fields": {
        "expired": {
          "type": "integer",
          "required": true
        },
        "businessDate": {
          "type": "string",
          "required": true
        },
        "batchIds": {
          "type": "array<string>",
          "required": true
        }
      }
    },
    {
      "name": "M5Store",
      "kind": "storage",
      "fields": {
        "batches": {
          "type": "array<Batch>",
          "required": true
        },
        "warehouses": {
          "type": "array<object>",
          "required": true,
          "description": "仓库对象至少含 id。"
        },
        "auditLogs": {
          "type": "array<AuditLog>",
          "required": true
        }
      }
    },
    {
      "name": "ErrorResponse",
      "kind": "response",
      "fields": {
        "code": {
          "type": "string",
          "required": true
        },
        "message": {
          "type": "string",
          "required": true
        }
      }
    }
  ],
  "public_api": [
    "src.m5.service.resolve_business_date(now: str | None = None) -> str",
    "src.m5.service.is_expired(expiry_date: str, business_date: str) -> bool",
    "src.m5.service.is_batch_expired(batch: dict, business_date: str) -> bool",
    "src.m5.service.is_batch_allocatable(batch: dict, business_date: str) -> bool",
    "src.m5.service.filter_allocatable_batches(batches: list[dict], business_date: str) -> list[dict]",
    "src.m5.service.lazy_check_batch_expiry(data_dir: str, batch_id: str, *, now: str | None = None) -> dict",
    "src.m5.service.lazy_expire_batches_for_query(data_dir: str, *, warehouse_id: str | None = None, batch_ids: list[str] | None = None, now: str | None = None) -> dict",
    "src.m5.service.prepare_allocation_batches(data_dir: str, warehouse_id: str, sku_id: str, *, now: str | None = None) -> list[dict]",
    "src.m5.service.pre_ship_expire_check(data_dir: str, batch_ids: list[str], *, now: str | None = None) -> dict",
    "src.m5.service.expire_check(data_dir: str, actor_role: str, actor_id: str, actor_warehouse_id: str | None = None, warehouse_id: str | None = None, *, now: str | None = None) -> dict",
    "src.m5.models.ServiceError"
  ],
  "design_notes": [
    "对应 AC：统一业务时间。resolve_business_date 优先使用调用参数 now（测试注入），其次环境变量 APP_NOW，最后服务器当前日期；返回 YYYY-MM-DD。所有 M5 服务函数的 now 参数遵循同一优先级；审计 occurredAt 的日期部分等于该业务日期，格式 YYYY-MM-DDTHH:MM:SS。APP_NOW 非 YYYY-MM-DD 或可解析 ISO 日期时，服务函数抛 ServiceError(400, VALIDATION_ERROR)；纯函数 resolve_business_date 可抛 ValueError。",
    "对应 AC：过期规则。is_expired(expiry_date, business_date) 仅当 business_date > expiry_date 返回 True，expiryDate 当天仍可用。is_batch_expired 使用批次 expiryDate；is_batch_allocatable 还排除 status=expired、frozen=True、frozenByCountTaskId 非空、quantity-reserved<=0 的批次，且不修改 reserved。",
    "对应 AC：过期批次不能被分配。prepare_allocation_batches(data_dir, warehouse_id, sku_id, now) 读取 data_dir/data.json，对同仓同 SKU 的过期候选惰性标记并写 EXPIRE_MARK 审计，再用 filter_allocatable_batches 过滤后返回可分配批次列表；过期批次保持原 reserved（验收场景中为 0）且不进入返回列表。接口层 POST /api/outbound-orders/{id}/allocate 只能调用该函数获取候选批次。",
    "对应 AC：查询时惰性触发。GET /api/batches/{id} 在完成对象级隔离与存在性校验后调用 lazy_check_batch_expiry(data_dir, batch_id, now)，返回批次 dict；若业务日期晚于 expiryDate 且 status 非 expired，则置 status=expired、expiredAt、expiredBy，并写一条 EXPIRE_MARK 审计；否则原样返回。GET /api/batches 列表查询前调用 lazy_expire_batches_for_query，按 warehouse_id 或 batch_ids 范围触发，返回 LazyExpireResult 对应 dict。越权请求不得调用服务函数，避免产生越权副作用。",
    "对应 AC：发货前惰性触发且默认不强制拦截。POST /api/outbound-orders/{id}/ship 开始时调用 pre_ship_expire_check(data_dir, batch_ids, now)；该函数只标记过期并返回 PreShipExpireResult 对应 dict，对已过期批次不抛异常、不阻止发货；发货模块继续扣减 quantity、释放 reserved。",
    "对应 AC：维护接口权限与响应。expire_check(data_dir, actor_role, actor_id, actor_warehouse_id, warehouse_id, now) 仅允许 admin/supervisor。supervisor 未传 warehouse_id 时默认 actor_warehouse_id；传入其他仓库返回 ServiceError(404, NOT_FOUND) 且不写数据。admin 未传 warehouse_id 时全局扫描；传入则校验仓库存在，不存在返回 404。warehouse_keeper/owner 返回 ServiceError(403, FORBIDDEN)。actor_id 为空返回 ServiceError(401, UNAUTHORIZED)。warehouseId 非字符串或空串返回 ServiceError(400, VALIDATION_ERROR)。成功返回 {expired, scanned, warehouseId, businessDate, markedBatchIds}。",
    "对应 AC：重复过期检查幂等。标记条件为批次在作用域内、status != expired 且 business_date > expiryDate。仅当 status 从非 expired 变为 expired 时写入一条 auditLogs 记录：action=EXPIRE_MARK、objectType=BATCH、objectId=批次 id、actorId、actorRole、warehouseId、occurredAt、detail 含 expiryDate/businessDate/trigger。若已存在同 action/objectType/objectId 的 EXPIRE_MARK 记录则不重复写。第二次立即调用时批次 status 已是 expired，返回 expired=0。",
    "对应 AC：库存不变量。M5 所有函数只修改批次 status/expiredAt/expiredBy 或追加审计，不修改 quantity/reserved；不提供直接改数量入口。过滤函数只读。因此 quantity>=reserved>=0、availableQuantity=quantity-reserved 及流水 delta 和不变量不受影响，任何查询不产生负库存。",
    "对应 AC：统一错误结构。服务层失败抛 src.m5.models.ServiceError，属性含 status_code、code、message；接口层统一转为 JSON {code, message}。维护接口错误码固定：400 VALIDATION_ERROR、401 UNAUTHORIZED、403 FORBIDDEN、404 NOT_FOUND。lazy_check_batch_expiry 找不到批次抛 404 NOT_FOUND；lazy_expire_batches_for_query 与 pre_ship_expire_check 对不存在批次 id 忽略，不抛异常，保证查询与发货不因已删除引用中断。",
    "存储与并发：M5 使用 data_dir/data.json 单一 JSON，顶层至少包含 batches、warehouses、auditLogs 数组；文件缺失时按空数组处理。写入采用临时文件加 os.replace 原子替换，模块级 RLock 将过期标记与审计写入串行化。所有读写函数均接受 data_dir 与 now，独立测试通过临时 data_dir 注入数据，不依赖工作区默认 data/，不 monkeypatch.chdir。",
    "接口层调用约束：接口层只能调用本 public_api 列出的函数，不得猜测 handle_* 或自造内部入口。GET /api/batches/{id} 先隔离再调用 lazy_check_batch_expiry；GET /api/batches 调用 lazy_expire_batches_for_query；POST allocate 调用 prepare_allocation_batches；POST ship 调用 pre_ship_expire_check；POST /api/maintenance/expire-check 调用 expire_check 并捕获 ServiceError 转为固定错误响应。M5 不提供 HTTP 最终分发入口，唯一应用入口仍为 src.app:create_app。",
    "对应验收逐条对齐：验收 1 由 prepare_allocation_batches/filter_allocatable_batches/is_batch_allocatable 满足；验收 2 由 expire_check 的角色与仓库范围校验满足；验收 3 由 expire_check 的幂等标记与 EXPIRE_MARK 审计去重满足；验收 4 由 pre_ship_expire_check 只标记不拦截满足；独立测试可通过 data_dir 与 now 直接调用上述公开函数验证核心行为，无需启动应用服务。"
  ]
}
```
