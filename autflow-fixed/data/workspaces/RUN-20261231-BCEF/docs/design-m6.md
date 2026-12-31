# 「订单与模拟支付」方案与接口设计

## 设计目标
给出「订单与模拟支付」的接口、数据结构与错误码约定

## 设计要求
写 docs/design-m6.md：接口表、字段表、异常分支

## 验收条款
- 只有中标者可以创建订单，订单初始为待付款并记录成交价和付款期限；付款期限为创建订单后 24 小时（paymentDeadline = 创建时 APP_NOW + 24h），到期未支付由管理员拍卖扫描任务将订单置为 CANCELLED 并释放商品（商品保持 CLOSED，不再生成订单）。；验证：中标者调用 POST /api/orders 传 itemId，断言 201 且 status=PENDING_PAYMENT、amountCents 等于成交价、paymentDeadline 非空；非中标学生调用 POST /api/orders 断言 403；卖家调用断言 403。
- 中标者调用模拟支付后订单变为已支付，重复支付返回 409。；验证：中标者调用 POST /api/orders/{id}/pay，断言 200 且 GET /api/orders/{id} 返回 status=PAID；再次调用 POST /api/orders/{id}/pay 断言 409。
- M6 模块的公开接口在独立测试中可完成核心行为（不启动应用服务）

