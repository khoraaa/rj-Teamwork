# 「角色工作台页面」方案与接口设计

## 设计目标
给出「角色工作台页面」的接口、数据结构与错误码约定

## 设计要求
写 docs/design-m7.md：接口表、字段表、异常分支

## 验收条款
- 病人工作台包含找医生/看排班、我的预约、候补入口，且不显示排班创建和审计入口。；验证：以病人登录后请求 GET /patient，断言 HTTP 状态码为 200，页面 HTML 包含“找医生”“我的预约”“候补”文本，且不包含“创建排班”“审计”文本。
- 医生工作台包含我的排班、我的病人入口，且不显示病人搜索和预约入口。；验证：以医生登录后请求 GET /doctor，断言 HTTP 状态码为 200，页面 HTML 包含“我的排班”“我的病人”文本，且不包含“找医生”“预约”按钮文本。
- 管理员工作台包含排班管理、预约总览、统计审计入口，且不出现预约按钮。；验证：以管理员登录后请求 GET /admin，断言 HTTP 状态码为 200，页面 HTML 包含“排班管理”“预约总览”“统计审计”文本，且不包含“立即预约”按钮文本。
- 页面操作调用真实接口，刷新后数据保留。；验证：在病人工作台通过页面完成一次预约后刷新页面，断言页面仍显示该预约；同时调用 GET /api/appointments/mine 断言返回该预约记录。
- M7 模块的公开接口在独立测试中可完成核心行为（不启动应用服务）

