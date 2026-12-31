# 「前端界面与交互规范」方案与接口设计

## 设计目标
给出「前端界面与交互规范」的接口、数据结构与错误码约定

## 设计要求
写 docs/design-m9.md：接口表、字段表、异常分支

## 验收条款
- 学生端采用卡片网格集市风格，管理员端采用左侧导航加表格工单风格，两者布局结构不同。；验证：运行 pytest tests/ui_check.py -k ac9_1，断言学生集市页 .item-grid 下 .item-card 数量 ≥ 6 且 display 为 grid；断言 /admin/review 存在 .admin-sidebar 与 table 元素；断言两页导航文本集合不相等，退出码为 0。；探针：`python -m pytest tests/ui_check.py -k ac9_1 --maxfail=1`
- 所有主要页面具备明确标题、说明、主操作、筛选区和空状态，不使用 alert 或裸 JSON 作为界面；页面路由固定为 /login、/student/market、/student/items/{id}、/student/my-items（对应 API-10 GET /api/student/items）、/student/orders、/admin/review、/admin/auctions、/admin/disputes、/admin/stats、/admin/audits。；验证：依次访问 /login、/student/market、/student/items/{id}、/student/my-items、/student/orders、/admin/review、/admin/auctions、/admin/disputes、/admin/stats、/admin/audits，断言每页存在 h1 标题、说明文本、至少一个主操作按钮或筛选控件；在无数据账号下访问列表页断言出现空状态文本；断言页面未调用 window.alert。
- 状态使用统一语义色：正常上架绿色、待审核/即将结束橙色、被拒绝/争议/违规红色，价格使用醒目深色。；验证：运行 pytest tests/ui_check.py -k ac9_3，读 .status-badge 的 computedStyle.color：BIDDING 的 R 分量 < G 分量，PENDING 与即将结束 R > G 且 G > B，REJECTED 与争议 R > G 且 R > B；断言 .current-price 的 font-weight ≥ 600 且 RGB 三分量均 < 100，退出码为 0。；探针：`python -m pytest tests/ui_check.py -k ac9_3 --maxfail=1`
- 倒计时在页面上实时刷新，最后两分钟延时和出价被超越有非打扰提示；倒计时以服务端返回的 APP_NOW 与 endTime 差值为基准（页面加载时取一次服务端时间，之后本地每秒递减），延时标记由出价响应中的 extended 字段触发，被超越提示由出价响应或轮询结果触发。；验证：打开商品详情页，记录倒计时文本，等待 3 秒后断言文本变化；将 APP_NOW 设为 endTime-60 秒并出价，断言页面出现“刚刚延时”标记；另一学生出价超过当前用户后，断言页面出现非模态提示条且不阻塞点击。；探针：`打开商品详情页，记录倒计时文本，等待 3 秒后断言文本变化；将 APP_NOW 设为 endTime-60 秒并出价，断言页面出现文本为“刚刚延时”的标记；另一学生出价超过当前用户后，等待不超过 5 秒（页面每 3 秒轮询 GET /api/items/{id} 获取当前价），断言页面出现 class=outbid-toast 的非模态提示条且不阻塞点击。`
- 订单与争议使用步骤条或时间线展示状态流转，支付和评价入口按状态出现。；验证：运行 pytest tests/ui_check.py -k ac9_5，在 /student/orders 断言待付款卡片存在 .order-steps 且含「待付款」「已支付」「已完成」3 个节点，并含「模拟支付」按钮；已支付卡片含「评价」入口且无「模拟支付」按钮；争议卡片存在 .dispute-timeline 且含发起时间与状态 2 段文本，退出码为 0。；探针：`python -m pytest tests/ui_check.py -k ac9_5 --maxfail=1`

## 结构化设计结果
```json
{
  "artifact": "design-v1",
  "endpoints": [],
  "entities": [
    {
      "name": "StatsResponse",
      "fields": {
        "userCount": "int",
        "itemStatusDistribution": "dict[str, int]",
        "orderStatusDistribution": "dict[str, int]",
        "openDisputeCount": "int",
        "activeAuctionCount": "int"
      }
    },
    {
      "name": "UiPageSpec",
      "fields": {
        "route": "str",
        "title": "str",
        "description": "str",
        "primaryAction": "str",
        "filterControls": "list[str]",
        "emptyStateText": "str",
        "layout": "str"
      }
    },
    {
      "name": "UiStatusColor",
      "fields": {
        "status": "str",
        "semanticColor": "str",
        "cssClass": "str"
      }
    },
    {
      "name": "UiCountdownSpec",
      "fields": {
        "serverNowField": "str",
        "endTimeField": "str",
        "pollIntervalSeconds": "int",
        "extensionMarkerText": "str",
        "outbidToastClass": "str"
      }
    },
    {
      "name": "UiOrderStep",
      "fields": {
        "orderStatus": "str",
        "steps": "list[str]",
        "availableActions": "list[str]"
      }
    },
    {
      "name": "UiDisputeTimeline",
      "fields": {
        "disputeStatus": "str",
        "segments": "list[str]",
        "actions": "list[str]"
      }
    }
  ],
  "public_api": [],
  "design_notes": [
    "本模块为纯前端界面与交互规范，不新增服务端 API；所有页面通过冻结契约中的同源 JSON 接口读写数据，不设计新的 HTTP 分发入口，因此 endpoints 与 public_api 为空。",
    "AC9-1：学生端 /student/market 使用 .item-grid 卡片网格布局，.item-card 数量不少于 6 且 display 为 grid；管理员端 /admin/review 使用 .admin-sidebar 左侧导航加 table 工单表格；两页导航文本集合不相等。",
    "AC9-2：固定页面路由为 /login、/student/market、/student/items/{id}、/student/my-items、/student/orders、/admin/review、/admin/auctions、/admin/disputes、/admin/stats、/admin/audits；每页具备 h1 标题、说明文本、主操作按钮或筛选控件、空状态文本，不使用 window.alert 或裸 JSON。",
    "AC9-3：统一语义色由 .status-badge 承载，BIDDING 为绿色（R<G），PENDING 与即将结束为橙色（R>G 且 G>B），REJECTED 与争议为红色（R>G 且 R>B）；.current-price 使用深色且 font-weight >= 600，RGB 三分量均小于 100。",
    "AC9-4：倒计时以服务端返回的 APP_NOW 与 endTime 差值为基准，页面加载时取一次服务端时间后本地每秒递减；出价响应 extended 字段触发“刚刚延时”标记；被超越提示由出价响应或每 3 秒轮询 GET /api/items/{id} 触发，使用 class=outbid-toast 的非模态提示条且不阻塞点击。",
    "AC9-5：/student/orders 使用 .order-steps 展示「待付款」「已支付」「已完成」3 个节点；待付款卡片显示「模拟支付」按钮，已支付卡片显示「评价」入口且不显示「模拟支付」；争议卡片使用 .dispute-timeline 展示发起时间与状态 2 段文本。",
    "错误处理约定：成功响应使用冻结契约状态码；参数错误返回 400 并在页面显示字段级错误；未登录返回 401 并跳转 /login；越权返回 403 或 404 且不泄露敏感字段；冲突返回 409 并在页面显示非模态提示；页面不直接展示裸 JSON。",
    "统计响应模型必须包含 userCount、itemStatusDistribution、orderStatusDistribution、openDisputeCount、activeAuctionCount 五个字段，与冻结契约一致。",
    "本模块不实现 src/m9/service.py 或 src/m9/models.py 中的可调用入口；界面规范由前端页面与测试直接验证，不声明未实现的 Python 公开 API。"
  ]
}
```
