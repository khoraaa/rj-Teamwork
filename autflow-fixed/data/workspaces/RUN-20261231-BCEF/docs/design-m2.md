# 「商品发布与审核」方案与接口设计

## 设计目标
给出「商品发布与审核」的接口、数据结构与错误码约定

## 设计要求
写 docs/design-m2.md：接口表、字段表、异常分支

## 验收条款
- 学生创建商品后状态为待审核，金额以整数分保存；创建请求校验规则：title 必填 1-100 字符、description 必填 1-2000 字符、category 为枚举 BOOK/ELECTRONICS/DAILY/OTHER、startPriceCents 与 minIncrementCents 为正整数、endTime 必须晚于 APP_NOW，非法输入返回 400。；验证：以学生会话调用 POST /api/items，请求体含 title、description、category=BOOK、startPriceCents=1000、minIncrementCents=100、endTime；断言返回 201 且响应中 status=PENDING、startPriceCents=1000、minIncrementCents=100；再调用 GET /api/items/{id} 断言字段一致。
- 管理员审核通过后商品进入竞价状态，拒绝时必须填写原因。；验证：以管理员会话调用 POST /api/admin/items/{id}/approve，断言 200 且 GET /api/items/{id} 返回 status=BIDDING；另建商品调用 POST /api/admin/items/{id}/reject 且不传 reason，断言 400；传 reason="图片与描述不符" 后断言 200 且商品 status=REJECTED、rejectReason 非空。
- 普通学生列表看不到他人待审核或被拒绝商品，所有者和管理员可见；GET /api/items 支持 status=ALL 表示全部状态（仅返回当前用户可见范围），分页固定 page=1&pageSize=50 进行断言。；验证：学生 A 创建待审核商品 X；学生 B 调用 GET /api/items?status=ALL，断言返回列表中不含 X；学生 A 调用 GET /api/items/{X} 断言 200；管理员调用 GET /api/admin/items?status=PENDING 断言包含 X。
- M2 模块的公开接口在独立测试中可完成核心行为（不启动应用服务）

