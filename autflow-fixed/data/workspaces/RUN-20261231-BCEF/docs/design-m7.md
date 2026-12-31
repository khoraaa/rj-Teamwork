# 「评价与争议处理」方案与接口设计

## 设计目标
给出「评价与争议处理」的接口、数据结构与错误码约定

## 设计要求
写 docs/design-m7.md：接口表、字段表、异常分支

## 验收条款
- 已支付订单的买家可评价一次，评分 1 到 5，重复评价返回 409。；验证：买家调用 POST /api/orders/{id}/reviews 传 rating=5、content="很好"，断言 201；再次调用断言 409；传 rating=6 断言 400；非买家调用断言 403。
- 买卖双方可在付款后发起争议，同一订单同一时间只能有一个进行中的争议。；验证：买家调用 POST /api/orders/{id}/disputes 传 reason，断言 201 且 status=OPEN；卖家再次调用断言 409；非买卖双方学生调用断言 403。
- 管理员可对进行中的争议裁决退款、放款或驳回，已处理争议再次处理返回 409；裁决映射为：REFUND→争议 status=RESOLVED、订单 status=REFUNDED；RELEASE→争议 status=RESOLVED、订单 status=COMPLETED；REJECT→争议 status=RESOLVED、订单保持原状态；订单处于 REFUNDED 或 COMPLETED 后不得再次发起争议，也不得再评价。；验证：管理员调用 POST /api/admin/disputes/{id}/resolve 传 decision=REFUND，断言 200 且争议 status=RESOLVED、订单 status=REFUNDED；再次调用断言 409；对另一争议传 decision=RELEASE 断言订单 status=COMPLETED；传 decision=REJECT 断言争议关闭且订单保持原状态。
- M7 模块的公开接口在独立测试中可完成核心行为（不启动应用服务）