## 结构化设计结果
```json
{
  "artifact": "design-v1",
  "endpoints": [
    {
      "id": "GET /patient",
      "method": "GET",
      "path": "/patient",
      "success_status": 200,
      "error_statuses": [
        401
      ],
      "request": {
        "path_params": [],
        "query_params": [],
        "body": null,
        "auth": "需要已登录会话 Cookie；未登录返回 401 JSON"
      },
      "response": {
        "content_type": "text/html; charset=utf-8",
        "body": "病人工作台 HTML。必须包含文本“找医生”“我的预约”“候补”；不得包含“创建排班”“审计”“我的排班”“我的病人”“排班管理”“预约总览”“统计审计”“立即预约”。页面通过真实接口加载排班、我的预约与候补数据，预约操作调用 POST /api/appointments，取消调用 POST /api/appointments/{id}/cancel，加入候补调用 POST /api/waitlist。"
      }
    },
    {
      "id": "GET /doctor",
      "method": "GET",
      "path": "/doctor",
      "success_status": 200,
      "error_statuses": [
        401
      ],
      "request": {
        "path_params": [],
        "query_params": [],
        "body": null,
        "auth": "需要已登录会话 Cookie；未登录返回 401 JSON"
      },
      "response": {
        "content_type": "text/html; charset=utf-8",
        "body": "医生工作台 HTML。必须包含文本“我的排班”“我的病人”；不得包含“找医生”“预约”按钮文本、“我的预约”“候补”“排班管理”“预约总览”“统计审计”“立即预约”。页面通过 GET /api/appointments 加载本人排班预约，完成就诊调用 POST /api/appointments/{id}/complete 并填写备注。"
      }
    },
    {
      "id": "GET /admin",
      "method": "GET",
      "path": "/admin",
      "success_status": 200,
      "error_statuses": [
        401
      ],
      "request": {
        "path_params": [],
        "query_params": [],
        "body": null,
        "auth": "需要已登录会话 Cookie；未登录返回 401 JSON"
      },
      "response": {
        "content_type": "text/html; charset=utf-8",
        "body": "管理员工作台 HTML。必须包含文本“排班管理”“预约总览”“统计审计”；不得包含“立即预约”按钮文本、“找医生”“我的预约”“候补”“我的排班”“我的病人”。页面通过 GET/POST /api/schedules 管理排班，通过 GET /api/appointments 查看预约总览，通过 GET /api/stats 与 GET /api/audit-logs 展示统计审计。"
      }
    }
  ],
  "entities": [
    {
      "name": "PatientWorkbenchPage",
      "description": "GET /patient 的 HTML 页面契约。页面文本与真实接口调用约束见字段。",
      "fields": {
        "contentType": "string，固定 text/html; charset=utf-8",
        "requiredTexts": "string[]，固定包含 [\"找医生\",\"我的预约\",\"候补\"]",
        "forbiddenTexts": "string[]，固定包含 [\"创建排班\",\"审计\",\"我的排班\",\"我的病人\",\"排班管理\",\"预约总览\",\"统计审计\",\"立即预约\"]",
        "apiCalls": "string[]，页面操作调用的真实接口：GET /api/schedules、GET /api/appointments/mine、POST /api/appointments、POST /api/appointments/{id}/cancel、GET /api/waitlist、POST /api/waitlist",
        "refreshPersistence": "boolean，刷新后通过 GET /api/appointments/mine 重新加载并显示已预约记录"
      }
    },
    {
      "name": "DoctorWorkbenchPage",
      "description": "GET /doctor 的 HTML 页面契约。",
      "fields": {
        "contentType": "string，固定 text/html; charset=utf-8",
        "requiredTexts": "string[]，固定包含 [\"我的排班\",\"我的病人\"]",
        "forbiddenTexts": "string[]，固定包含 [\"找医生\",\"预约\",\"我的预约\",\"候补\",\"排班管理\",\"预约总览\",\"统计审计\",\"立即预约\"]",
        "apiCalls": "string[]，页面操作调用的真实接口：GET /api/appointments、POST /api/appointments/{id}/complete",
        "refreshPersistence": "boolean，刷新后通过 GET /api/appointments 重新加载本人排班预约"
      }
    },
    {
      "name": "AdminWorkbenchPage",
      "description": "GET /admin 的 HTML 页面契约。",
      "fields": {
        "contentType": "string，固定 text/html; charset=utf-8",
        "requiredTexts": "string[]，固定包含 [\"排班管理\",\"预约总览\",\"统计审计\"]",
        "forbiddenTexts": "string[]，固定包含 [\"立即预约\",\"找医生\",\"我的预约\",\"候补\",\"我的排班\",\"我的病人\"]",
        "apiCalls": "string[]，页面操作调用的真实接口：GET /api/schedules、POST /api/schedules、GET /api/appointments、GET /api/stats、GET /api/audit-logs",
        "refreshPersistence": "boolean，刷新后通过 GET /api/schedules、GET /api/appointments、GET /api/stats、GET /api/audit-logs 重新加载数据"
      }
    },
    {
      "name": "WorkbenchErrorResponse",
      "description": "工作台页面未登录或接口错误时的统一 JSON 错误体。",
      "fields": {
        "error": "string，错误码，如 unauthorized、forbidden、bad_request、not_found、conflict",
        "message": "string，人类可读错误说明"
      }
    }
  ],
  "public_api": [],
  "design_notes": [
    "本模块为页面与接口契约设计，不新增 Python 服务层文件；public_api 为空数组。页面由唯一入口 src.app:create_app 注册，启动命令 python -m src.app，测试命令 python -m pytest -q。",
    "AC-M1-05：GET /patient、GET /doctor、GET /admin 分别只包含本角色专属文本，且不包含其他角色专属文本；未登录访问返回 401 JSON。",
    "AC-M7 病人工作台：GET /patient 返回 200 HTML，包含“找医生”“我的预约”“候补”，不包含“创建排班”“审计”；页面操作调用真实接口，刷新后通过 GET /api/appointments/mine 重新加载并显示预约。",
    "AC-M7 医生工作台：GET /doctor 返回 200 HTML，包含“我的排班”“我的病人”，不包含“找医生”“预约”按钮文本；完成就诊调用 POST /api/appointments/{id}/complete 且备注必填。",
    "AC-M7 管理员工作台：GET /admin 返回 200 HTML，包含“排班管理”“预约总览”“统计审计”，不包含“立即预约”按钮文本；排班、预约总览、统计审计分别调用 GET/POST /api/schedules、GET /api/appointments、GET /api/stats、GET /api/audit-logs。",
    "刷新后数据保留：页面不依赖前端内存状态，刷新时重新请求真实接口；预约数据由本地 JSON 持久化，重启服务后 GET /api/appointments/mine 仍返回此前预约。",
    "错误处理：未登录访问工作台返回 401 JSON；接口非法参数 400、找不到对象 404、状态冲突 409、越权 403，均使用统一 JSON 错误体 {error, message}；未知路径或已知路径未声明方法返回 404。",
    "页面按钮隐藏不能替代服务端权限校验；所有写操作仍由对应接口按角色返回 401/403/400/404/409。",
    "缺口：本任务无模块实现文件，页面 HTML 的具体模板与前端脚本由实现阶段在 src.app:create_app 中完成；测试仅通过 HTTP 页面与已冻结接口验证，不依赖未声明的 Python 公开入口。"
  ]
}
```