## 结构化设计结果
```json
{
  "artifact": "design-v1",
  "endpoints": [
    {
      "id": "EP-M6-01",
      "method": "GET",
      "path": "/api/orders",
      "success_status": 200,
      "error_statuses": [
        401
      ],
      "request": {
        "query": {
          "status": "可选，订单状态筛选，枚举 PENDING_PAYMENT/PAID/CANCELLED/REFUNDED/COMPLETED",
          "page": "可选，正整数，默认 1",
          "pageSize": "可选，正整数，默认 20，最大 100"
        }
      },
      "response": {
        "status": 200,
        "body": {
          "items": "Order[]，当前登录学生作为买家的订单列表，按 createdAt 倒序",
          "total": "integer，满足筛选条件的订单总数",
          "page": "integer，当前页码",
          "pageSize": "integer，每页数量"
        }
      }
    },
    {
      "id": "EP-M6-02",
      "method": "POST",
      "path": "/api/orders",
      "success_status": 201,
      "error_statuses": [
        401,
        403,
        409
      ],
      "request": {
        "body": {
          "itemId": "string，必填，已关闭且存在中标者的商品 ID"
        }
      },
      "response": {
        "status": 201,
        "body": {
          "id": "string，订单 ID",
          "itemId": "string，商品 ID",
          "buyerId": "string，中标者用户 ID",
          "sellerId": "string，卖家用户 ID",
          "amountCents": "integer，成交价，等于商品最高出价金额",
          "status": "string，固定为 PENDING_PAYMENT",
          "paymentDeadline": "string，ISO 8601 时间，等于创建时 APP_NOW + 24 小时",
          "createdAt": "string，ISO 8601 时间",
          "paidAt": "string|null，未支付时为 null"
        }
      }
    },
    {
      "id": "EP-M6-03",
      "method": "GET",
      "path": "/api/orders/{param}",
      "success_status": 200,
      "error_statuses": [
        401,
        404
      ],
      "request": {
        "path": {
          "param": "string，订单 ID"
        }
      },
      "response": {
        "status": 200,
        "body": {
          "id": "string，订单 ID",
          "itemId": "string，商品 ID",
          "buyerId": "string，中标者用户 ID",
          "sellerId": "string，卖家用户 ID",
          "amountCents": "integer，成交价",
          "status": "string，订单状态",
          "paymentDeadline": "string，ISO 8601 时间",
          "createdAt": "string，ISO 8601 时间",
          "paidAt": "string|null，支付时间"
        }
      }
    },
    {
      "id": "EP-M6-04",
      "method": "POST",
      "path": "/api/orders/{param}/pay",
      "success_status": 200,
      "error_statuses": [
        401,
        403,
        409
      ],
      "request": {
        "path": {
          "param": "string，订单 ID"
        },
        "body": {
          "paymentMethod": "可选，string，模拟支付方式，默认 SIMULATED"
        }
      },
      "response": {
        "status": 200,
        "body": {
          "id": "string，订单 ID",
          "itemId": "string，商品 ID",
          "buyerId": "string，中标者用户 ID",
          "sellerId": "string，卖家用户 ID",
          "amountCents": "integer，成交价",
          "status": "string，固定为 PAID",
          "paymentDeadline": "string，ISO 8601 时间",
          "createdAt": "string，ISO 8601 时间",
          "paidAt": "string，ISO 8601 时间，等于支付时 APP_NOW"
        }
      }
    }
  ],
  "entities": [
    {
      "name": "Order",
      "fields": {
        "id": "string",
        "itemId": "string",
        "buyerId": "string",
        "sellerId": "string",
        "amountCents": "integer",
        "status": "string",
        "paymentDeadline": "string",
        "createdAt": "string",
        "paidAt": "string|null"
      }
    },
    {
      "name": "OrderListResponse",
      "fields": {
        "items": "Order[]",
        "total": "integer",
        "page": "integer",
        "pageSize": "integer"
      }
    },
    {
      "name": "OrderCreateRequest",
      "fields": {
        "itemId": "string"
      }
    },
    {
      "name": "OrderPayRequest",
      "fields": {
        "paymentMethod": "string"
      }
    }
  ],
  "public_api": [
    "src.m6.models.Order",
    "src.m6.models.OrderListResponse",
    "src.m6.models.OrderCreateRequest",
    "src.m6.models.OrderPayRequest",
    "src.m6.service.list_orders(user_id: str, status: str | None = None, page: int = 1, page_size: int = 20, data_dir: str | None = None) -> dict",
    "src.m6.service.create_order(user_id: str, item_id: str, data_dir: str | None = None, now: str | None = None) -> dict",
    "src.m6.service.get_order(user_id: str, order_id: str, data_dir: str | None = None) -> dict",
    "src.m6.service.pay_order(user_id: str, order_id: str, payment_method: str = \"SIMULATED\", data_dir: str | None = None, now: str | None = None) -> dict",
    "src.m6.service.cancel_expired_orders(data_dir: str | None = None, now: str | None = None) -> dict"
  ],
  "design_notes": [
    "AC-M6-01：POST /api/orders 仅允许已登录学生且必须是该商品最高出价中标者；非中标学生或卖家返回 403；商品不存在、未关闭或无中标者返回 409；成功创建 PENDING_PAYMENT 订单，amountCents 等于成交价，paymentDeadline 等于创建时 APP_NOW + 24 小时。",
    "AC-M6-02：POST /api/orders/{id}/pay 仅允许订单买家调用；非买家返回 403；订单已支付或已取消返回 409；成功将 status 置为 PAID 并写入 paidAt，返回 200。",
    "AC-M6-03：GET /api/orders 返回当前学生买家订单列表，支持 status、page、pageSize 查询；GET /api/orders/{id} 仅买家、卖家或管理员可查看，其他用户返回 404，避免泄露订单数据。",
    "AC-M6-04：管理员拍卖扫描任务调用 cancel_expired_orders，将 paymentDeadline 已到且仍为 PENDING_PAYMENT 的订单置为 CANCELLED，商品保持 CLOSED 且不再生成订单；该操作通过进程内串行写队列原子写回 data/db.json。",
    "错误响应统一使用项目冻结错误外壳，不新增会话头或包装格式；401 表示未登录，403 表示角色或归属越权，404 表示订单不可见，409 表示状态冲突或重复操作。",
    "所有金额字段均为整数分；所有时间比较读取 APP_NOW，测试可通过 now 参数注入固定业务时间，通过 data_dir 注入临时数据目录。"
  ]
}
```