## 结构化设计结果
```json
{
  "artifact": "design-v1",
  "endpoints": [
    {
      "id": "EP-M2-01",
      "method": "POST",
      "path": "/api/items",
      "success_status": 201,
      "error_statuses": [
        400,
        401
      ],
      "request": {
        "session": "Cookie 会话，必须为学生角色",
        "body": {
          "title": "string，必填，1-100 字符",
          "description": "string，必填，1-2000 字符",
          "category": "string，必填，枚举 BOOK/ELECTRONICS/DAILY/OTHER",
          "startPriceCents": "integer，必填，正整数",
          "minIncrementCents": "integer，必填，正整数",
          "endTime": "string，必填，ISO 时间，必须晚于 APP_NOW"
        }
      },
      "response": {
        "status": 201,
        "body": "Item 实体（含 id、ownerId、title、description、category、startPriceCents、minIncrementCents、endTime、status=PENDING、rejectReason=null、createdAt、updatedAt）"
      }
    },
    {
      "id": "EP-M2-02",
      "method": "GET",
      "path": "/api/items",
      "success_status": 200,
      "error_statuses": [
        400
      ],
      "request": {
        "query": {
          "status": "可选，枚举 PENDING/BIDDING/CLOSED/REJECTED/ALL；ALL 表示当前用户可见范围的全部状态",
          "page": "可选，默认 1",
          "pageSize": "可选，默认 50"
        }
      },
      "response": {
        "status": 200,
        "body": "dict：{items: Item[], page: int, pageSize: int, total: int}"
      }
    },
    {
      "id": "EP-M2-03",
      "method": "GET",
      "path": "/api/items/{param}",
      "success_status": 200,
      "error_statuses": [
        401,
        404
      ],
      "request": {
        "path": {
          "param": "商品 id"
        },
        "session": "Cookie 会话"
      },
      "response": {
        "status": 200,
        "body": "Item 实体；普通学生访问他人 PENDING/REJECTED 商品返回 404 且不泄露标题等字段"
      }
    },
    {
      "id": "EP-M2-04",
      "method": "GET",
      "path": "/api/admin/items",
      "success_status": 200,
      "error_statuses": [
        401,
        403
      ],
      "request": {
        "query": {
          "status": "可选，枚举 PENDING/BIDDING/CLOSED/REJECTED/ALL",
          "page": "可选，默认 1",
          "pageSize": "可选，默认 50"
        },
        "session": "Cookie 会话，必须为管理员角色"
      },
      "response": {
        "status": 200,
        "body": "dict：{items: Item[], page: int, pageSize: int, total: int}"
      }
    },
    {
      "id": "EP-M2-05",
      "method": "POST",
      "path": "/api/admin/items/{param}/approve",
      "success_status": 200,
      "error_statuses": [
        401,
        403,
        409
      ],
      "request": {
        "path": {
          "param": "商品 id"
        },
        "session": "Cookie 会话，必须为管理员角色"
      },
      "response": {
        "status": 200,
        "body": "Item 实体，status=BIDDING"
      }
    },
    {
      "id": "EP-M2-06",
      "method": "POST",
      "path": "/api/admin/items/{param}/reject",
      "success_status": 200,
      "error_statuses": [
        400,
        401,
        403
      ],
      "request": {
        "path": {
          "param": "商品 id"
        },
        "session": "Cookie 会话，必须为管理员角色",
        "body": {
          "reason": "string，必填，非空"
        }
      },
      "response": {
        "status": 200,
        "body": "Item 实体，status=REJECTED，rejectReason 非空"
      }
    }
  ],
  "entities": [
    {
      "name": "Item",
      "fields": {
        "id": "string",
        "ownerId": "string",
        "title": "string",
        "description": "string",
        "category": "string",
        "startPriceCents": "integer",
        "minIncrementCents": "integer",
        "endTime": "string",
        "status": "string",
        "rejectReason": "string|null",
        "createdAt": "string",
        "updatedAt": "string"
      }
    },
    {
      "name": "Audit",
      "fields": {
        "id": "string",
        "actorId": "string",
        "action": "string",
        "targetType": "string",
        "targetId": "string",
        "detail": "object",
        "createdAt": "string"
      }
    }
  ],
  "public_api": [
    "src.m2.models.Item",
    "src.m2.models.Audit",
    "src.m2.service.create_item(owner_id: str, payload: dict, data_dir: str | None = None, now: str | None = None) -> dict",
    "src.m2.service.list_items(status: str | None = None, page: int = 1, page_size: int = 50, viewer_id: str | None = None, viewer_role: str | None = None, data_dir: str | None = None) -> dict",
    "src.m2.service.get_item(item_id: str, viewer_id: str | None = None, viewer_role: str | None = None, data_dir: str | None = None) -> dict",
    "src.m2.service.list_admin_items(status: str | None = None, page: int = 1, page_size: int = 50, data_dir: str | None = None) -> dict",
    "src.m2.service.approve_item(item_id: str, admin_id: str, data_dir: str | None = None, now: str | None = None) -> dict",
    "src.m2.service.reject_item(item_id: str, admin_id: str, reason: str | None, data_dir: str | None = None, now: str | None = None) -> dict",
    "src.api.m2.handle_request(method: str, path: str, body: dict | None = None, session: dict | None = None, data_dir: str | None = None, now: str | None = None) -> tuple[int, dict]"
  ],
  "design_notes": [
    "AC-M2-01：POST /api/items 由 src.m2.service.create_item 实现，校验 title 1-100、description 1-2000、category 枚举、startPriceCents/minIncrementCents 正整数、endTime 晚于 APP_NOW；非法返回 400，成功返回 201 且 status=PENDING，金额以整数分保存。",
    "AC-M2-02：approve_item 将 PENDING 商品置为 BIDDING，非 PENDING 返回 409；reject_item 要求 reason 非空，缺失返回 400，成功置为 REJECTED 并写入 rejectReason。",
    "AC-APP-C05：get_item 对普通学生隐藏他人 PENDING/REJECTED 商品，返回 404 且响应体不含标题等敏感字段；list_items 的 status=ALL 仅返回当前用户可见范围。",
    "状态流转可追踪：每次创建、审核通过、拒绝均写入 audits 集合，记录 actorId、action、targetId、detail、createdAt。",
    "错误响应统一为 {error: {code, message}}；400 参数错误、401 未登录、403 角色越权、404 不可见或不存在、409 状态冲突。",
    "所有写操作通过进程内串行写队列执行临时文件+原子 rename；时间比较统一读取 APP_NOW，测试可通过 now 参数注入固定时间。",
    "接口层 src/api/m2.py 仅调用 public_api 中声明的 service 函数，不自行拼装业务数据。"
  ]
}
```
