# 「四角色工作台前端 UI 与交互规范」方案与接口设计

## 设计目标
给出「四角色工作台前端 UI 与交互规范」的接口、数据结构与错误码约定

## 设计要求
写 docs/design-m9.md：接口表、字段表、异常分支

## 验收条款
- 四角色登录后默认首页不同：管理员 /admin/dashboard，主管 /supervisor/dashboard，仓管员 /operator/tasks，货主 /owner/dashboard；导航文本集合分别为管理员 [汇总,仓库,货主,SKU,账号,审计]、主管 [本仓看板,库存批次,盘点任务,过期批次,审计,统计]、仓管员五队列标题 [待收货/待上架,待拣货,待打包,待发货,盘点录入]、货主 [我的库存,我的批次,入库计划,出库单,库存流水]。；验证：用 Playwright 分别登录 README 中四类账号；断言登录后 location.pathname 分别等于上述路径；读取主导航可见文本，断言管理员、主管、货主导航文本集合完全等于上列集合，仓管员页面出现五个队列标题且每个元素可见；读取 h1 文本非空。
- 界面隔离不是按钮灰掉：管理员页面不存在名为收货、发货、拣货、打包、审批盘点的按钮；主管页面不存在收货、拣货、打包、发货按钮；仓管员页面不存在仓库管理、货主管理、账号管理、审批盘点入口；货主页面不存在平台管理、仓库管理、货主管理、审批入口。；验证：Playwright 分别进入四角色默认首页与主导航可达页面；用 getByRole('button', {name:正则}) 统计：管理员匹配 /收货；探针：发货
- 仓管员任务队列：/operator/tasks 显示五个队列及待办数，每条任务显示订单或批次、SKU、数量、库位、时间与下一步按钮；完成拣货后任务从待拣货队列消失并进入待打包队列，出现成功 toast，window.alert 调用次数为 0。；验证：通过 API 准备一个 allocated 订单并锁定批次；Playwright 登录仓管员访问 /operator/tasks，断言五个队列标题与计数元素存在，待拣货队列行包含订单号、SKU、数量、库位、时间与按钮“拣货”；点击拣货并确认，等待请求完成；断言待拣货队列该订单行数量为 0、待打包队列出现该订单且计数增加 1、页面出现文本“拣货成功”；监听 dialog，断言 window.alert 调用次数为 0。
- 批次表与部分分配展示：批次表默认按到期日升序，列包含到期日、批次、库位、数量、锁定量、可用量、状态，数量列右对齐，过期标签使用红色语义；出库单详情显示“已分配 X / 未分配 Y”和按到期日升序的锁定批次小表，仅 partially_allocated 或 created 且未分配数量大于 0 时显示重试分配按钮，allocated 不显示该按钮。；验证：准备三个到期日不同批次和一个部分分配出库单；货主登录访问 /owner/batches，断言表头顺序含 [到期日,批次,库位,数量,锁定量,可用量,状态]，到期日列文本按升序排列，数量列 computedStyle.textAlign 为 right，过期批次标签的 computedStyle.color 等于 #C0392B 对应 rgb；访问 /owner/outbound-orders/{id}，断言出现文本“已分配 12 / 未分配 8”，锁定批次小表到期日升序，重试分配按钮可见；将订单补分配为 allocated 后刷新，断言重试分配按钮不存在。
- 危险操作确认：仓管员发货前出现模态确认，显示订单号与批次分配数量，取消不发送 POST /api/outbound-orders/{id}/ship，确认只发送一次；货主取消出库单确认显示将释放的锁定量；主管驳回盘点时空理由不能提交，填写理由后才发送 POST /api/count-tasks/{id}/reject。；验证：Playwright 监听 POST /api/outbound-orders/{id}/ship、POST /api/outbound-orders/{id}/cancel、POST /api/count-tasks/{id}/reject 请求计数；点击发货打开模态，断言文本含订单号和“批次数量”，点击取消后请求计数 0，再次点击并确认后计数 1；货主在 allocated 订单点击取消，断言模态含“释放锁定量 4”，取消后请求计数 0；主管在 review 盘点任务点击驳回，断言未填理由时提交按钮 disabled 或提交后请求计数 0 且显示“请填写驳回理由”，填写理由后提交计数 1。
- 空、加载、错误三态：列表接口返回空数组时页面显示“暂无数据”；接口延迟 2 秒时出现加载中或骨架元素；接口返回 500 时页面显示“加载失败”和“重试”按钮，不把裸 JSON 直接显示为页面主体。；验证：Playwright 拦截 GET /api/batches：分别 fulfill 空 items、延迟 2000ms 后返回 items、返回 500 且 body 含 code 的 JSON；访问 /owner/batches 或 /supervisor/inventory；断言空响应后出现文本“暂无数据”，延迟期间出现文本“加载中”或带 aria-busy=true 的骨架，500 后出现文本“加载失败”与按钮“重试”；断言页面可见文本不含连续花括号包围的 JSON 响应体。
- 主管盘点任务页展示状态、差异数和待审批标识；任务详情显示快照数量、实盘数量和差异，差异为正用绿色、为负用红色；审批和驳回按钮位于详情操作区。；验证：准备一个 review 盘点任务，快照 10、实盘 7；主管登录访问 /supervisor/count-tasks，断言任务卡片出现状态 review、差异数 -3、文本“待审批”；点击进入详情，断言显示快照 10、实盘 7、差异 -3，差异元素 computedStyle.color 等于 #C0392B 对应 rgb；页面存在按钮“审批通过”和“驳回”。
- 桌面端 1280×800 下页面无横向滚动，所有关键页面有可见 h1、筛选栏或队列切换、主操作按钮；不出现 alert 对话框。；验证：Playwright 设置 viewport 1280×800，分别访问四角色默认首页及 /owner/outbound-orders/{id}、/supervisor/count-tasks；断言 document.documentElement.scrollWidth<=window.innerWidth、h1 可见且非空、页面存在文本“筛选”的表单或队列切换区域、存在主操作按钮；执行核心点击流程期间 dialog 事件次数为 0。