## 结构化设计结果
```json
{
  "artifact": "design-v1",
  "endpoints": [
    {
      "id": "EP-M7-01",
      "method": "POST",
      "path": "/api/orders/{param}/reviews",
      "success_status": 201,
      "error_statuses": [
        400,
        401,
        403,
        409
      ],
      "request": {
        "path": {
          "param": "订单 ID（字符串）"
        },
        "body": {
          "rating": "必填，整数，1 到 5",
          "content": "必填，字符串，1 到 500 字符"
        }
      },
      "response": {
        "status": 201,
        "body": "Review 实体（见 entities.Review）"
      }
    },
    {
      "id": "EP-M7-02",
      "method": "POST",
      "path": "/api/orders/{param}/disputes",
      "success_status": 201,
      "error_statuses": [
        401,
        403,
        409
      ],
      "request": {
        "path": {
          "param": "订单 ID（字符串）"
        },
        "body": {
          "reason": "必填，字符串，1 到 500 字符"
        }
      },
      "response": {
        "status": 201,
        "body": "Dispute 实体（见 entities.Dispute），status 为 OPEN"
      }
    },
    {
      "id": "EP-M7-03",
      "method": "GET",
      "path": "/api/admin/disputes",
      "success_status": 200,
      "error_statuses": [
        401,
        403
      ],
      "request": {
        "query": {
          "status": "可选，OPEN 或 RESOLVED"
        }
      },
      "response": {
        "status": 200,
        "body": "dict：{\"disputes\": [Dispute, ...]}"
      }
    },
    {
      "id": "EP-M7-04",
      "method": "GET",
      "path": "/api/admin/disputes/{param}",
      "success_status": 200,
      "error_statuses": [
        401,
        403
      ],
      "request": {
        "path": {
          "param": "争议 ID（字符串）"
        }
      },
      "response": {
        "status": 200,
        "body": "Dispute 实体（见 entities.Dispute）"
      }
    },
    {
      "id": "EP-M7-05",
      "method": "POST",
      "path": "/api/admin/disputes/{param}/resolve",
      "success_status": 200,
      "error_statuses": [
        401,
        403,
        409
      ],
      "request": {
        "path": {
          "param": "争议 ID（字符串）"
        },
        "body": {
          "decision": "必填，枚举 REFUND / RELEASE / REJECT"
        }
      },
      "response": {
        "status": 200,
        "body": "dict：{\"dispute\": Dispute, \"order\": Order}"
      }
    }
  ],
  "entities": [
    {
      "name": "Review",
      "fields": {
        "id": "string",
        "orderId": "string",
        "itemId": "string",
        "buyerId": "string",
        "sellerId": "string",
        "rating": "integer（1-5）",
        "content": "string",
        "createdAt": "string（ISO 时间）"
      }
    },
    {
      "name": "Dispute",
      "fields": {
        "id": "string",
        "orderId": "string",
        "itemId": "string",
        "buyerId": "string",
        "sellerId": "string",
        "initiatorId": "string",
        "initiatorRole": "string（BUYER 或 SELLER）",
        "reason": "string",
        "status": "string（OPEN 或 RESOLVED）",
        "decision": "string 或 null（REFUND / RELEASE / REJECT）",
        "resolvedBy": "string 或 null",
        "resolvedAt": "string 或 null",
        "createdAt": "string"
      }
    },
    {
      "name": "Order",
      "fields": {
        "id": "string",
        "itemId": "string",
        "buyerId": "string",
        "sellerId": "string",
        "amountCents": "integer",
        "status": "string（PENDING_PAYMENT / PAID / REFUNDED / COMPLETED）",
        "createdAt": "string",
        "paidAt": "string 或 null"
      }
    }
  ],
  "public_api": [
    "src.m7.models.Review",
    "src.m7.models.Dispute",
    "src.m7.models.Order",
    "src.m7.service.create_review(order_id: str, actor_id: str, actor_role: str, rating: int, content: str, data_dir: str | None = None, now: str | None = None) -> dict",
    "src.m7.service.create_dispute(order_id: str, actor_id: str, actor_role: str, reason: str, data_dir: str | None = None, now: str | None = None) -> dict",
    "src.m7.service.list_disputes(actor_role: str, status: str | None = None, data_dir: str | None = None) -> dict",
    "src.m7.service.get_dispute(dispute_id: str, actor_role: str, data_dir: str | None = None) -> dict",
    "src.m7.service.resolve_dispute(dispute_id: str, actor_id: str, actor_role: str, decision: str, data_dir: str | None = None, now: str | None = None) -> dict",
    "src.api.m7.handle_request(method: str, path: str, body: dict | None = None, session: dict | None = None, data_dir: str | None = None, now: str | None = None) -> tuple[int, dict]"
  ],
  "design_notes": [
    "AC-M7-01：POST /api/orders/{id}/reviews 仅允许已支付订单的买家调用；rating 必须为 1-5 整数，content 必填；成功返回 201 与 Review 实体；重复评价返回 409；rating=6 返回 400；非买家返回 403；未登录返回 401。",
    "AC-M7-02：POST /api/orders/{id}/disputes 仅允许订单买卖双方在付款后调用；同一订单同一时间只能有一个 OPEN 争议，重复发起返回 409；非买卖双方学生返回 403；成功返回 201 且 status=OPEN。",
    "AC-M7-03：POST /api/admin/disputes/{id}/resolve 仅管理员可调用；decision 映射为 REFUND→争议 RESOLVED、订单 REFUNDED；RELEASE→争议 RESOLVED、订单 COMPLETED；REJECT→争议 RESOLVED、订单保持原状态；已处理争议再次处理返回 409；订单处于 REFUNDED 或 COMPLETED 后不得再发起争议或评价。",
    "AC-M7-04：GET /api/admin/disputes 与 GET /api/admin/disputes/{id} 供管理员争议处理页展示列表与详情；非管理员返回 403，未登录返回 401。",
    "错误响应统一为 {\"error\": {\"code\": string, \"message\": string}}；400 参数错误、401 未登录、403 越权、409 状态冲突。",
    "所有写操作通过进程内串行写队列执行临时文件加原子 rename；时间统一读取 APP_NOW，测试可通过 now 参数注入固定时间，数据目录可通过 data_dir 注入。",
    "src.api.m7.handle_request 为 M7 路由唯一分发入口，接口层只调用 public_api 中声明的 service 函数。"
  ]
}
```
