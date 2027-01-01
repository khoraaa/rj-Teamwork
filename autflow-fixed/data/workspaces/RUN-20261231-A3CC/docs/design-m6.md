# 「按批次盘点、录入与审批」方案与接口设计

## 设计目标
给出「按批次盘点、录入与审批」的接口、数据结构与错误码约定

## 设计要求
写 docs/design-m6.md：接口表、字段表、异常分支

## 验收条款
- 主管调用 POST /api/count-tasks 传入本仓多个 reserved=0 批次 id 返回 201，任务状态 counting，快照每个批次账面数量，批次被冻结且分配排除；若批次 reserved>0 返回 409 且不创建任务。；验证：准备本仓批次 A、B 均 reserved=0，批次 C reserved=1；主管 POST /api/count-tasks 传 batchIds=[A,B] 断言 201、status=counting、快照含 A 与 B 的 quantity；随后创建出库单并 POST allocate，断言 A、B 不被锁定；再 POST /api/count-tasks 传 batchIds=[C] 断言 409 且 code=BATCH_LOCKED，任务总数不增加。
- 盘点录入与提交：仓管员对本仓 review 前任务调用 POST /api/count-tasks/{id}/count 写入实盘数量返回 200，counting 阶段可多次覆盖；调用 POST /api/count-tasks/{id}/submit 返回 200 且状态 review；提交后再次调用 count 返回 409 且实盘不变。；验证：创建 counting 任务；仓管员 POST count 写实盘 8 断言 200，再写实盘 9 断言 200；POST submit 断言 200、GET 任务 status=review、实盘为 9；再次 POST count 写 10 断言 409、code=INVALID_STATE；GET 任务断言实盘仍为 9。
- 审批通过：主管对 review 任务调用 POST /api/count-tasks/{id}/approve 返回 200，任务 approved，批次数量更新为实盘，写差异调整流水并解除冻结；审批后再次修改或审批返回 409。；验证：准备批次 quantity=10 且盘点实盘 7；主管 POST approve 断言 200、GET 任务 status=approved；GET 批次断言 quantity=7、reserved=0、冻结解除且可被新出库单分配；GET /api/stock-ledger?batchId={id} 断言新增 delta=-3、refType=COUNT_TASK 的流水；再 POST count 与 approve 均断言 409。
- 驳回必须理由：主管 POST /api/count-tasks/{id}/reject 不带 reason 返回 400 且状态仍 review；带非空 reason 返回 200、状态 rejected、批次数量不变、解除冻结，后续审批或录入返回 409。；验证：准备 review 任务且批次 quantity=10、实盘 7；主管 POST reject 空 reason，断言 400、code=VALIDATION_ERROR、GET 任务 status=review；再 POST reject body 含 reason=盘错批次，断言 200、GET 任务 status=rejected、批次 quantity 仍 10、冻结解除；再 POST approve 断言 409。
- 并发审批只有一个成功：对同一 review 任务同时发送两个 POST /api/count-tasks/{id}/approve，断言一个 200、另一个 409，最终任务只有一个终态且批次只调整一次。；验证：准备 review 任务，批次 quantity=10、实盘 7；并发发送 2 个 POST approve；断言状态码排序为 200 和 409；GET 任务 status 为 approved 或 rejected；GET 批次 quantity 等于 7 或 10 之一；GET 库存流水该任务 refId 的调整流水至多一条非零 delta。
- 过期批次盘盈默认不恢复可用：过期批次盘点审批增加数量后，批次 status 仍 expired，出库分配仍不锁定该批次。；验证：准备 status=expired、quantity=5 的批次；主管创建盘点任务，仓管员录入实盘 8 并提交，主管 approve 断言 200；GET 批次断言 quantity=8 且 status=expired；创建同仓同 SKU 出库单数量 3 并 POST allocate，断言 allocations 不含该批次。

