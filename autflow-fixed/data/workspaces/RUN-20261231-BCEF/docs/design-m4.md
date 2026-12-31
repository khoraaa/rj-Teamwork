# 「竞价出价与并发控制」方案与接口设计

## 设计目标
给出「竞价出价与并发控制」的接口、数据结构与错误码约定

## 设计要求
写 docs/design-m4.md：接口表、字段表、异常分支

## 验收条款
- 首次出价可等于起拍价，之后每次至少为当前价加最小加价幅度。；验证：商品起拍价 1000 分、最小加价 100 分；学生 B 调用 POST /api/items/{id}/bids 传 amountCents=1000，断言 201；学生 C 传 amountCents=1050，断言 409；学生 C 传 amountCents=1100，断言 201；查询 GET /api/items/{id}/bids 断言两条记录金额分别为 1000、1100。
- 卖家不能对自己的商品出价（返回 403，优先于状态校验），未审核（PENDING/REJECTED）、已关闭或已到结束时间的商品不能出价（返回 409）；APP_NOW 通过环境变量 APP_NOW 注入，测试修改后重启服务生效；API-9 的 409 覆盖商品状态不可出价、出价金额不足、并发出价冲突三类原因。；验证：卖家调用 POST /api/items/{id}/bids 断言 403；对 PENDING 商品出价断言 409；对已关闭商品出价断言 409；将 APP_NOW 设为等于 endTime 后出价断言 409。
- 同一商品并发出价相同金额时只有一个成功，其余返回 409，不出现 500。；验证：用 10 个并发请求同时调用 POST /api/items/{id}/bids 传相同 amountCents=当前价+最小加价，断言响应状态码集合为 {201,409}，201 数量为 1，无 500；查询出价记录断言该金额仅一条。
- M4 模块的公开接口在独立测试中可完成核心行为（不启动应用服务）

