# 「拍卖延时与到期扫描」方案与接口设计

## 设计目标
给出「拍卖延时与到期扫描」的接口、数据结构与错误码约定

## 设计要求
写 docs/design-m5.md：接口表、字段表、异常分支

## 验收条款
- 结束前最后两分钟内的出价将结束时间延长两分钟，可反复延长，每次延长有记录。；验证：将 APP_NOW 设为 endTime-60 秒，学生出价成功 201 后查询商品，断言 endTime 等于原 endTime+120 秒；再次将 APP_NOW 设为新 endTime-60 秒并出价，断言 endTime 再增加 120 秒；调用 GET /api/items/{id}/extensions 断言记录数为 2。
- 管理员触发拍卖扫描后，到期商品关闭并选出最高出价者；无人出价则无中标者；扫描按商品逐个在单事务内完成“判定到期→关闭→选最高出价者”，已关闭商品重复扫描不改变结果且返回 200；扫描与出价并发时以商品级互斥串行化，扫描先提交则后续出价返回 409，出价先提交则扫描以最新出价选出中标者，不出现重复中标或 500。；验证：将 APP_NOW 设为商品 endTime 之后，管理员调用 POST /api/admin/auctions/scan，断言 200；查询商品断言 status=CLOSED 且 winnerId 为最高出价学生；对无出价商品断言 status=CLOSED 且 winnerId 为 null。
- M5 模块的公开接口在独立测试中可完成核心行为（不启动应用服务）

## 结构化设计结果
```json
{
  "artifact": "design-v1",
  "endpoints": [
    {
      "id": "EP-M5-01",
      "method": "GET",
      "path": "/api/items/{param}/extensions",
      "success_status": 200,
      "error_statuses": [
        401
      ],
      "request": {
        "path_params": {
          "param": {
            "type": "string",
            "required": true,
            "description": "商品 ID"
          }
        },
        "query": {},
        "body": null
      },
      "response": {
        "status": 200,
        "body": {
          "itemId": "string",
          "extensions": [
            {
              "id": "string",
              "itemId": "string",
              "bidId": "string",
              "previousEndTime": "string",
              "newEndTime": "string",
              "extendedSeconds": "integer",
              "createdAt": "string"
            }
          ],
          "total": "integer"
        }
      }
    },
    {
      "id": "EP-M5-02",
      "method": "POST",
      "path": "/api/admin/auctions/scan",
      "success_status": 200,
      "error_statuses": [
        401,
        403
      ],
      "request": {
        "path_params": {},
        "query": {},
        "body": null
      },
      "response": {
        "status": 200,
        "body": {
          "scanId": "string",
          "scannedAt": "string",
          "scannedCount": "integer",
          "closedCount": "integer",
          "unchangedCount": "integer",
          "results": [
            {
              "itemId": "string",
              "status": "string",
              "winnerId": "string|null",
              "winningBidId": "string|null",
              "winningPriceCents": "integer|null",
              "changed": "boolean"
            }
          ]
        }
      }
    }
  ],
  "entities": [
    {
      "name": "Item",
      "fields": {
        "id": "string",
        "sellerId": "string",
        "title": "string",
        "description": "string",
        "category": "string",
        "startPriceCents": "integer",
        "minIncrementCents": "integer",
        "currentPriceCents": "integer",
        "endTime": "string",
        "status": "string",
        "winnerId": "string|null",
        "winningBidId": "string|null",
        "rejectReason": "string|null",
        "createdAt": "string",
        "updatedAt": "string"
      }
    },
    {
      "name": "Bid",
      "fields": {
        "id": "string",
        "itemId": "string",
        "bidderId": "string",
        "amountCents": "integer",
        "createdAt": "string"
      }
    },
    {
      "name": "Extension",
      "fields": {
        "id": "string",
        "itemId": "string",
        "bidId": "string",
        "previousEndTime": "string",
        "newEndTime": "string",
        "extendedSeconds": "integer",
        "createdAt": "string"
      }
    },
    {
      "name": "AuctionScan",
      "fields": {
        "id": "string",
        "scannedAt": "string",
        "scannedCount": "integer",
        "closedCount": "integer",
        "unchangedCount": "integer",
        "results": "array"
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
    "src.m5.models.Item",
    "src.m5.models.Bid",
    "src.m5.models.Extension",
    "src.m5.models.AuctionScan",
    "src.m5.models.Audit",
    "src.m5.service.list_extensions(item_id: str, data_dir: str | None = None) -> dict",
    "src.m5.service.extend_auction_if_needed(item_id: str, bid_id: str, now: str | None = None, data_dir: str | None = None) -> dict",
    "src.m5.service.scan_expired_auctions(now: str | None = None, data_dir: str | None = None) -> dict",
    "src.m5.service.handle_request(method: str, path: str, query: dict | None = None, body: dict | None = None, session: dict | None = None, data_dir: str | None = None, now: str | None = None) -> tuple[int, dict]"
  ],
  "design_notes": [
    "AC-M5-01：POST /api/items/{id}/bids 成功出价后，若 APP_NOW 处于 endTime 前 120 秒内（含边界），在同一商品级互斥与写队列事务内将 endTime 增加 120 秒并追加 Extension 记录；可反复延长，每次记录 previousEndTime、newEndTime、bidId、extendedSeconds=120。",
    "AC-M5-02：POST /api/admin/auctions/scan 按商品逐个在单事务内完成“判定到期→关闭→选最高出价者”；到期且无人出价时 status=CLOSED、winnerId=null；已关闭商品重复扫描不改变结果且返回 200。",
    "并发控制：扫描与出价均以商品级互斥串行化；扫描先提交则后续出价返回 409；出价先提交则扫描以最新出价选出中标者；不出现重复中标或 500。",
    "错误码：未登录 401；非管理员调用扫描 403；出价时商品已结束或已关闭 409；参数/路径非法 400；成功扫描 200。",
    "时间统一读取 APP_NOW；金额统一为整数分；所有写操作经进程内串行写队列执行临时文件+原子 rename。",
    "GET /api/items/{id}/extensions 返回 {itemId, extensions, total}，extensions 按 createdAt 升序；测试可直接调用 src.m5.service.list_extensions 与 scan_expired_auctions 验证核心行为。",
    "handle_request 为 M5 唯一 HTTP 分发入口，仅处理 /api/items/{param}/extensions 与 /api/admin/auctions/scan；接口层不得猜测其他内部函数。"
  ]
}
```
