# 「商品浏览、筛选与详情」方案与接口设计

## 设计目标
给出「商品浏览、筛选与详情」的接口、数据结构与错误码约定

## 设计要求
写 docs/design-m3.md：接口表、字段表、异常分支

## 验收条款
- 商品列表支持关键词、分类、价格区间、状态筛选、排序和分页，非法分页或价格区间返回 400。；验证：调用 GET /api/items?keyword=书&category=BOOK&minPriceCents=0&maxPriceCents=5000&status=BIDDING&sort=endTimeAsc&page=1&pageSize=12，断言 200 且返回项均满足分类与价格区间；调用 GET /api/items?page=0 断言 400；调用 GET /api/items?minPriceCents=5000&maxPriceCents=1000 断言 400。
- M3 模块的公开接口在独立测试中可完成核心行为（不启动应用服务）

## 结构化设计结果
```json
{
  "artifact": "design-v1",
  "endpoints": [
    {
      "id": "M3-GET-ITEMS",
      "method": "GET",
      "path": "/api/items",
      "success_status": 200,
      "error_statuses": [
        400
      ],
      "request": {
        "query": {
          "keyword": {
            "type": "string",
            "required": false,
            "description": "标题/描述关键词，大小写不敏感包含匹配"
          },
          "category": {
            "type": "string",
            "required": false,
            "enum": [
              "BOOK",
              "ELECTRONICS",
              "DAILY",
              "OTHER"
            ]
          },
          "minPriceCents": {
            "type": "integer",
            "required": false,
            "minimum": 0
          },
          "maxPriceCents": {
            "type": "integer",
            "required": false,
            "minimum": 0
          },
          "status": {
            "type": "string",
            "required": false,
            "enum": [
              "PENDING",
              "BIDDING",
              "ENDED",
              "SOLD",
              "REJECTED"
            ]
          },
          "sort": {
            "type": "string",
            "required": false,
            "enum": [
              "endTimeAsc",
              "endTimeDesc",
              "currentPriceAsc",
              "currentPriceDesc",
              "createdAtDesc"
            ],
            "default": "endTimeAsc"
          },
          "page": {
            "type": "integer",
            "required": false,
            "minimum": 1,
            "default": 1
          },
          "pageSize": {
            "type": "integer",
            "required": false,
            "minimum": 1,
            "maximum": 100,
            "default": 12
          }
        }
      },
      "response": {
        "status": 200,
        "body": {
          "items": "ItemCard[]",
          "page": "integer",
          "pageSize": "integer",
          "total": "integer",
          "totalPages": "integer"
        }
      }
    },
    {
      "id": "M3-GET-ITEM-DETAIL",
      "method": "GET",
      "path": "/api/items/{param}",
      "success_status": 200,
      "error_statuses": [
        401,
        404
      ],
      "request": {
        "path": {
          "param": {
            "type": "string",
            "required": true,
            "description": "商品 id"
          }
        }
      },
      "response": {
        "status": 200,
        "body": {
          "item": "ItemDetail",
          "bids": "BidRecord[]",
          "bidCount": "integer",
          "canBid": "boolean",
          "minNextBidCents": "integer"
        }
      }
    }
  ],
  "entities": [
    {
      "name": "ItemCard",
      "fields": {
        "id": "string",
        "title": "string",
        "category": "string",
        "status": "string",
        "startPriceCents": "integer",
        "currentPriceCents": "integer",
        "minIncrementCents": "integer",
        "bidCount": "integer",
        "endTime": "string",
        "createdAt": "string"
      }
    },
    {
      "name": "ItemDetail",
      "fields": {
        "id": "string",
        "title": "string",
        "description": "string",
        "category": "string",
        "status": "string",
        "startPriceCents": "integer",
        "currentPriceCents": "integer",
        "minIncrementCents": "integer",
        "bidCount": "integer",
        "endTime": "string",
        "createdAt": "string",
        "sellerId": "string",
        "sellerName": "string",
        "rejectReason": "string",
        "highestBidderId": "string",
        "highestBidderName": "string"
      }
    },
    {
      "name": "BidRecord",
      "fields": {
        "id": "string",
        "itemId": "string",
        "bidderId": "string",
        "bidderName": "string",
        "amountCents": "integer",
        "createdAt": "string"
      }
    },
    {
      "name": "ItemListResponse",
      "fields": {
        "items": "ItemCard[]",
        "page": "integer",
        "pageSize": "integer",
        "total": "integer",
        "totalPages": "integer"
      }
    },
    {
      "name": "ItemDetailResponse",
      "fields": {
        "item": "ItemDetail",
        "bids": "BidRecord[]",
        "bidCount": "integer",
        "canBid": "boolean",
        "minNextBidCents": "integer"
      }
    }
  ],
  "public_api": [
    "src.m3.models.ItemCard",
    "src.m3.models.ItemDetail",
    "src.m3.models.BidRecord",
    "src.m3.models.ItemListResponse",
    "src.m3.models.ItemDetailResponse",
    "src.m3.service.list_items(keyword: str | None = None, category: str | None = None, min_price_cents: int | None = None, max_price_cents: int | None = None, status: str | None = None, sort: str = 'endTimeAsc', page: int = 1, page_size: int = 12, data_dir: str | None = None, now: str | None = None) -> dict",
    "src.m3.service.get_item_detail(item_id: str, viewer_id: str | None = None, viewer_role: str | None = None, data_dir: str | None = None, now: str | None = None) -> dict",
    "src.api.m3.handle_request(method: str, path: str, query: dict | None = None, body: dict | None = None, session: dict | None = None, data_dir: str | None = None, now: str | None = None) -> tuple[int, dict]"
  ],
  "design_notes": [
    "AC-M3-02：GET /api/items 返回 items 数组，每项 ItemCard 含 category、title、currentPriceCents、bidCount、endTime、status，供学生集市卡片网格渲染分类占位图、标题、¥当前价、出价次数、倒计时和状态标签。",
    "AC-M3-01：GET /api/items 支持 keyword、category、minPriceCents、maxPriceCents、status、sort、page、pageSize；page<1、pageSize<1 或 >100、minPriceCents>maxPriceCents、非法 category/status/sort 均返回 400。",
    "GET /api/items/{id} 返回 ItemDetail 与 bids 出价记录、bidCount、canBid、minNextBidCents，供详情页展示出价记录与出价入口；未登录返回 401，商品不存在或普通学生访问他人 PENDING 商品返回 404 且不泄露标题。",
    "金额字段均为整数分；时间比较统一使用 APP_NOW（now 参数可注入），不直接读取系统当前时间。",
    "错误响应统一为 {\"error\": {\"code\": string, \"message\": string}}；400 参数错误、401 未登录、404 不存在或越权隐藏、403 角色越权。",
    "测试通过带 data_dir 与 now 的 service 公开入口验证数据行为，不依赖工作区默认 data/ 或 monkeypatch.chdir；HTTP 分发入口唯一为 src.api.m3.handle_request。"
  ]
}
```
