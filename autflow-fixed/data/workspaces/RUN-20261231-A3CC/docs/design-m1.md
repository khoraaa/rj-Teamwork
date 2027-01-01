# 「平台基础数据、账号与对象级隔离」方案与接口设计

## 设计目标
给出「平台基础数据、账号与对象级隔离」的接口、数据结构与错误码约定

## 设计要求
写 docs/design-m1.md：接口表、字段表、异常分支

## 验收条款
- 使用有效账号调用 POST /api/session 返回 200 和会话令牌；未携带令牌调用 GET /api/warehouses 返回 401 且 JSON 含 code=UNAUTHORIZED。；验证：以预置管理员账号发送 POST /api/session，断言状态码 200 且响应含 token 与 user.role；再不带 Authorization 调用 GET /api/warehouses，断言状态码 401 且 body.code 等于 UNAUTHORIZED。
- 对象级隔离：货主 A 访问货主 B 的出库单返回 404；仓管员访问其他仓批次返回 404；主管审批其他仓盘点任务返回 404；不存在对象也返回 404 且 code=NOT_FOUND，响应不包含对象存在性差异。判定顺序统一为：先角色校验（角色不具备该动作权限即 403 FORBIDDEN），再对象存在性与归属校验（对象不存在或不属于调用者可见范围即 404 NOT_FOUND），最后状态校验（409 INVALID_STATE）；因此角色不匹配时即使对象不存在也返回 403，越权对象即使状态不满足动作前置条件也返回 404。前置条件：其他仓盘点任务处于 review 状态且属于仓库 B，主管 A 属于仓库 A（主管具备 approve 动作权限，故进入对象归属校验并返回 404）。；验证：创建货主 A、货主 B 各一张出库单；货主 A 令牌调用 GET /api/outbound-orders/{B订单id}，断言 404 且 code=NOT_FOUND；再调用 GET /api/outbound-orders/{随机不存在id}，断言同为 404 且 code=NOT_FOUND；仓管员 A 调用 GET /api/batches/{其他仓批次id} 断言 404；主管 A 调用 POST /api/count-tasks/{其他仓任务id}/approve 断言 404。
- 角色不匹配但对象存在时返回 403：平台管理员调用 POST /api/inbound-orders/{id}/receive 或 POST /api/outbound-orders/{id}/ship 返回 403；主管调用收货、拣货、打包、发货动作返回 403；仓管员调用 POST /api/count-tasks/{id}/approve 返回 403；货主调用 POST /api/inbound-orders/{id}/receive 返回 403。判定顺序统一为：先做角色校验（角色不具备该动作权限即 403 FORBIDDEN），再做对象存在性与归属校验（对象不存在或不属于调用者可见范围即 404 NOT_FOUND）；因此角色不匹配时即使对象不存在也返回 403。前置条件：入库计划为 planned 且属于货主 A、位于仓库 A；出库单为 allocated 且位于仓库 A；盘点任务为 review 且位于仓库 A；调用者均为已登录且角色明确。；验证：准备一张 planned 入库计划、一张 allocated 出库单和一张 review 盘点任务；分别用管理员调用 POST /api/inbound-orders/{计划id}/receive、POST /api/outbound-orders/{订单id}/ship，主管调用同一收货路径，仓管员调用 POST /api/count-tasks/{任务id}/approve，货主调用同一收货路径，逐项断言 403 且 code=FORBIDDEN。
- 列表接口只返回当前角色可见数据：主管调用 GET /api/batches 的每条记录 warehouseId 等于本仓；货主调用 GET /api/batches 与 GET /api/outbound-orders 的每条记录 ownerId 等于本人；平台管理员可见跨仓数据。；验证：在两仓两货主下创建批次与出库单；主管 A 调用 GET /api/batches?page=1&pageSize=100，断言 items 非空且所有 warehouseId=本仓 A；货主 A 调用 GET /api/batches?page=1&pageSize=100 与 GET /api/outbound-orders?page=1&pageSize=100，断言所有 ownerId=A；管理员调用 GET /api/batches?page=1&pageSize=100，断言至少出现两个不同 warehouseId。
- M1 模块的公开接口在独立测试中可完成核心行为（不启动应用服务）

