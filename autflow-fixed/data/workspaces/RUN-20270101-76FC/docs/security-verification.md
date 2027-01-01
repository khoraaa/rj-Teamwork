# 交付安全评审证据

运行：RUN-20270101-76FC。本说明核对 N64 的 conditional_pass，范围为单进程本机 JSON 部署。

## 实际执行结果

N63 已执行工作区 `python -m pytest -q`，退出码 0：

```text
190 passed in 90.26s (0:01:30)
```

该结果包含模块、独立缺陷回归、真实 HTTP 验收和正式集成测试，不将静态推测算作测试通过。

## high 项关闭依据

| 项目 | 实现与测试证据 | 结论 |
| --- | --- | --- |
| SEC-01：列表/聚合租户过滤 | src/app.py 的列表先按 tenant_id 和员工 created_by 过滤，再筛选/计数/分页；src/m7/service.py 的统计及审计严格绑定非空租户；test_ac_m1_authentication_and_cross_tenant、test_ac_m7_statistics_audit_and_platform_summary、test_m7_rejects_missing_tenant_and_filters_unscoped_audit 均通过 | 已关闭 |
| SEC-02：403/404 区分 | test_ac_m6_role_permission_boundaries 验证平台读正文403、员工读他人工单404、非负责人坐席操作403；test_ac_m1_authentication_and_cross_tenant 验证跨租户404；test_m4_invisible_resolve_404_and_own_resolve_403 验证可见性顺序；均检查 error.code | 已关闭 |
| SEC-03：内部评论过滤 | HTTP GET 详情委托 M4；列表在序列化前剔除内部评论；test_ac_m4_comments_first_response_visibility 对员工详情和列表作 internal-note 字符串否定断言，均通过 | 已关闭 |

## 其余门禁证据

- 精确错误码：HTTP 用例覆盖 400 VALIDATION_ERROR、401 UNAUTHENTICATED、403 FORBIDDEN、404 NOT_FOUND、409 INVALID_TRANSITION / VERSION_CONFLICT。
- 并发及原子写：test_ac_m9_restart_pagination_and_concurrent_create 并行创建10张、总数增加10、读取并解析 tickets.json，重启后记录仍存在；test_ac_m3_lifecycle_conflicts_and_parallel_resolve 并发解决仅200/409且版本仅增加1。
- 泄露检查：HTTP 与正式集成测试检查 internal-note、tenant-b-secret、tenant-private、employee1-private 不出现在越权响应中；平台列表只含摘要字段。
- 页面：四角色参数化HTTP测试直接检查原始HTML的必需/禁用中文字符串及302/200，未依赖CSS隐藏。四角色内联脚本另通过 node --check。
- 时钟及共享SLA：固定 APP_NOW 的期限断言、节假日跨日、挂起不暂停、策略修改影响后续工单、alerts/entries包装字段均由HTTP测试覆盖。
- 静态扫描：已检查 src/、start.sh、requirements.txt，无 work_hours.json 引用及 mongodb://、mysql://、postgres://、redis:// 外部连接串。
- JSON合法性：运行目录 data/tickets.json 与 data/sla.json 已使用 Python json 解析；验收服务的数据在各自临时data目录内验证。未依赖本机是否安装jq。

## 已披露边界

默认本机监听；单进程内存锁与原子替换；无多进程共享目录保证；内置HTTP不提供TLS；本地演示初始账号需使用 APP_BOOTSTRAP_PASSWORD 在首次初始化前设置自己的密码。SLA扫描由租户管理员手动触发。详见 README。

这份证据关闭本次需求验收范围内的待确认项，不表示完成面向公网生产部署的渗透测试。