## 结构化设计结果
```json
{
  "artifact": "design-v1",
  "endpoints": [
    {
      "id": "count-tasks-create",
      "method": "POST",
      "path": "/api/count-tasks",
      "success_status": 201,
      "error_statuses": [
        400,
        401,
        403,
        404,
        409
      ],
      "request": {
        "headers": {
          "Authorization": "Bearer <token>（必填）"
        },
        "body": {
          "batchIds": {
            "type": "array[string]",
            "required": true,
            "nonEmpty": true,
            "description": "本仓待盘点批次 id；去重后按请求顺序快照"
          },
          "warehouseId": {
            "type": "string",
            "required": false,
            "description": "可省略；省略时取主管所属仓库。传入且非本仓按越权对象处理 404"
          }
        }
      },
      "response": {
        "status": 201,
        "model": "CountTask",
        "description": "返回创建后的盘点任务对象，status=counting；items 每项包含 batchId、snapshotQuantity、countedQuantity(null)、quantity、released(false)"
      }
    },
    {
      "id": "count-tasks-list",
      "method": "GET",
      "path": "/api/count-tasks",
      "success_status": 200,
      "error_statuses": [
        401
      ],
      "request": {
        "headers": {
          "Authorization": "Bearer <token>（必填）"
        },
        "query": {
          "page": {
            "type": "integer",
            "required": false,
            "default": 1
          },
          "pageSize": {
            "type": "integer",
            "required": false,
            "default": 20,
            "maximum": 1000
          },
          "status": {
            "type": "string",
            "required": false,
            "description": "counting/review/approved/rejected"
          },
          "warehouseId": {
            "type": "string",
            "required": false,
            "description": "管理员可用；主管/仓管员强制按本仓过滤"
          }
        }
      },
      "response": {
        "status": 200,
        "model": "CountTaskPage",
        "description": "{items:[CountTask], total, page, pageSize}；货主列表为空；不返回角色不可见数据"
      }
    },
    {
      "id": "count-tasks-get",
      "method": "GET",
      "path": "/api/count-tasks/{param}",
      "success_status": 200,
      "error_statuses": [
        401,
        404
      ],
      "request": {
        "headers": {
          "Authorization": "Bearer <token>（必填）"
        },
        "path": {
          "param": {
            "type": "string",
            "required": true,
            "description": "盘点任务 id"
          }
        }
      },
      "response": {
        "status": 200,
        "model": "CountTask",
        "description": "返回盘点任务对象；终态任务可附带 releasedBatches:[BatchRelease]"
      }
    },
    {
      "id": "count-tasks-count",
      "method": "POST",
      "path": "/api/count-tasks/{param}/count",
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
          "Authorization": "Bearer <token>（必填）"
        },
        "path": {
          "param": {
            "type": "string",
            "required": true,
            "description": "盘点任务 id"
          }
        },
        "body": {
          "batchId": {
            "type": "string",
            "required": false,
            "description": "任务仅一个批次时可省略；多批次时必须指定且属于任务"
          },
          "countedQuantity": {
            "type": "integer",
            "required": true,
            "minimum": 0,
            "description": "实盘数量；counting 阶段可多次覆盖"
          }
        }
      },
      "response": {
        "status": 200,
        "model": "CountTask",
        "description": "返回更新后的任务对象；对应 item.countedQuantity 更新"
      }
    },
    {
      "id": "count-tasks-submit",
      "method": "POST",
      "path": "/api/count-tasks/{param}/submit",
      "success_status": 200,
      "error_statuses": [
        401,
        403,
        404,
        409
      ],
      "request": {
        "headers": {
          "Authorization": "Bearer <token>（必填）"
        },
        "path": {
          "param": {
            "type": "string",
            "required": true,
            "description": "盘点任务 id"
          }
        },
        "body": {
          "description": "可为空对象或省略；忽略额外字段"
        }
      },
      "response": {
        "status": 200,
        "model": "CountTask",
        "description": "返回 status=review 的任务对象；所有批次必须已有 countedQuantity，否则 409 INVALID_STATE"
      }
    },
    {
      "id": "count-tasks-approve",
      "method": "POST",
      "path": "/api/count-tasks/{param}/approve",
      "success_status": 200,
      "error_statuses": [
        401,
        403,
        404,
        409
      ],
      "request": {
        "headers": {
          "Authorization": "Bearer <token>（必填）"
        },
        "path": {
          "param": {
            "type": "string",
            "required": true,
            "description": "盘点任务 id"
          }
        },
        "body": {
          "description": "可为空对象或省略；忽略额外字段"
        }
      },
      "response": {
        "status": 200,
        "model": "CountTask",
        "fields": {
          "releasedBatches": {
            "type": "array[BatchRelease]",
            "items": {
              "batchId": "string",
              "quantity": "integer",
              "released": "boolean"
            },
            "description": "每个批次释放冻结；审批通过时 quantity 为更新后的批次数量"
          }
        },
        "description": "任务 approved；批次 quantity=实盘，frozen=false，status 不因盘盈改为可用；有差异时写 COUNT_TASK 调整流水"
      }
    },
    {
      "id": "count-tasks-reject",
      "method": "POST",
      "path": "/api/count-tasks/{param}/reject",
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
          "Authorization": "Bearer <token>（必填）"
        },
        "path": {
          "param": {
            "type": "string",
            "required": true,
            "description": "盘点任务 id"
          }
        },
        "body": {
          "reason": {
            "type": "string",
            "required": true,
            "nonBlank": true,
            "description": "驳回理由；空或全空白返回 400 VALIDATION_ERROR，状态仍 review"
          }
        }
      },
      "response": {
        "status": 200,
        "model": "CountTask",
        "fields": {
          "releasedBatches": {
            "type": "array[BatchRelease]",
            "items": {
              "batchId": "string",
              "quantity": "integer",
              "released": "boolean"
            }
          }
        },
        "description": "任务 rejected；批次 quantity 不变，frozen=false；不写调整流水"
      }
    }
  ],
  "entities": [
    {
      "name": "CountTask",
      "storageKey": "countTasks",
      "description": "盘点任务，存储于共享 JSON 的 countTasks 数组",
      "fields": {
        "id": "string",
        "status": "string(counting|review|approved|rejected)",
        "warehouseId": "string",
        "batchIds": "array[string]",
        "items": "array[CountTaskItem]",
        "createdBy": "string",
        "createdAt": "string(YYYY-MM-DD)",
        "updatedAt": "string(YYYY-MM-DD)",
        "submittedAt": "string(YYYY-MM-DD)|null",
        "approvedAt": "string(YYYY-MM-DD)|null",
        "rejectedAt": "string(YYYY-MM-DD)|null",
        "rejectReason": "string|null"
      }
    },
    {
      "name": "CountTaskItem",
      "storageKey": "CountTask.items[]",
      "description": "任务批次快照与实盘；必须包含契约字段 batchId、quantity、released",
      "fields": {
        "batchId": "string",
        "snapshotQuantity": "integer",
        "countedQuantity": "integer|null",
        "quantity": "integer",
        "released": "boolean"
      }
    },
    {
      "name": "BatchRelease",
      "description": "审批/驳回响应中的批次释放信息，字段集合与契约响应模型一致",
      "fields": {
        "batchId": "string",
        "quantity": "integer",
        "released": "boolean"
      }
    },
    {
      "name": "CountTaskPage",
      "description": "盘点任务分页响应",
      "fields": {
        "items": "array[CountTask]",
        "total": "integer",
        "page": "integer",
        "pageSize": "integer"
      }
    },
    {
      "name": "Batch",
      "storageKey": "batches",
      "description": "本模块读取仓库/数量/预留并维护 frozen 与 quantity；不修改 status",
      "fields": {
        "id": "string",
        "warehouseId": "string",
        "ownerId": "string",
        "skuId": "string",
        "batchNo": "string",
        "quantity": "integer",
        "reserved": "integer",
        "status": "string",
        "expiryDate": "string",
        "frozen": "boolean",
        "createdAt": "string",
        "updatedAt": "string"
      }
    },
    {
      "name": "StockLedgerEntry",
      "storageKey": "stockLedger",
      "description": "库存流水；盘点审批差异写 refType=COUNT_TASK、refId=任务 id、delta=实盘-当前数量",
      "fields": {
        "id": "string",
        "batchId": "string",
        "warehouseId": "string",
        "skuId": "string",
        "delta": "integer",
        "refType": "string",
        "refId": "string",
        "occurredAt": "string(YYYY-MM-DD)",
        "operatorId": "string",
        "note": "string"
      }
    },
    {
      "name": "AuditLog",
      "storageKey": "auditLogs",
      "description": "盘点关键操作审计记录，occurredAt 日期部分等于业务日期",
      "fields": {
        "id": "string",
        "operatorId": "string",
        "action": "string",
        "objectType": "string",
        "objectId": "string",
        "occurredAt": "string(YYYY-MM-DD)",
        "warehouseId": "string",
        "detail": "string"
      }
    },
    {
      "name": "ErrorResponse",
      "description": "统一错误响应壳",
      "fields": {
        "code": "string",
        "message": "string"
      }
    }
  ],
  "public_api": [
    "src.m6.service.ServiceError",
    "src.m6.models.CountTask",
    "src.m6.models.CountTaskItem",
    "src.m6.models.BatchRelease",
    "src.m6.models.CountTaskPage",
    "src.m6.models.Batch",
    "src.m6.models.StockLedgerEntry",
    "src.m6.models.AuditLog",
    "src.m6.service.resolve_actor(headers: dict, data_dir: str | None = None) -> dict",
    "src.m6.service.create_count_task(actor: dict, payload: dict, data_dir: str | None = None, now: str | None = None) -> dict",
    "src.m6.service.list_count_tasks(actor: dict, page: int = 1, page_size: int = 20, status: str | None = None, warehouse_id: str | None = None, data_dir: str | None = None, now: str | None = None) -> dict",
    "src.m6.service.get_count_task(actor: dict, task_id: str, data_dir: str | None = None, now: str | None = None) -> dict",
    "src.m6.service.record_count(actor: dict, task_id: str, payload: dict, data_dir: str | None = None, now: str | None = None) -> dict",
    "src.m6.service.submit_count_task(actor: dict, task_id: str, data_dir: str | None = None, now: str | None = None) -> dict",
    "src.m6.service.approve_count_task(actor: dict, task_id: str, data_dir: str | None = None, now: str | None = None) -> dict",
    "src.m6.service.reject_count_task(actor: dict, task_id: str, reason: str, data_dir: str | None = None, now: str | None = None) -> dict",
    "src.api.m6.handle_request(method: str, path: str, headers: dict | None = None, body: dict | None = None, data_dir: str | None = None, now: str | None = None) -> tuple[int, dict]"
  ],
  "design_notes": [
    "AC 盘点任务创建：POST /api/count-tasks 由主管本仓调用，batchIds 非空且去重；任一 batchId 不存在或跨仓返回 404 NOT_FOUND；任一 batch reserved>0 或 frozen=true 返回 409 BATCH_LOCKED，且全部校验通过后才创建任务，失败不增加任务总数。创建时 fixture 中批次 A、B reserved=0 成功 201、status=counting，items 快照 quantity 并保存 snapshotQuantity；批次 frozen=true，分配模块必须排除 frozen=true 与 status=expired 的批次。",
    "AC 盘点录入与提交：POST /api/count-tasks/{param}/count 仅本仓仓管员可调用，任务状态必须为 counting，否则 409 INVALID_STATE 且实盘不变；countedQuantity 必填非负整数，可多次覆盖；多批次任务必须传 batchId，单批次可省略。POST /api/count-tasks/{param}/submit 仅 counting 可提交，全部 item 已有 countedQuantity 才转 review，否则 409 INVALID_STATE；提交后 count 返回 409 INVALID_STATE。",
    "AC 审批通过：POST /api/count-tasks/{param}/approve 仅本仓主管调用且任务必须 review，否则 409 INVALID_STATE；通过后任务 approved，每个批次 quantity=countedQuantity、frozen=false、reserved 保持 0；若 countedQuantity 与审批时批次 quantity 不同，追加一条 delta=countedQuantity-旧 quantity、refType=COUNT_TASK、refId=任务 id 的 stockLedger 流水；相同则不写非零流水。批次 status 不修改，过期批次盘盈后仍为 expired，分配仍排除。响应含 releasedBatches:[{batchId,quantity,released}]。",
    "AC 驳回必须理由：POST /api/count-tasks/{param}/reject 仅本仓主管调用；缺 reason、空字符串或全空白返回 400 VALIDATION_ERROR，任务保持 review，不修改批次；成功时任务 rejected，批次 quantity 不变、frozen=false，写驳回理由与审计，返回 releasedBatches；后续 count/approve/reject 因任务非 counting/review 返回 409 INVALID_STATE。",
    "AC 并发审批唯一成功：service 使用模块级 threading.RLock 包住整个读取-校验-修改-写回流程，并按原子写落盘（临时文件 + os.replace，临时文件名唯一，完成后无 .tmp 残留）。两个并发 approve 在锁内串行，第一个提交 approved 并写至多一条/批次非零调整流水，第二个读到终态返回 409 INVALID_STATE；最终任务单终态且批次只调整一次。",
    "错误码与状态码：401 code=UNAUTHORIZED（缺少或无效会话）；403 code=FORBIDDEN（对象存在但角色不匹配，例如仓管员调用 approve）；404 code=NOT_FOUND（任务/批次不存在或跨仓越权，详情与写操作均不泄露其他仓对象）；400 code=VALIDATION_ERROR（batchIds 为空/非法、countedQuantity 缺失或负、多批次缺 batchId、reason 为空、body 非对象）；409 code=BATCH_LOCKED（创建盘点时 reserved>0 或已冻结）；409 code=INVALID_STATE（状态机非法、提交未录完、重复审批、提交后录入、并发第二个审批）。错误体固定 {code,message}。",
    "鉴权与跨模块：resolve_actor 只读取 Authorization 请求头，按共享 JSON 的 sessions/accounts 解析 actor（id、role、warehouseId、ownerId）；不新增会话头。角色识别兼容 supervisor/warehouse_supervisor 为主管、warehouse_keeper/keeper/warehouse_operator 为仓管员、admin 为管理员、owner 为货主。GET /api/count-tasks 对货主返回空列表，对主管/仓管员强制本仓过滤，管理员可看全部；GET /api/count-tasks/{param} 对货主或跨仓任务返回 404，符合该路由仅 401/404 的冻结错误列表。",
    "持久化与可测试性：所有 service 与 handle_request 都接受 data_dir 与 now 可选参数。data_dir 非空时共享 JSON 文件为 <data_dir>/store.json；否则使用 DATA_FILE 环境变量；统一应用才回退默认路径。独立测试必须通过带 data_dir 的公开入口注入临时数据，不依赖工作区默认 data/ 或 chdir。now 优先于 APP_NOW，APP_NOW 优先于系统日期；所有 occurredAt/createdAt 等使用 YYYY-MM-DD，审计与流水日期部分等于注入业务日期。",
    "共享数据：本模块读写顶层键 batches、countTasks、stockLedger、auditLogs、sessions、accounts、sequences；批次新增 frozen 布尔字段，默认 false。分配接口在锁定批次时须排除 frozen=true 或 status=expired；GET /api/batches 与 GET /api/stock-ledger 由其他模块按同一 JSON 键返回。本模块不修改批次 status，不提供直接 PATCH/PUT 批次或任务状态路由。",
    "接口层约束：src/api/m6.py 只调用 public_api 中声明的 resolve_actor 与 service 函数；handle_request 是唯一 HTTP 分发入口，返回 (status_code, JSON dict)。支持路径为 GET/POST /api/count-tasks、GET /api/count-tasks/{param}、POST count/submit/approve/reject；其他方法或不属于本模块的路径返回 404 NOT_FOUND。成功创建 201，动作与查询 200。"
  ]
}
```
