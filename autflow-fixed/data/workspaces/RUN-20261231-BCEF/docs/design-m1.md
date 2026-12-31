# 「身份认证与角色隔离」方案与接口设计

## 设计目标
给出「身份认证与角色隔离」的接口、数据结构与错误码约定

## 设计要求
写 docs/design-m1.md：接口表、字段表、异常分支

## 验收条款
- 管理员调用出价、下单、支付、评价、发起争议接口均被拒绝且不产生数据；测试前置为存在 BIDDING 商品、PENDING_PAYMENT 订单、PAID 订单，管理员会话依次调用对应接口断言均返回 403，随后通过 GET /api/admin/stats 或读取本地数据文件比对记录数，断言与调用前相同。；验证：以管理员会话依次调用 POST /api/items/{id}/bids、POST /api/orders、POST /api/orders/{id}/pay、POST /api/orders/{id}/reviews、POST /api/orders/{id}/disputes，断言均返回 403；随后查询对应表记录数，断言与调用前相同。；探针：`以管理员会话依次调用 POST /api/items/{id}/bids、POST /api/orders、POST /api/orders/{id}/pay、POST /api/orders/{id}/reviews、POST /api/orders/{id}/disputes，断言均返回 403；调用前后各读取一次本地数据文件（项目根目录 data/db.json），分别统计 bids、orders、reviews、disputes 四个数组的长度作为基准，断言调用后各数组长度与调用前完全相同。`
- M1 模块的公开接口在独立测试中可完成核心行为（不启动应用服务）