## 结构化设计结果
```json
{
  "artifact": "design-v1",
  "endpoints": [
    {
      "id": "M1-HEALTH-GET",
      "method": "GET",
      "path": "/api/health",
      "success_status": 200,
      "error_statuses": [],
      "request": {
        "headers": "无鉴权要求"
      },
      "response": {
        "status": 200,
        "body": {
          "status": "string"
        }
      }
    },
    {
      "id": "M1-SESSION-CREATE",
      "method": "POST",
      "path": "/api/session",
      "success_status": 200,
      "error_statuses": [
        400
      ],
      "request": {
        "body": {
          "username": "string, 必填",
          "password": "string, 必填"
        }
      },
      "response": {
        "status": 200,
        "body": {
          "token": "string",
          "user": "AccountPublic"
        }
      }
    },
    {
      "id": "M1-WAREHOUSE-LIST",
      "method": "GET",
      "path": "/api/warehouses",
      "success_status": 200,
      "error_statuses": [
        401,
        403
      ],
      "request": {
        "headers": {
          "Authorization": "Bearer <token>, 受保护接口"
        },
        "query": {
          "page": "int, 可选, 默认 1",
          "pageSize": "int, 可选, 默认 20, 最大 1000"
        }
      },
      "response": {
        "status": 200,
        "body": {
          "items": "Warehouse[]",
          "total": "int",
          "page": "int",
          "pageSize": "int"
        }
      }
    },
    {
      "id": "M1-WAREHOUSE-CREATE",
      "method": "POST",
      "path": "/api/warehouses",
      "success_status": 201,
      "error_statuses": [
        400,
        401,
        403
      ],
      "request": {
        "headers": {
          "Authorization": "Bearer <token>, 仅 admin"
        },
        "body": {
          "code": "string, 必填, 唯一",
          "name": "string, 必填",
          "address": "string, 可选"
        }
      },
      "response": {
        "status": 201,
        "body": "Warehouse"
      }
    },
    {
      "id": "M1-WAREHOUSE-GET",
      "method": "GET",
      "path": "/api/warehouses/{param}",
      "success_status": 200,
      "error_statuses": [
        401,
        404
      ],
      "request": {
        "headers": {
          "Authorization": "Bearer <token>, 受保护接口"
        },
        "path": {
          "param": "string, 仓库 id"
        }
      },
      "response": {
        "status": 200,
        "body": "Warehouse"
      }
    },
    {
      "id": "M1-OWNER-LIST",
      "method": "GET",
      "path": "/api/owners",
      "success_status": 200,
      "error_statuses": [
        401
      ],
      "request": {
        "headers": {
          "Authorization": "Bearer <token>, 受保护接口"
        },
        "query": {
          "page": "int, 可选, 默认 1",
          "pageSize": "int, 可选, 默认 20, 最大 1000"
        }
      },
      "response": {
        "status": 200,
        "body": {
          "items": "Owner[]",
          "total": "int",
          "page": "int",
          "pageSize": "int"
        }
      }
    },
    {
      "id": "M1-OWNER-CREATE",
      "method": "POST",
      "path": "/api/owners",
      "success_status": 201,
      "error_statuses": [
        400,
        401,
        403
      ],
      "request": {
        "headers": {
          "Authorization": "Bearer <token>, 仅 admin"
        },
        "body": {
          "name": "string, 必填",
          "contact": "string, 可选"
        }
      },
      "response": {
        "status": 201,
        "body": "Owner"
      }
    },
    {
      "id": "M1-SKU-LIST",
      "method": "GET",
      "path": "/api/skus",
      "success_status": 200,
      "error_statuses": [
        401
      ],
      "request": {
        "headers": {
          "Authorization": "Bearer <token>, 受保护接口"
        },
        "query": {
          "page": "int, 可选, 默认 1",
          "pageSize": "int, 可选, 默认 20, 最大 1000"
        }
      },
      "response": {
        "status": 200,
        "body": {
          "items": "Sku[]",
          "total": "int",
          "page": "int",
          "pageSize": "int"
        }
      }
    },
    {
      "id": "M1-SKU-CREATE",
      "method": "POST",
      "path": "/api/skus",
      "success_status": 201,
      "error_statuses": [
        400,
        401,
        403
      ],
      "request": {
        "headers": {
          "Authorization": "Bearer <token>, 仅 admin"
        },
        "body": {
          "skuCode": "string, 必填, 唯一",
          "name": "string, 必填",
          "unit": "string, 可选"
        }
      },
      "response": {
        "status": 201,
        "body": "Sku"
      }
    },
    {
      "id": "M1-ACCOUNT-LIST",
      "method": "GET",
      "path": "/api/accounts",
      "success_status": 200,
      "error_statuses": [
        401,
        403
      ],
      "request": {
        "headers": {
          "Authorization": "Bearer <token>, 仅 admin"
        },
        "query": {
          "page": "int, 可选, 默认 1",
          "pageSize": "int, 可选, 默认 20, 最大 1000"
        }
      },
      "response": {
        "status": 200,
        "body": {
          "items": "AccountPublic[]",
          "total": "int",
          "page": "int",
          "pageSize": "int"
        }
      }
    },
    {
      "id": "M1-ACCOUNT-CREATE",
      "method": "POST",
      "path": "/api/accounts",
      "success_status": 201,
      "error_statuses": [
        400,
        401,
        403
      ],
      "request": {
        "headers": {
          "Authorization": "Bearer <token>, 仅 admin"
        },
        "body": {
          "username": "string, 必填, 唯一",
          "password": "string, 必填",
          "role": "string, 必填, 取值 admin|supervisor|keeper|owner",
          "warehouseId": "string|null, role 为 supervisor 或 keeper 时必填且必须存在",
          "ownerId": "string|null, role 为 owner 时必填且必须存在"
        }
      },
      "response": {
        "status": 201,
        "body": "AccountPublic"
      }
    }
  ],
  "entities": [
    {
      "name": "Warehouse",
      "fields": {
        "id": "string",
        "code": "string",
        "name": "string",
        "address": "string|null",
        "createdAt": "string"
      },
      "required": [
        "id",
        "code",
        "name",
        "createdAt"
      ]
    },
    {
      "name": "Owner",
      "fields": {
        "id": "string",
        "name": "string",
        "contact": "string|null",
        "createdAt": "string"
      },
      "required": [
        "id",
        "name",
        "createdAt"
      ]
    },
    {
      "name": "Sku",
      "fields": {
        "id": "string",
        "skuCode": "string",
        "name": "string",
        "unit": "string|null",
        "createdAt": "string"
      },
      "required": [
        "id",
        "skuCode",
        "name",
        "createdAt"
      ]
    },
    {
      "name": "Account",
      "fields": {
        "id": "string",
        "username": "string",
        "passwordHash": "string",
        "role": "string",
        "warehouseId": "string|null",
        "ownerId": "string|null",
        "createdAt": "string"
      },
      "required": [
        "id",
        "username",
        "passwordHash",
        "role",
        "createdAt"
      ]
    },
    {
      "name": "AccountPublic",
      "fields": {
        "id": "string",
        "username": "string",
        "role": "string",
        "warehouseId": "string|null",
        "ownerId": "string|null",
        "createdAt": "string"
      },
      "required": [
        "id",
        "username",
        "role",
        "createdAt"
      ]
    },
    {
      "name": "Session",
      "fields": {
        "token": "string",
        "userId": "string",
        "createdAt": "string"
      },
      "required": [
        "token",
        "userId",
        "createdAt"
      ]
    },
    {
      "name": "SessionResponse",
      "fields": {
        "token": "string",
        "user": "AccountPublic"
      },
      "required": [
        "token",
        "user"
      ]
    },
    {
      "name": "PageResult",
      "fields": {
        "items": "array",
        "total": "integer",
        "page": "integer",
        "pageSize": "integer"
      },
      "required": [
        "items",
        "total",
        "page",
        "pageSize"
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
    },
    {
      "name": "ShipResult",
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
      "name": "HealthResponse",
      "fields": {
        "status": "string"
      },
      "required": [
        "status"
      ]
    }
  ],
  "public_api": [
    "src.api.m1.handle_request(method: str, path: str, headers: dict[str, str] | None = None, body: dict[str, Any] | None = None, data_dir: str | None = None, now: str | None = None) -> tuple[int, dict[str, Any]]",
    "src.m1.service.resolve_business_date(now: str | None = None) -> str",
    "src.m1.service.ensure_seed_data(data_dir: str | None = None) -> dict[str, Any]",
    "src.m1.service.create_session(username: str, password: str, data_dir: str | None = None, now: str | None = None) -> dict[str, Any]",
    "src.m1.service.authenticate(token: str, data_dir: str | None = None, now: str | None = None) -> dict[str, Any]",
    "src.m1.service.list_warehouses(token: str, page: int = 1, page_size: int = 20, data_dir: str | None = None) -> dict[str, Any]",
    "src.m1.service.get_warehouse(token: str, warehouse_id: str, data_dir: str | None = None) -> dict[str, Any]",
    "src.m1.service.create_warehouse(token: str, payload: dict[str, Any], data_dir: str | None = None, now: str | None = None) -> dict[str, Any]",
    "src.m1.service.list_owners(token: str, page: int = 1, page_size: int = 20, data_dir: str | None = None) -> dict[str, Any]",
    "src.m1.service.create_owner(token: str, payload: dict[str, Any], data_dir: str | None = None, now: str | None = None) -> dict[str, Any]",
    "src.m1.service.list_skus(token: str, page: int = 1, page_size: int = 20, data_dir: str | None = None) -> dict[str, Any]",
    "src.m1.service.create_sku(token: str, payload: dict[str, Any], data_dir: str | None = None, now: str | None = None) -> dict[str, Any]",
    "src.m1.service.list_accounts(token: str, page: int = 1, page_size: int = 20, data_dir: str | None = None) -> dict[str, Any]",
    "src.m1.service.create_account(token: str, payload: dict[str, Any], data_dir: str | None = None, now: str | None = None) -> dict[str, Any]",
    "src.m1.models.M1Error",
    "src.m1.models.ROLE_ADMIN",
    "src.m1.models.ROLE_SUPERVISOR",
    "src.m1.models.ROLE_KEEPER",
    "src.m1.models.ROLE_OWNER",
    "src.m1.models.DEFAULT_ADMIN_USERNAME",
    "src.m1.models.DEFAULT_ADMIN_PASSWORD",
    "src.m1.models.Warehouse",
    "src.m1.models.Owner",
    "src.m1.models.Sku",
    "src.m1.models.Account",
    "src.m1.models.AccountPublic",
    "src.m1.models.Session",
    "src.m1.models.SessionResponse",
    "src.m1.models.PageResult",
    "src.m1.models.ErrorResponse",
    "src.m1.models.ShipResult",
    "src.m1.models.HealthResponse"
  ],
  "design_notes": [
    "接口表、字段表与异常分支以本 JSON 的 endpoints、entities、design_notes 为准，实现时落 docs/design-m1.md；公开入口只能来自 src/m1/service.py、src/m1/models.py、src/api/m1.py。",
    "AC-M1-01：POST /api/session 使用预置管理员账号登录成功返回 200，响应含 token 与 user.role；GET /api/warehouses 未携带 Authorization 时返回 401 且 body.code=UNAUTHORIZED。Authorization 统一使用 `Bearer <token>`，不另造会话头。",
    "预置管理员种子账号为 DEFAULT_ADMIN_USERNAME='admin'、DEFAULT_ADMIN_PASSWORD='admin123'、role=admin；create_session 与 authenticate 会在数据文件不存在或缺少管理员时自动 ensure_seed_data，测试也可显式调用 ensure_seed_data(data_dir=...)。",
    "角色枚举逐字使用 ROLE_ADMIN='admin'、ROLE_SUPERVISOR='supervisor'、ROLE_KEEPER='keeper'、ROLE_OWNER='owner'；登录响应 user.role 返回该枚举值。",
    "错误响应统一为 JSON {\"code\": string, \"message\": string}，message 非空；M1 使用 400 VALIDATION_ERROR、401 UNAUTHORIZED、403 FORBIDDEN、404 NOT_FOUND。M1 路由契约未列 409，因此重复 code/username/skuCode 与非法关联均返回 400 VALIDATION_ERROR，不产生 409。",
    "判定顺序：先认证（无令牌或无效令牌 401 UNAUTHORIZED），再角色校验（不具备动作权限 403 FORBIDDEN），再对象存在性与归属校验（不存在或越权均 404 NOT_FOUND，统一消息不泄露存在性），最后状态校验（M1 无状态动作）。创建接口先角色后参数：非管理员即使 body 非法也返回 403。",
    "M1 对象级隔离：get_warehouse 对 admin 返回任意仓库，对 supervisor/keeper 仅返回本仓仓库，其他仓仓库与不存在仓库均返回 404 NOT_FOUND；owner 可读仓库元数据。list_warehouses 按同样可见性过滤。list_accounts 仅 admin，其他角色直接 403 FORBIDDEN。",
    "列表可见性：GET /api/warehouses 中 admin 全部、supervisor/keeper 仅本仓、owner 全部；GET /api/owners 中 admin/supervisor/keeper 全部、owner 仅本人；GET /api/skus 对四类已登录角色返回全部平台 SKU；GET /api/accounts 仅 admin。分页响应固定字段 items、total、page、pageSize。",
    "跨模块对象隔离：M2-M8 的入库单、出库单、批次、盘点任务列表应使用 authenticate 返回的 user.role、user.warehouseId、user.ownerId 按本模块同等原则过滤；角色不匹配但对象存在 403，越权对象 404，列表逐条保证 warehouseId 或 ownerId 范围。M1 提供角色常量、认证与对象可见性基础。",
    "列表分页参数 page/pageSize 非整数或越界时使用默认值并钳制到 1..1000，GET 列表不返回 400，因为冻结契约的 GET 列表错误状态未列 400；响应中的 pageSize 为实际分页大小。",
    "统一业务时间：resolve_business_date 优先使用显式 now 参数，其次环境变量 APP_NOW，最后服务器当前日期，格式 YYYY-MM-DD；createdAt 与审计时间均使用该业务日期。设计示例不写死具体日期。",
    "持久化：data_dir 参数优先；未提供时若环境变量 DATA_FILE 存在则使用该文件，否则使用 DATA_DIR 或 data 目录下的 data.json。数据集合为 warehouses、owners、skus、accounts、sessions；写入使用临时文件加 os.replace 原子替换，进程内使用 threading.RLock 串行化，成功后不残留 .tmp。",
    "密码仅以 passwordHash 存储（如 SHA-256），AccountPublic 与登录响应不返回 passwordHash。账号创建时 role=supervisor/keeper 必须提供存在的 warehouseId，role=owner 必须提供存在的 ownerId；关联不存在返回 400 VALIDATION_ERROR。",
    "HTTP 分发唯一入口为 src.api.m1.handle_request，返回 (status_code, body_dict)，不依赖 app 启动；测试可注入 data_dir 与 now 调用 handle_request 或直接调用 service 的公开函数。服务函数错误抛出 M1Error，由 handle_request 转为统一错误 JSON 与状态码。",
    "冻结路由只提供 GET/POST，M1 不设计 PUT/PATCH/DELETE 更新或删除接口；/api/warehouses/{param} 只允许 GET，未支持方法或未知路径由 handle_request 返回 404 NOT_FOUND，不新增 405。",
    "共享响应模型 ShipResult 字段集合严格为 {batchId, quantity, released}，与全局 exact 响应模型一致；它由 models.py 定义，供跨模块发货响应复用。"
  ]
}
```