## 结构化设计结果
```json
{
  "artifact": "design-v1",
  "endpoints": [
    {
      "id": "M4-GET-BIDS",
      "method": "GET",
      "path": "/api/items/{param}/bids",
      "success_status": 200,
      "error_statuses": [
        401
      ],
      "request": {
        "path": {
          "param": "string，商品 id，必填"
        },
        "query": {},
        "body": null
      },
      "response": {
        "status": 200,
        "body": {
          "itemId": "string",
          "bids": "Bid[]，按 amountCents 升序、createdAt 升序排列"
        }
      }
    },
    {
      "id": "M4-POST-BIDS",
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
          "param": "string，商品 id，必填"
        },
        "body": {
          "amountCents": "integer，必填，正整数，单位分"
        }
      },
      "response": {
        "status": 201,
        "body": {
          "bid": "Bid",
          "item": "Item"
        }
      }
    }
  ],
  "entities": [
    {
      "name": "Bid",
      "description": "出价记录，对应 data/db.json 的 bids 数组元素",
      "fields": {
        "id": "string，出价唯一 id",
        "itemId": "string，商品 id",
        "bidderId": "string，出价学生 id",
        "amountCents": "integer，出价金额，单位分",
        "createdAt": "string，ISO 8601 业务时间（来自 APP_NOW）"
      },
      "required": [
        "id",
        "itemId",
        "bidderId",
        "amountCents",
        "createdAt"
      ]
    },
    {
      "name": "Item",
      "description": "商品实体，本模块只读取与更新其竞价相关字段，字段集合与 data/db.json 的 items 元素一致",
      "fields": {
        "id": "string，商品 id",
        "sellerId": "string，卖家学生 id",
        "title": "string，商品标题",
        "description": "string，商品描述",
        "category": "string，枚举 BOOK/ELECTRONICS/DAILY/OTHER",
        "startPriceCents": "integer，起拍价，单位分",
        "minIncrementCents": "integer，最小加价幅度，单位分",
        "currentPriceCents": "integer，当前价，单位分；无出价时等于 startPriceCents",
        "bidCount": "integer，出价次数",
        "highestBidderId": "string|null，当前最高出价者 id",
        "endTime": "string，ISO 8601 结束时间",
        "status": "string，枚举 PENDING/BIDDING/CLOSED/REJECTED",
        "rejectReason": "string|null，拒绝原因",
        "createdAt": "string，ISO 8601 创建时间",
        "updatedAt": "string，ISO 8601 更新时间"
      },
      "required": [
        "id",
        "sellerId",
        "title",
        "description",
        "category",
        "startPriceCents",
        "minIncrementCents",
        "currentPriceCents",
        "bidCount",
        "highestBidderId",
        "endTime",
        "status",
        "createdAt",
        "updatedAt"
      ]
    },
    {
      "name": "BidListResponse",
      "description": "GET /api/items/{param}/bids 的响应体",
      "fields": {
        "itemId": "string",
        "bids": "Bid[]"
      },
      "required": [
        "itemId",
        "bids"
      ]
    },
    {
      "name": "BidCreateResponse",
      "description": "POST /api/items/{param}/bids 的响应体",
      "fields": {
        "bid": "Bid",
        "item": "Item"
      },
      "required": [
        "bid",
        "item"
      ]
    }
  ],
  "public_api": [
    "src.m4.models.Bid",
    "src.m4.models.Item",
    "src.m4.models.BidListResponse",
    "src.m4.models.BidCreateResponse",
    "src.m4.service.list_bids(item_id: str, data_dir: str | None = None, now: str | None = None) -> dict",
    "src.m4.service.place_bid(item_id: str, bidder_id: str, amount_cents: int, data_dir: str | None = None, now: str | None = None) -> dict"
  ],
  "design_notes": [
    "AC 覆盖：首次出价可等于起拍价、之后至少为当前价加最小加价幅度，由 place_bid 校验 amount_cents >= currentPriceCents + minIncrementCents（无出价时 currentPriceCents 视为 startPriceCents，且允许等于 startPriceCents）；不满足返回 409。",
    "AC 覆盖：卖家不能对自己的商品出价返回 403，且该判断优先于商品状态与时间校验；未审核（PENDING/REJECTED）、已关闭（CLOSED）或 APP_NOW >= endTime 的商品出价返回 409。",
    "AC 覆盖：并发出价相同金额只有一个成功，其余返回 409，不出现 500；place_bid 在进程内串行写队列内完成“读取-校验-写入-原子 rename”，并在队列内再次校验金额与当前价，保证该金额仅一条记录。",
    "AC 覆盖：GET /api/items/{param}/bids 返回两条记录金额分别为 1000、1100，响应体为 BidListResponse（itemId + bids 数组），bids 按 amountCents 升序、createdAt 升序排列。",
    "错误码约定：401 未登录（由接口层会话校验后抛出/返回）；403 卖家自出价或管理员出价；409 覆盖商品状态不可出价、出价金额不足、并发出价冲突三类原因，响应体含 error 字段与 reason 枚举（ITEM_NOT_BIDDABLE / BID_TOO_LOW / BID_CONFLICT）；400 仅用于请求体参数校验失败（amountCents 非正整数或缺失），由接口层在调用 service 前完成。",
    "时间规则：now 参数缺省时读取环境变量 APP_NOW；出价时 now >= item.endTime 视为已结束返回 409。所有金额均为整数分，不使用浮点数。",
    "数据访问：data_dir 缺省为项目根目录 data；所有写操作经进程内串行写队列执行“写临时文件+原子 rename”，与扫描、下单、支付、争议裁决、评价共用同一队列。",
    "接口层（src/api/*.py）只能调用 public_api 中声明的 list_bids 与 place_bid，不得自造内部入口；独立测试可直接调用 service 公开入口并注入 data_dir 与 now，无需启动应用服务。",
    "缺口：本模块不实现会话校验与 HTTP 分发，401/400 由接口层按冻结契约处理；本模块不实现到期扫描与延时逻辑，仅保证出价时按 APP_NOW 判定结束时间。"
  ]
}
```