## 结构化设计结果
```json
{
  "artifact": "design-v1",
  "endpoints": [
    {
      "id": "auth_login",
      "method": "POST",
      "path": "/api/auth/login",
      "success_status": 200,
      "error_statuses": [
        400
      ],
      "request": {
        "body": {
          "username": "string，必填，1-50 字符",
          "password": "string，必填，1-100 字符"
        }
      },
      "response": {
        "status": 200,
        "body": {
          "user": "User（字段集合与实体 User 完全一致）",
          "role": "string，枚举 STUDENT/ADMIN，与 user.role 相同",
          "redirectTo": "string，STUDENT 为 /student/market，ADMIN 为 /admin/review"
        }
      }
    },
    {
      "id": "auth_logout",
      "method": "POST",
      "path": "/api/auth/logout",
      "success_status": 200,
      "error_statuses": [
        401
      ],
      "request": {
        "body": {}
      },
      "response": {
        "status": 200,
        "body": {
          "ok": "boolean，固定 true"
        }
      }
    },
    {
      "id": "me_get",
      "method": "GET",
      "path": "/api/me",
      "success_status": 200,
      "error_statuses": [
        401
      ],
      "request": {
        "query": {}
      },
      "response": {
        "status": 200,
        "body": {
          "user": "User（字段集合与实体 User 完全一致）",
          "role": "string，枚举 STUDENT/ADMIN",
          "redirectTo": "string，STUDENT 为 /student/market，ADMIN 为 /admin/review"
        }
      }
    },
    {
      "id": "items_list",
      "method": "GET",
      "path": "/api/items",
      "success_status": 200,
      "error_statuses": [
        400
      ],
      "request": {
        "query": {
          "keyword": "string，可选",
          "category": "string，可选，枚举 BOOK/ELECTRONICS/DAILY/OTHER",
          "minPriceCents": "integer，可选，>=0",
          "maxPriceCents": "integer，可选，>=0",
          "status": "string，可选，枚举 PENDING/BIDDING/ENDED/REJECTED/SOLD",
          "sort": "string，可选，枚举 newest/endingSoon/priceAsc/priceDesc",
          "page": "integer，可选，>=1，默认 1",
          "pageSize": "integer，可选，1-100，默认 12"
        }
      },
      "response": {
        "status": 200,
        "body": {
          "items": "Item[]（字段集合与实体 Item 完全一致）",
          "total": "integer",
          "page": "integer",
          "pageSize": "integer"
        }
      }
    },
    {
      "id": "items_create",
      "method": "POST",
      "path": "/api/items",
      "success_status": 201,
      "error_statuses": [
        400,
        401
      ],
      "request": {
        "body": {
          "title": "string，必填，1-100 字符",
          "description": "string，必填，1-2000 字符",
          "category": "string，必填，枚举 BOOK/ELECTRONICS/DAILY/OTHER",
          "startPriceCents": "integer，必填，正整数",
          "minIncrementCents": "integer，必填，正整数",
          "endTime": "string，必填，ISO-8601 时间，必须晚于 APP_NOW"
        }
      },
      "response": {
        "status": 201,
        "body": {
          "item": "Item（字段集合与实体 Item 完全一致）"
        }
      }
    },
    {
      "id": "items_detail",
      "method": "GET",
      "path": "/api/items/{param}",
      "success_status": 200,
      "error_statuses": [
        401,
        404
      ],
      "request": {
        "path": {
          "param": "string，商品 id"
        }
      },
      "response": {
        "status": 200,
        "body": {
          "item": "Item（字段集合与实体 Item 完全一致）"
        }
      }
    },
    {
      "id": "item_bids_list",
      "method": "GET",
      "path": "/api/items/{param}/bids",
      "success_status": 200,
      "error_statuses": [
        401
      ],
      "request": {
        "path": {
          "param": "string，商品 id"
        }
      },
      "response": {
        "status": 200,
        "body": {
          "bids": "Bid[]（字段集合与实体 Bid 完全一致）"
        }
      }
    },
    {
      "id": "item_bids_create",
      "method": "POST",
      "path": "/api/items/{param}/bids",
      "success_status": 201,
      "error_statuses": [
        401,
        403,
        409
      ],
      "request": {
        "path": {
          "param": "string，商品 id"
        },
        "body": {
          "amountCents": "integer，必填，正整数"
        }
      },
      "response": {
        "status": 201,
        "body": {
          "bid": "Bid（字段集合与实体 Bid 完全一致）"
        }
      }
    },
    {
      "id": "item_extensions_list",
      "method": "GET",
      "path": "/api/items/{param}/extensions",
      "success_status": 200,
      "error_statuses": [
        401
      ],
      "request": {
        "path": {
          "param": "string，商品 id"
        }
      },
      "response": {
        "status": 200,
        "body": {
          "extensions": "Extension[]（字段集合与实体 Extension 完全一致）"
        }
      }
    },
    {
      "id": "student_items_list",
      "method": "GET",
      "path": "/api/student/items",
      "success_status": 200,
      "error_statuses": [
        401
      ],
      "request": {
        "query": {}
      },
      "response": {
        "status": 200,
        "body": {
          "items": "Item[]（字段集合与实体 Item 完全一致）"
        }
      }
    },
    {
      "id": "orders_list",
      "method": "GET",
      "path": "/api/orders",
      "success_status": 200,
      "error_statuses": [
        401
      ],
      "request": {
        "query": {}
      },
      "response": {
        "status": 200,
        "body": {
          "orders": "Order[]（字段集合与实体 Order 完全一致）"
        }
      }
    },
    {
      "id": "orders_create",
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
          "itemId": "string，必填，商品 id"
        }
      },
      "response": {
        "status": 201,
        "body": {
          "order": "Order（字段集合与实体 Order 完全一致）"
        }
      }
    },
    {
      "id": "orders_detail",
      "method": "GET",
      "path": "/api/orders/{param}",
      "success_status": 200,
      "error_statuses": [
        401,
        404
      ],
      "request": {
        "path": {
          "param": "string，订单 id"
        }
      },
      "response": {
        "status": 200,
        "body": {
          "order": "Order（字段集合与实体 Order 完全一致）"
        }
      }
    },
    {
      "id": "orders_pay",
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
          "param": "string，订单 id"
        },
        "body": {}
      },
      "response": {
        "status": 200,
        "body": {
          "order": "Order（字段集合与实体 Order 完全一致）"
        }
      }
    },
    {
      "id": "orders_review_create",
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
          "param": "string，订单 id"
        },
        "body": {
          "rating": "integer，必填，1-5",
          "content": "string，必填，1-500 字符"
        }
      },
      "response": {
        "status": 201,
        "body": {
          "review": "Review（字段集合与实体 Review 完全一致）"
        }
      }
    },
    {
      "id": "orders_dispute_create",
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
          "param": "string，订单 id"
        },
        "body": {
          "reason": "string，必填，1-500 字符"
        }
      },
      "response": {
        "status": 201,
        "body": {
          "dispute": "Dispute（字段集合与实体 Dispute 完全一致）"
        }
      }
    },
    {
      "id": "admin_items_list",
      "method": "GET",
      "path": "/api/admin/items",
      "success_status": 200,
      "error_statuses": [
        401,
        403
      ],
      "request": {
        "query": {
          "status": "string，可选，枚举 PENDING/BIDDING/ENDED/REJECTED/SOLD"
        }
      },
      "response": {
        "status": 200,
        "body": {
          "items": "Item[]（字段集合与实体 Item 完全一致）"
        }
      }
    },
    {
      "id": "admin_item_approve",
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
          "param": "string，商品 id"
        },
        "body": {}
      },
      "response": {
        "status": 200,
        "body": {
          "item": "Item（字段集合与实体 Item 完全一致）"
        }
      }
    },
    {
      "id": "admin_item_reject",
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
          "param": "string，商品 id"
        },
        "body": {
          "reason": "string，必填，1-500 字符"
        }
      },
      "response": {
        "status": 200,
        "body": {
          "item": "Item（字段集合与实体 Item 完全一致）"
        }
      }
    },
    {
      "id": "admin_auctions_scan",
      "method": "POST",
      "path": "/api/admin/auctions/scan",
      "success_status": 200,
      "error_statuses": [
        401,
        403
      ],
      "request": {
        "body": {}
      },
      "response": {
        "status": 200,
        "body": {
          "scan": "AuctionScan（字段集合与实体 AuctionScan 完全一致）"
        }
      }
    },
    {
      "id": "admin_disputes_list",
      "method": "GET",
      "path": "/api/admin/disputes",
      "success_status": 200,
      "error_statuses": [
        401,
        403
      ],
      "request": {
        "query": {}
      },
      "response": {
        "status": 200,
        "body": {
          "disputes": "Dispute[]（字段集合与实体 Dispute 完全一致）"
        }
      }
    },
    {
      "id": "admin_disputes_detail",
      "method": "GET",
      "path": "/api/admin/disputes/{param}",
      "success_status": 200,
      "error_statuses": [
        401,
        403
      ],
      "request": {
        "path": {
          "param": "string，争议 id"
        }
      },
      "response": {
        "status": 200,
        "body": {
          "dispute": "Dispute（字段集合与实体 Dispute 完全一致）"
        }
      }
    },
    {
      "id": "admin_disputes_resolve",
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
          "param": "string，争议 id"
        },
        "body": {
          "resolution": "string，必填，枚举 REFUND/RELEASE/REJECT",
          "note": "string，可选，0-500 字符"
        }
      },
      "response": {
        "status": 200,
        "body": {
          "dispute": "Dispute（字段集合与实体 Dispute 完全一致）"
        }
      }
    },
    {
      "id": "admin_stats_get",
      "method": "GET",
      "path": "/api/admin/stats",
      "success_status": 200,
      "error_statuses": [
        401,
        403
      ],
      "request": {
        "query": {}
      },
      "response": {
        "status": 200,
        "body": {
          "userCount": "integer",
          "itemStatusDistribution": "object，键为商品状态，值为 integer",
          "orderStatusDistribution": "object，键为订单状态，值为 integer",
          "openDisputeCount": "integer",
          "activeAuctionCount": "integer"
        }
      }
    },
    {
      "id": "admin_audits_list",
      "method": "GET",
      "path": "/api/admin/audits",
      "success_status": 200,
      "error_statuses": [
        400,
        401,
        403
      ],
      "request": {
        "query": {
          "actorId": "string，可选",
          "action": "string，可选",
          "from": "string，可选，ISO-8601 时间",
          "to": "string，可选，ISO-8601 时间",
          "page": "integer，可选，>=1，默认 1",
          "pageSize": "integer，可选，1-100，默认 20"
        }
      },
      "response": {
        "status": 200,
        "body": {
          "audits": "Audit[]（字段集合与实体 Audit 完全一致）",
          "total": "integer",
          "page": "integer",
          "pageSize": "integer"
        }
      }
    }
  ],
  "entities": [
    {
      "name": "User",
      "fields": {
        "id": "string",
        "username": "string",
        "displayName": "string",
        "role": "string，枚举 STUDENT/ADMIN",
        "createdAt": "string，ISO-8601"
      }
    },
    {
      "name": "Session",
      "fields": {
        "id": "string",
        "userId": "string",
        "role": "string，枚举 STUDENT/ADMIN",
        "createdAt": "string，ISO-8601",
        "expiresAt": "string，ISO-8601"
      }
    },
    {
      "name": "Item",
      "fields": {
        "id": "string",
        "sellerId": "string",
        "title": "string",
        "description": "string",
        "category": "string，枚举 BOOK/ELECTRONICS/DAILY/OTHER",
        "startPriceCents": "integer",
        "minIncrementCents": "integer",
        "currentPriceCents": "integer",
        "bidCount": "integer",
        "endTime": "string，ISO-8601",
        "status": "string，枚举 PENDING/BIDDING/ENDED/REJECTED/SOLD",
        "rejectReason": "string|null",
        "winnerId": "string|null",
        "createdAt": "string，ISO-8601",
        "updatedAt": "string，ISO-8601"
      }
    },
    {
      "name": "Bid",
      "fields": {
        "id": "string",
        "itemId": "string",
        "bidderId": "string",
        "amountCents": "integer",
        "createdAt": "string，ISO-8601"
      }
    },
    {
      "name": "Extension",
      "fields": {
        "id": "string",
        "itemId": "string",
        "bidId": "string",
        "previousEndTime": "string，ISO-8601",
        "newEndTime": "string，ISO-8601",
        "createdAt": "string，ISO-8601"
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
        "status": "string，枚举 PENDING_PAYMENT/PAID/REFUNDED/RELEASED",
        "createdAt": "string，ISO-8601",
        "paidAt": "string|null"
      }
    },
    {
      "name": "Review",
      "fields": {
        "id": "string",
        "orderId": "string",
        "reviewerId": "string",
        "rating": "integer",
        "content": "string",
        "createdAt": "string，ISO-8601"
      }
    },
    {
      "name": "Dispute",
      "fields": {
        "id": "string",
        "orderId": "string",
        "initiatorId": "string",
        "reason": "string",
        "status": "string，枚举 OPEN/RESOLVED",
        "resolution": "string|null，枚举 REFUND/RELEASE/REJECT",
        "resolutionNote": "string|null",
        "createdAt": "string，ISO-8601",
        "resolvedAt": "string|null"
      }
    },
    {
      "name": "Audit",
      "fields": {
        "id": "string",
        "actorId": "string",
        "actorRole": "string，枚举 STUDENT/ADMIN",
        "action": "string",
        "targetType": "string",
        "targetId": "string",
        "detail": "object",
        "createdAt": "string，ISO-8601"
      }
    },
    {
      "name": "AuctionScan",
      "fields": {
        "id": "string",
        "scannedAt": "string，ISO-8601",
        "closedItemIds": "string[]",
        "winnerByItemId": "object，键为商品 id，值为中标者 id"
      }
    },
    {
      "name": "AdminStats",
      "fields": {
        "userCount": "integer",
        "itemStatusDistribution": "object",
        "orderStatusDistribution": "object",
        "openDisputeCount": "integer",
        "activeAuctionCount": "integer"
      }
    }
  ],
  "public_api": [
    "src.m1.models.User",
    "src.m1.models.Session",
    "src.m1.models.Item",
    "src.m1.models.Bid",
    "src.m1.models.Extension",
    "src.m1.models.Order",
    "src.m1.models.Review",
    "src.m1.models.Dispute",
    "src.m1.models.Audit",
    "src.m1.models.AuctionScan",
    "src.m1.models.AdminStats",
    "src.m1.service.login(username: str, password: str, data_dir: str | None = None, now: str | None = None) -> dict",
    "src.m1.service.logout(session_id: str | None, data_dir: str | None = None, now: str | None = None) -> dict",
    "src.m1.service.get_me(session_id: str | None, data_dir: str | None = None, now: str | None = None) -> dict",
    "src.m1.service.list_items(keyword: str | None = None, category: str | None = None, min_price_cents: int | None = None, max_price_cents: int | None = None, status: str | None = None, sort: str | None = None, page: int = 1, page_size: int = 12, data_dir: str | None = None, now: str | None = None) -> dict",
    "src.m1.service.create_item(session_id: str | None, payload: dict, data_dir: str | None = None, now: str | None = None) -> dict",
    "src.m1.service.get_item(session_id: str | None, item_id: str, data_dir: str | None = None, now: str | None = None) -> dict",
    "src.m1.service.list_item_bids(session_id: str | None, item_id: str, data_dir: str | None = None, now: str | None = None) -> dict",
    "src.m1.service.create_bid(session_id: str | None, item_id: str, payload: dict, data_dir: str | None = None, now: str | None = None) -> dict",
    "src.m1.service.list_item_extensions(session_id: str | None, item_id: str, data_dir: str | None = None, now: str | None = None) -> dict",
    "src.m1.service.list_student_items(session_id: str | None, data_dir: str | None = None, now: str | None = None) -> dict",
    "src.m1.service.list_orders(session_id: str | None, data_dir: str | None = None, now: str | None = None) -> dict",
    "src.m1.service.create_order(session_id: str | None, payload: dict, data_dir: str | None = None, now: str | None = None) -> dict",
    "src.m1.service.get_order(session_id: str | None, order_id: str, data_dir: str | None = None, now: str | None = None) -> dict",
    "src.m1.service.pay_order(session_id: str | None, order_id: str, data_dir: str | None = None, now: str | None = None) -> dict",
    "src.m1.service.create_review(session_id: str | None, order_id: str, payload: dict, data_dir: str | None = None, now: str | None = None) -> dict",
    "src.m1.service.create_dispute(session_id: str | None, order_id: str, payload: dict, data_dir: str | None = None, now: str | None = None) -> dict",
    "src.m1.service.list_admin_items(session_id: str | None, status: str | None = None, data_dir: str | None = None, now: str | None = None) -> dict",
    "src.m1.service.approve_item(session_id: str | None, item_id: str, data_dir: str | None = None, now: str | None = None) -> dict",
    "src.m1.service.reject_item(session_id: str | None, item_id: str, payload: dict, data_dir: str | None = None, now: str | None = None) -> dict",
    "src.m1.service.scan_auctions(session_id: str | None, data_dir: str | None = None, now: str | None = None) -> dict",
    "src.m1.service.list_admin_disputes(session_id: str | None, data_dir: str | None = None, now: str | None = None) -> dict",
    "src.m1.service.get_admin_dispute(session_id: str | None, dispute_id: str, data_dir: str | None = None, now: str | None = None) -> dict",
    "src.m1.service.resolve_dispute(session_id: str | None, dispute_id: str, payload: dict, data_dir: str | None = None, now: str | None = None) -> dict",
    "src.m1.service.get_admin_stats(session_id: str | None, data_dir: str | None = None, now: str | None = None) -> dict",
    "src.m1.service.list_admin_audits(session_id: str | None, actor_id: str | None = None, action: str | None = None, from_time: str | None = None, to_time: str | None = None, page: int = 1, page_size: int = 20, data_dir: str | None = None, now: str | None = None) -> dict",
    "src.api.m1.handle_request(method: str, path: str, query: dict | None = None, body: dict | None = None, session_id: str | None = None, data_dir: str | None = None, now: str | None = None) -> tuple[int, dict]"
  ],
  "design_notes": [
    "AC-M1-01：未登录访问受保护接口由各 service 入口统一校验 session_id，缺失或会话过期返回 401；handle_request 将 401 映射为统一错误体 {\"error\":{\"code\":\"UNAUTHORIZED\",\"message\":\"未登录或会话已过期\"}}。受保护页面跳转由应用层依据 GET /api/me 的 401 结果处理，M1 不另造页面路由。",
    "AC-M1-02：POST /api/auth/login 成功返回 user、role 与 redirectTo（STUDENT→/student/market，ADMIN→/admin/review），GET /api/me 返回同一结构，供根页面 / 依据服务端会话角色跳转；导航项与按钮差异由前端按 role 渲染，M1 只提供 role 字段。",
    "AC-M1-03：create_bid、create_order、pay_order、create_review、create_dispute 在会话角色为 ADMIN 时立即返回 403，且在读取/写入数据文件之前完成角色判定，保证 bids、orders、reviews、disputes 数组长度不变；错误体为 {\"error\":{\"code\":\"FORBIDDEN\",\"message\":\"管理员不能参与买卖\"}}。",
    "错误码约定：400 参数校验失败（VALIDATION_ERROR），401 未登录（UNAUTHORIZED），403 角色越权（FORBIDDEN），404 资源不存在或不可见（NOT_FOUND），409 状态冲突（CONFLICT，如重复付款、重复评价、重复争议、出价已结束）。错误响应统一为 {\"error\":{\"code\":string,\"message\":string}}，不包含商品标题等敏感字段。",
    "数据访问：所有 service 函数接受可选 data_dir（默认项目根目录 data）与 now（默认读取 APP_NOW 环境变量，未设置时取当前时间），测试可注入临时数据目录与固定时间；写操作经进程内串行写队列执行“写临时文件+原子 rename”，金额字段一律为整数分。",
    "handle_request 是唯一 HTTP 分发入口，按 method+path 匹配 endpoints 表并调用对应 service 函数，返回 (status_code, body_dict)；接口层不直接读写数据文件，不猜测未声明的内部函数。",
    "GET /api/admin/stats 返回 AdminStats 实体字段集合 {userCount,itemStatusDistribution,orderStatusDistribution,openDisputeCount,activeAuctionCount}，与冻结响应模型一致；AC-M1-03 可通过该接口或直接读取 data/db.json 比对记录数。",
    "GET /api/items/{id} 对普通学生访问他人 PENDING 商品返回 404 且响应体不含标题等敏感字段，满足 AC-APP-C05；非中标者调用 POST /api/orders 返回 403。",
    "时间比较统一使用 APP_NOW：出价时当前时间到达 endTime 视为已结束并返回 409；endTime 必须晚于 APP_NOW，否则创建商品返回 400。"
  ]
}
```