## 结构化设计结果
```json
{
  "artifact": "design-v1",
  "endpoints": [],
  "entities": [
    {
      "name": "ReleaseResult",
      "description": "冻结响应模型，字段集合恰好为 batchId、quantity、released。",
      "exact": true,
      "fields": [
        {
          "name": "batchId",
          "type": "string",
          "required": true
        },
        {
          "name": "quantity",
          "type": "number",
          "required": true
        },
        {
          "name": "released",
          "type": "boolean",
          "required": true
        }
      ]
    },
    {
      "name": "ErrorResponse",
      "description": "统一错误响应外壳，前端只读取 code 与 message，不展示裸 JSON。",
      "fields": [
        {
          "name": "code",
          "type": "string",
          "required": true
        },
        {
          "name": "message",
          "type": "string",
          "required": true
        }
      ]
    },
    {
      "name": "RoleWorkspaceSpec",
      "description": "四角色工作台配置：默认首页、主导航文本集合、队列标题和禁止渲染的控件。",
      "fields": [
        {
          "name": "role",
          "type": "string",
          "required": true,
          "notes": "admin|supervisor|operator|owner"
        },
        {
          "name": "homePath",
          "type": "string",
          "required": true
        },
        {
          "name": "navItems",
          "type": "array<string>",
          "required": true
        },
        {
          "name": "queueTitles",
          "type": "array<string>",
          "required": true,
          "notes": "非仓管员为空数组"
        },
        {
          "name": "forbiddenControls",
          "type": "array<string>",
          "required": true
        }
      ]
    },
    {
      "name": "QueueSpec",
      "description": "仓管员任务队列配置，五个队列标题固定。",
      "fields": [
        {
          "name": "key",
          "type": "string",
          "required": true
        },
        {
          "name": "title",
          "type": "string",
          "required": true
        },
        {
          "name": "actionLabel",
          "type": "string",
          "required": true
        },
        {
          "name": "emptyText",
          "type": "string",
          "required": true
        }
      ]
    },
    {
      "name": "BatchRowView",
      "description": "批次表视图行，展示列固定为到期日、批次、库位、数量、锁定量、可用量、状态。",
      "fields": [
        {
          "name": "batchId",
          "type": "string",
          "required": true
        },
        {
          "name": "expiryDate",
          "type": "string",
          "required": true
        },
        {
          "name": "batchLabel",
          "type": "string",
          "required": true
        },
        {
          "name": "location",
          "type": "string",
          "required": true
        },
        {
          "name": "quantity",
          "type": "number",
          "required": true
        },
        {
          "name": "reserved",
          "type": "number",
          "required": true
        },
        {
          "name": "availableQuantity",
          "type": "number",
          "required": true
        },
        {
          "name": "status",
          "type": "string",
          "required": true
        },
        {
          "name": "expired",
          "type": "boolean",
          "required": true
        }
      ]
    },
    {
      "name": "AllocationView",
      "description": "出库单详情中的锁定批次小表行。",
      "fields": [
        {
          "name": "batchId",
          "type": "string",
          "required": true
        },
        {
          "name": "batchLabel",
          "type": "string",
          "required": true
        },
        {
          "name": "expiryDate",
          "type": "string",
          "required": true
        },
        {
          "name": "location",
          "type": "string",
          "required": true
        },
        {
          "name": "quantity",
          "type": "number",
          "required": true
        }
      ]
    },
    {
      "name": "OutboundOrderView",
      "description": "出库单详情视图模型，包含已分配/未分配数量和重试分配可见性。",
      "fields": [
        {
          "name": "id",
          "type": "string",
          "required": true
        },
        {
          "name": "orderNo",
          "type": "string",
          "required": true
        },
        {
          "name": "status",
          "type": "string",
          "required": true
        },
        {
          "name": "quantity",
          "type": "number",
          "required": true
        },
        {
          "name": "allocatedQuantity",
          "type": "number",
          "required": true
        },
        {
          "name": "unallocatedQuantity",
          "type": "number",
          "required": true
        },
        {
          "name": "allocations",
          "type": "array<AllocationView>",
          "required": true
        },
        {
          "name": "canRetryAllocate",
          "type": "boolean",
          "required": true
        }
      ]
    },
    {
      "name": "CountTaskView",
      "description": "盘点任务卡片与详情视图模型。",
      "fields": [
        {
          "name": "id",
          "type": "string",
          "required": true
        },
        {
          "name": "status",
          "type": "string",
          "required": true
        },
        {
          "name": "snapshotQuantity",
          "type": "number",
          "required": true
        },
        {
          "name": "countedQuantity",
          "type": "number",
          "required": true
        },
        {
          "name": "difference",
          "type": "number",
          "required": true
        },
        {
          "name": "pendingApproval",
          "type": "boolean",
          "required": true
        },
        {
          "name": "batchId",
          "type": "string",
          "required": true
        },
        {
          "name": "skuId",
          "type": "string",
          "required": true
        }
      ]
    },
    {
      "name": "QueueTaskView",
      "description": "仓管员队列任务行视图模型。",
      "fields": [
        {
          "name": "taskId",
          "type": "string",
          "required": true
        },
        {
          "name": "queue",
          "type": "string",
          "required": true,
          "notes": "receive|pick|pack|ship|count"
        },
        {
          "name": "refType",
          "type": "string",
          "required": true,
          "notes": "order|batch"
        },
        {
          "name": "refNo",
          "type": "string",
          "required": true
        },
        {
          "name": "sku",
          "type": "string",
          "required": true
        },
        {
          "name": "quantity",
          "type": "number",
          "required": true
        },
        {
          "name": "location",
          "type": "string",
          "required": true
        },
        {
          "name": "time",
          "type": "string",
          "required": true
        },
        {
          "name": "actionLabel",
          "type": "string",
          "required": true
        }
      ]
    },
    {
      "name": "AsyncViewState",
      "description": "列表/详情异步三态视图状态。",
      "fields": [
        {
          "name": "status",
          "type": "string",
          "required": true,
          "notes": "idle|loading|success|empty|error"
        },
        {
          "name": "message",
          "type": "string|null",
          "required": true
        },
        {
          "name": "errorCode",
          "type": "string|null",
          "required": true
        },
        {
          "name": "retryable",
          "type": "boolean",
          "required": true
        }
      ]
    },
    {
      "name": "ConfirmDialogModel",
      "description": "页面模态确认模型，禁止使用浏览器 alert/confirm/prompt。",
      "fields": [
        {
          "name": "title",
          "type": "string",
          "required": true
        },
        {
          "name": "bodyLines",
          "type": "array<string>",
          "required": true
        },
        {
          "name": "confirmLabel",
          "type": "string",
          "required": true
        },
        {
          "name": "cancelLabel",
          "type": "string",
          "required": true
        },
        {
          "name": "danger",
          "type": "boolean",
          "required": true
        },
        {
          "name": "requiresReason",
          "type": "boolean",
          "required": true
        }
      ]
    }
  ],
  "public_api": [
    "src.api.m9.render_workbench_html() -> str"
  ],
  "design_notes": [
    "范围与模块导出：本模块交付四角色工作台前端 UI 与交互规范，不设计、不新增任何服务端 /api 端点，因此 endpoints 为空。唯一允许的 Python 文件 src/api/m9.py 公开 src.api.m9.render_workbench_html() -> str，返回完整 HTML 文档字符串（含 CSS 设计令牌、SPA 根节点、History API 客户端路由和统一 fetch/错误处理封装），不读写业务数据，不依赖 data/ 或工作目录。src.app:create_app 的根页面 / 及非 /api 导航路径回退调用该函数；/api/* 仍由冻结 API 路由处理。页面全部为客户端路由。",
    "页面地图与登录：/login；管理员 /admin/dashboard、/admin/warehouses、/admin/owners、/admin/skus、/admin/accounts、/admin/audit；主管 /supervisor/dashboard、/supervisor/inventory、/supervisor/count-tasks、/supervisor/count-tasks/{id}、/supervisor/expired-batches、/supervisor/audit、/supervisor/statistics；仓管员 /operator/tasks；货主 /owner/dashboard、/owner/inventory、/owner/batches、/owner/inbound-orders、/owner/outbound-orders、/owner/outbound-orders/{id}、/owner/stock-ledger。POST /api/session 接受 200/201，返回 token 与 user.role；前端归一化角色为 admin、supervisor、operator、owner，使用 Authorization: Bearer <token>，不另造会话头。登录成功用 history.replaceState 跳转，location.pathname 必须精确为 admin→/admin/dashboard、supervisor→/supervisor/dashboard、operator→/operator/tasks、owner→/owner/dashboard。登录失败在表单内显示 message，不使用 alert；未登录访问受保护页面跳 /login，401 时清 token。",
    "导航文本与界面隔离：主导航使用 nav[aria-label=主导航]，其可见文本集合精确为：管理员 [汇总,仓库,货主,SKU,账号,审计]；主管 [本仓看板,库存批次,盘点任务,过期批次,审计,统计]；货主 [我的库存,我的批次,入库计划,出库单,库存流水]；仓管员页面通过队列切换显示五个队列标题 [待收货/待上架,待拣货,待打包,待发货,盘点录入]。用户菜单、退出等放在 header，不进入主导航。隔离采用条件渲染而非禁用：管理员不渲染名为收货/发货/拣货/打包/审批盘点的按钮；主管不渲染收货/拣货/打包/发货按钮；仓管员不渲染仓库管理/货主管理/账号管理/审批盘点入口；货主不渲染平台管理/仓库管理/货主管理/审批入口。所有关键页面有可见且非空的 h1。",
    "前端消费的接口表（仅引用冻结路由）：登录 POST /api/session；管理员基础数据 GET/POST /api/warehouses、/api/owners、/api/skus、/api/accounts；入库 GET/POST /api/inbound-orders 与 POST /api/inbound-orders/{id}/receive、/cancel；出库 GET/POST /api/outbound-orders 与 POST /{id}/allocate、/cancel、/pick、/pack、/ship；批次 GET /api/batches、/api/batches/{id}；盘点 GET/POST /api/count-tasks 与 POST /{id}/count、/submit、/approve、/reject；库存流水 GET /api/stock-ledger；审计 GET /api/audit-logs；看板 GET /api/dashboard/summary；维护 POST /api/maintenance/expire-check。列表统一带 page/pageSize 与筛选参数，页面提供文本为「筛选」的筛选栏。创建按 201、动作按 200 处理，同时接受冻结契约允许的 200/201 成功码范围；权限最终由后端 403/404 裁决，前端不自行扩大数据范围。",
    "批次表字段与展示：GET /api/batches 的 items 映射为 BatchRowView。表头顺序固定为 [到期日,批次,库位,数量,锁定量,可用量,状态]；默认按 expiryDate 升序，同日按 batchId 升序；表头固定 sticky，行高 40-44px；数量、锁定量、可用量列 text-align:right。过期判定优先使用响应 expired 字段，缺失时兼容 status=expired 或按业务日期与 expiryDate 比较；过期标签文本「过期」，颜色 #C0392B（rgb(192,57,43)）。batchLabel 优先取后端批次号字段，缺失回退 batchId。列表只展示 API 返回范围，不在前端拼接越权对象。",
    "出库单详情字段与重试条件：OutboundOrderView 显示固定文本「已分配 X / 未分配 Y」，其中 X=allocatedQuantity，Y=quantity-allocatedQuantity。锁定批次小表来自 allocations，按 expiryDate 升序、再按 batchId 升序，显示到期日/批次/库位/数量。canRetryAllocate 仅当 status=partially_allocated 或 status=created 且 unallocatedQuantity>0 为 true；allocated、cancelled、shipped 等状态不渲染「重试分配」按钮。点击「重试分配」调用 POST /api/outbound-orders/{id}/allocate，成功后刷新详情；409 时显示冲突 message 并刷新。",
    "仓管员队列与拣货转移：/operator/tasks 显示五个队列标题及各自计数元素，每条任务显示订单或批次、SKU、数量、库位、时间与下一步按钮。映射为：待收货/待上架→入库单 receive（按钮收货/上架），待拣货→出库单 pick（按钮文本「拣货」），待打包→pack（按钮「打包」），待发货→ship（按钮「发货」），盘点录入→count-tasks counting（按钮「录入」）。点击「拣货」打开页面模态确认，确认只发送一次 POST /api/outbound-orders/{id}/pick；成功后该任务从待拣货队列消失、待拣货计数为 0，待打包队列新增该订单且计数增加 1，出现成功 toast 文本「拣货成功」。window.alert/confirm/prompt 调用次数必须为 0。",
    "盘点任务展示：/supervisor/count-tasks 的任务卡片显示 status、difference 与 status=review 时文本「待审批」；点击进入 /supervisor/count-tasks/{id} 后显示 snapshotQuantity、countedQuantity、difference，difference=countedQuantity-snapshotQuantity，正值绿色 #1F8A4C（rgb(31,138,76)），负值红色 #C0392B（rgb(192,57,43)）。详情操作区包含按钮「审批通过」与「驳回」。审批调用 POST /api/count-tasks/{id}/approve，驳回调用 /reject；并发审批失败方收到 409 后刷新为最终状态并提示该任务已被处理，不自动重试。仓管员仅出现盘点录入队列，不出现审批入口。",
    "危险操作确认与单次提交：全部使用 role=dialog、aria-modal=true 的页面模态，不使用浏览器对话框。发货：仓管员点击「发货」打开模态，正文必须含订单号与字面文本「批次数量」及分配数量（来自 allocations 的批次数量和合计）；点击取消关闭且不发送 POST /api/outbound-orders/{id}/ship；确认按钮在 submitting 时 disabled，保证 POST 只发送一次。货主取消出库单：模态正文含「释放锁定量 {N}」，N 为当前锁定总量（allocations 数量合计，缺失时用 allocatedQuantity），取消不发送 POST /api/outbound-orders/{id}/cancel。主管驳回盘点：理由必填，空理由时提交按钮 disabled 并显示「请填写驳回理由」，不发送 POST /api/count-tasks/{id}/reject；填写理由后确认只发送一次，body 为 {reason}。",
    "空、加载、错误三态与异常分支：统一使用 AsyncViewState。列表请求 pending 时立即显示文本「加载中」并渲染 aria-busy=true 的骨架/容器；items 为空数组显示「暂无数据」；非 2xx 或网络失败显示「加载失败」和按钮「重试」，重试重发原请求。错误只显示 message 友好文本，不将响应体 JSON 直接显示为页面主体。错误码映射：400 VALIDATION_ERROR→表单/模态字段错误并保留输入；401 UNAUTHORIZED→清除 token、跳转 /login 并提示重新登录；403 FORBIDDEN→「权限不足」；404 NOT_FOUND→「未找到或无权访问」；409 INVALID_STATE/OVER_RECEIVE/CANNOT_CANCEL/BATCH_LOCKED→冲突提示并刷新详情或列表；500→列表错误态。错误外壳只读取 {code,message}，不另造包装格式。",
    "UI 设计令牌与 1280×800 布局：主色 #0B4F6C（rgb(11,79,108)）、成功 #1F8A4C（rgb(31,138,76)）、锁定/待处理 #D97706（rgb(217,119,6)）、过期/错误 #C0392B（rgb(192,57,43)）、中性 #6B7280、背景 #F5F7FA；标题 20/28、卡片数字 28/32、正文 13/20、辅助 12/18；间距 4/8/12/16/24；表格行高 40-44、固定表头、数字右对齐、状态标签。主内容 min-width:0，表格在自身容器内滚动或采用固定布局，保证 1280×800 下 document.documentElement.scrollWidth<=window.innerWidth。所有关键页面有可见非空 h1、文本「筛选」的筛选栏或队列切换区域、至少一个主色主操作按钮（刷新、队列动作、新建或返回列表）。状态标签按成功/锁定待处理/过期错误/中性使用对应语义色。",
    "验收条款对齐与缺口：默认首页、导航文本集合、界面隔离与无 alert→登录角色跳转、nav 精确文本、条件渲染和模态规范；/operator/tasks 五队列与拣货转移→队列规范、toast「拣货成功」；批次表/出库单详情→字段表、排序、右对齐、过期红与重试分配条件；危险确认→发货/取消/驳回模态、取消不发请求、确认单次 POST；三态→AsyncViewState 与重试；盘点卡片/详情→CountTaskView、差异颜色与待审批文本；1280×800→布局令牌。缺口单列：无本模块功能缺口。依赖项为冻结 API 按角色返回可见范围，并提供 quantity、allocatedQuantity、allocations、expiryDate、expired/status、snapshotQuantity、countedQuantity 等展示所需信息；缺失字段时前端使用兼容回退映射，不新增 API。",
    "测试与公开入口约束：测试通过 Playwright 访问 src.app:create_app 的根页面与客户端导航路径，不直接依赖私有 helper；本模块不读取工作区默认 data/，也不需要 monkeypatch.chdir。src.api.m9.render_workbench_html() -> str 是唯一 Python 公开入口，返回 HTML 字符串，不返回模型或 JSON。任何业务数据读写、状态流转和错误状态码均由冻结 API 模块实现，本模块只负责页面结构、角色路由、展示规则和交互确认。"
  ]
}
```
