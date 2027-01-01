#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""设计规格、PM 任务分解与任务图一致性回归测试。"""
import json
import os
import sys

try:  # Windows 控制台下打印 ✓/✗ 会撞 GBK，兜底成 replace 再输出
    import _console  # noqa: F401
except ImportError:
    pass
import tempfile
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
# 单独运行时使用临时数据目录，避免 Engine 初始化改写项目演示数据。
if not os.environ.get("AUTFLOW_DATA_DIR"):
    os.environ["AUTFLOW_DATA_DIR"] = tempfile.mkdtemp(prefix="autflow_spec_task_")

import server  # noqa: E402

RESULTS = []
BASE = sys.argv[1].rstrip("/") if len(sys.argv) > 1 else None


def check(ok, message):
    RESULTS.append(bool(ok))
    print(("  ✓ " if ok else "  ✗ ") + message)


def call(path, body=None, method=None):
    data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
    req = urllib.request.Request(
        BASE + path, data=data, headers={"Content-Type": "application/json"},
        method=method or ("POST" if data is not None else "GET"),
    )
    with urllib.request.urlopen(req, timeout=15) as response:
        return json.loads(response.read().decode("utf-8"))


def main():
    print("[1] 规格模块 ID 与 revision")
    before = server.normalize_spec({
        "name": "稳定性测试规格",
        "modules": [
            {"id": "M-A", "name": "模块 A", "acceptance": ["A 验收"]},
            {"id": "M-B", "name": "模块 B", "acceptance": ["B 验收"]},
        ],
    }, spec_id="SP-T")
    after = server.normalize_spec({
        "name": "稳定性测试规格",
        "modules": [
            {"id": "M-B", "name": "模块 B", "acceptance": ["B 验收"]},
            {"id": "M-A", "name": "模块 A", "acceptance": ["A 验收"]},
        ],
    }, spec_id="SP-T")
    a_after = next(m for m in after["modules"] if m["id"] == "M-A")
    check(a_after["name"] == "模块 A", "模块重排后 M-A 仍指向模块 A")

    spec = server.SPECS.get("SP1")
    check(int(spec.get("revision") or 0) >= 1, "规格带有 revision")
    check(len(spec.get("content_hash") or "") == 64, "规格带有 SHA-256 内容指纹")

    print("\n[2] PM 任务契约")
    result = server.PM_AGENT.decompose(spec)
    tasks = result["tasks"]
    required = {
        "id", "title", "module", "role", "priority", "estimate", "depends_on",
        "acceptance", "acceptance_sources", "spec_ref", "spec_revision",
        "spec_hash", "kind", "out_schema", "source",
    }
    check(tasks and required <= set(tasks[0]), "任务包含完整字段契约")
    check(all(len(t["acceptance"]) == len(t["acceptance_sources"]) for t in tasks),
          "每条验收标准都有规格出处")
    check(any(t["kind"] == "design" and t["out_schema"] == "design-v1" for t in tasks),
          "设计任务使用 design-v1")
    check(any(t["kind"] == "verification" and t["out_schema"] == "test-v1" for t in tasks),
          "验收任务使用 test-v1")

    frontend_spec = server.normalize_spec({
        "name": "浏览器本地图片压缩工具",
        "summary": "纯前端单页工具，在浏览器本地压缩图片，无后端、无数据库、不上传服务器",
        "body": "使用原生 JavaScript，支持 Chrome/Edge，本地展示和下载结果。",
        "modules": [{
            "id": "M-FE", "name": "本地压缩", "priority": "P0",
            "goal": "在浏览器本地完成图片压缩，不依赖后端服务",
            "acceptance": ["图片不上传服务器", "能够下载压缩结果"],
        }],
    }, spec_id="SP-FE")
    frontend_tasks = server.decompose_spec(frontend_spec)["tasks"]
    frontend_impl = next(t for t in frontend_tasks if t["kind"] == "implementation")
    frontend_test = next(t for t in frontend_tasks if t["kind"] == "verification")
    check(frontend_impl["role"] == "前端"
          and all(not path.endswith(".py") for path in frontend_impl["files"]),
          "纯前端规格不会被拆成 Python/FastAPI 后端实现")
    check(frontend_test["test_runner"] == "node"
          and frontend_test["test_command"].startswith("node --test")
          and frontend_test["files"][0].endswith(".test.mjs"),
          "纯前端测试使用 Node 内置测试运行器")
    check(server._syntax_error("src/app.js", "export const ready = true;") == "",
          "JavaScript 语法检查可正常调用 Node")
    check(bool(server._syntax_error("src/app.js", "export const = ;")),
          "JavaScript 语法错误会被识别并返回")
    tagged_json = server._normalize_generated_code(
        "package.json", "json\n{\"type\": \"module\"}")
    check(tagged_json == "{\"type\": \"module\"}"
          and server._syntax_error("package.json", tagged_json) == "",
          "JSON 文件会兼容模型偶发添加的裸语言标签")

    capacity_spec = server.normalize_spec({
        "name": "教室预约系统",
        "modules": [{
            "id": "M2", "name": "空教室查询", "priority": "P0",
            "goal": "按楼栋、日期、起止时间及可选容量/多媒体条件查询空闲教室，"
                    "并区分排课占用与参数错误。",
        }],
    }, spec_id="SP-CAP")
    capacity_tasks = server.decompose_spec(capacity_spec)["tasks"]
    capacity_impl = next(t for t in capacity_tasks
                         if t.get("kind") == "implementation"
                         and t.get("module_id") == "M2")
    check(capacity_impl["role"] == "后端"
          and "src/m2/service.py" in (capacity_impl.get("files") or [])
          and "src/m2/healthcheck.py" not in (capacity_impl.get("files") or []),
          "业务模块中的“容量”不被误判为运维，仍按后端生成 service/models/api 文件")

    listing_spec = server.normalize_spec({
        "name": "校园二手竞价交易平台",
        "modules": [{
            "id": "M2", "name": "商品发布与审核", "priority": "P0",
            "goal": "管理商品发布、审核（APPROVE/REJECT）及重提，"
                    "被拒绝商品清空拒绝原因并保留历史。",
        }],
    }, spec_id="SP-LISTING")
    listing_tasks = server.decompose_spec(listing_spec)["tasks"]
    listing_impl = next(t for t in listing_tasks
                        if t.get("kind") == "implementation"
                        and t.get("module_id") == "M2")
    check(listing_impl["role"] == "后端"
          and "src/m2/service.py" in (listing_impl.get("files") or [])
          and "src/m2/healthcheck.py" not in (listing_impl.get("files") or []),
          "业务模块中的“商品发布”不被误判为运维，仍按后端生成 service/models/api 文件")

    audit_spec = server.normalize_spec({
        "name": "接口归属测试",
        "body": "GET /api/tasks/{id}/audits\n",
        "modules": [
            {"id": "M1", "name": "基础支撑模块", "goal": "健康检查和错误返回"},
            {"id": "M2", "name": "任务管理模块", "goal": "创建和查询任务"},
            {"id": "M3", "name": "状态审计模块", "goal": "状态流转和审计记录"},
        ],
    }, spec_id="SP-AUDIT")
    audit_tasks = server.decompose_spec(audit_spec)["tasks"]
    audit_api = next(t for t in audit_tasks
                     if t.get("kind") == "implementation"
                     and "/audits" in (t.get("what") or ""))
    audit_impl = next(t for t in audit_tasks
                      if t.get("module_id") == "M3"
                      and t.get("part") == "feature")
    audit_testgen = next(t for t in audit_tasks
                         if t.get("module_id") == "M3"
                         and t.get("part") == "testgen")
    audit_test = next(t for t in audit_tasks
                      if t.get("module_id") == "M3"
                      and t.get("part") == "test")
    check(audit_api.get("module_id") == "M3",
          "英文 /audits 接口按语义归到状态审计模块")
    check(audit_impl["id"] in (audit_api.get("depends_on") or []),
          "同模块先生成业务实现，再生成 API 路由")
    check(audit_testgen["id"] in (audit_impl.get("depends_on") or [])
          and audit_testgen.get("testgen_only") and audit_testgen.get("test_frozen"),
          "实现前先生成并冻结该模块的验收测试")
    check(audit_api["id"] in (audit_test.get("depends_on") or []),
          "模块测试等待业务实现和 API 路由完成")
    check(all(t.get("max_rollbacks") == 3 for t in audit_tasks
              if t.get("kind") == "verification"),
          "测试节点默认允许两轮实现修复，第三次失败才熔断")
    audit_assembly = next((t for t in audit_tasks
                           if t.get("title") == "应用装配与运行入口"), None)
    audit_integ = next(t for t in audit_tasks if t.get("kind") == "integration")
    check(audit_assembly is not None
          and "src/server.py" in (audit_assembly.get("files") or [])
          and "requirements.txt" in (audit_assembly.get("files") or []),
          "非纯前端规格在集成测试前生成「应用装配与运行入口」，含可执行入口与依赖清单")
    check(audit_assembly is not None
          and audit_assembly.get("id") in (audit_integ.get("depends_on") or []),
          "集成联调节点依赖装配任务，而不是直接装配")
    audit_skeleton = next(t for t in audit_tasks if t.get("kind") == "foundation")
    check("src/app.py" not in (audit_skeleton.get("files") or [])
          and "requirements.txt" not in (audit_skeleton.get("files") or []),
          "Python 骨架只负责包与测试基线，入口/依赖文件归装配任务，避免文件所有权重叠")
    check("src/app.py" in (audit_assembly.get("files") or [])
          and "requirements.txt" in (audit_assembly.get("files") or []),
          "应用装配任务拥有入口与依赖文件")
    check(not (audit_skeleton.get("steps") or []),
          "骨架与代码写入任务不再拆分流程子步骤")

    single_spec = server.normalize_spec({
        "name": "本地便签工具 notes.py",
        "summary": "单文件 Python 脚本 notes.py，仅用标准库提供本地 HTTP 服务",
        "body": "全局约束：单文件实现，入口脚本 notes.py，只用标准库",
        "constraints": ["用单个 Python 3 标准库脚本 notes.py 提供服务",
                        "数据存放在 notes.py 同目录 notes.db"],
        "modules": [
            {"id": "M1", "name": "服务启动与页面", "priority": "P0",
             "goal": "启动 127.0.0.1:8000 并提供页面",
             "acceptance": ["GET / 返回 HTTP 200"]},
            {"id": "M2", "name": "便签列表 API", "priority": "P0",
             "goal": "GET /api/notes 返回列表",
             "acceptance": ["空库返回 []"]},
        ],
    }, spec_id="SP-SINGLE")
    single_tasks = server.decompose_spec(single_spec)["tasks"]
    single_skel = next(t for t in single_tasks if t["kind"] == "foundation")
    single_contract = next(t for t in single_tasks if t["kind"] == "contract")
    single_impls = [t for t in single_tasks
                    if t["kind"] == "implementation"
                    and t.get("part") == "feature"]
    single_tests = [t for t in single_tasks if t["kind"] == "verification"]
    single_testgens = [t for t in single_tests if t.get("part") == "testgen"]
    single_test_runs = [t for t in single_tests if t.get("part") == "test"]
    check("notes.py" not in (single_skel.get("files") or [])
          and not any(path.startswith("src/") or path == "requirements.txt"
                      for path in (single_skel.get("files") or [])),
          "单文件骨架只建 README 与测试目录，不抢占 notes.py")
    check(single_contract.get("files") == ["notes.py"]
          and single_contract.get("role") == "coder"
          and single_contract.get("requires_runnable_entry")
          and "契约" in (single_contract.get("title") or ""),
          "单文件 Wave 0 契约节点负责 notes.py 入口与公共骨架")
    check(len(single_impls) >= 2
          and all(t["files"] == ["notes.py"] and t["role"] == "后端"
                  for t in single_impls),
          "单文件规格各模块实现都落在 notes.py，模块名带「页面」也不拆成 view.js")
    check(all((t["files"] or [None])[0] == "tests/test_%s.py" % t["module_id"].lower()
              for t in single_tests),
          "单文件规格的测试写到 tests/test_<模块>.py 并依赖 notes.py 实现")
    check(all(not (t.get("steps") or []) for t in single_impls),
          "单文件每个模块一次交付完整 notes.py，不拆流程子步骤")
    ordered_impls = sorted(single_impls, key=lambda t: t.get("module_id") or "")
    check(all(single_contract["id"] in (t.get("depends_on") or []) for t in ordered_impls),
          "单文件所有模块实现都依赖 Wave 0 契约")
    check(all(ordered_impls[i]["id"] in (ordered_impls[i + 1].get("depends_on") or [])
              for i in range(len(ordered_impls) - 1)),
          "单文件各模块实现按串行链依赖，避免并发覆盖同一个 notes.py")
    check(all(t.get("testgen_only") for t in single_testgens)
          and all(t.get("test_phase") == "approved" for t in single_test_runs),
          "单文件验收测试先冻结，之后只读执行")
    final_impl = ordered_impls[-1]["id"]
    check(all(t.get("depends_on") == [final_impl] for t in single_test_runs),
          "单文件所有模块的测试执行统一依赖最终实现，避免测试对半成品 notes.py 假绿")
    check(all(t.get("requires_runnable_entry") for t in ordered_impls),
          "单文件实现任务声明 requires_runnable_entry，完成前必须提供可启动入口")
    check(not any(t.get("part") == "api"
                  or (t.get("part") == "integrate"
                      and t.get("kind") == "implementation")
                  or t.get("title") == "应用装配与运行入口"
                  for t in single_tasks),
          "单文件规格不生成独立 API/装配任务")
    check(len({t["files"][0] for t in single_tasks
               if t["kind"] == "design"}) == len(
                   [t for t in single_tasks if t["kind"] == "design"]),
          "单文件规格各模块设计文档文件名不冲突")
    check(all("notes.py" in (t.get("how") or "")
              for t in single_tasks
              if t["kind"] == "integration"),
          "单文件规格的集成任务按真实 python notes.py 验证")

    pm_node = {"id": "N2", "role": "pm", "name": "需求分析与拆分", "out_schema": "prd-v1"}
    pm_output = server._mock_output(pm_node, {
        "requirement": spec["summary"],
        "tasks": tasks,
    })
    ok, reason = server.check_output_schema("prd-v1", pm_output)
    check(ok, "PM 产物通过 prd-v1：" + (reason or "ok"))
    check(len(pm_output.get("tasks") or []) == len(tasks), "PM 产物保留全部 tasks")
    check(all("acceptance" in t and "spec_ref" in t for t in pm_output["tasks"]),
          "PM 产物保留验收标准与规格出处")

    print("\n[3] 任务图与执行器")
    engine = server.Engine()
    definition, _ = server.plan_from_tasks(spec, tasks, "default")
    engine.load(definition)
    with engine.lock:
        engine._new_run()
    check(len(engine.run.get("tasks") or []) == len(tasks), "运行快照把 tasks 传给 Agent 上下文")

    valid, errors, _, _ = server.validate_workflow(definition)
    check(valid, "任务清单与 DAG 节点一一对应")
    technical_review = next((n for n in definition["nodes"]
                             if n.get("name") == "技术方案评审"), None)
    test_review = next((n for n in definition["nodes"]
                        if n.get("name") == "测试结果审核"), None)
    design_node = next((n for n in definition["nodes"]
                        if n.get("role") == "architect" and not n.get("task_id")), None)
    task_nodes = {n.get("task_id"): n for n in definition["nodes"] if n.get("task_id")}
    design_task_ids = [t["id"] for t in tasks if t.get("phase") == "设计"]
    coding_task_ids = [t["id"] for t in tasks if t.get("phase") == "编码"]
    verification_task_ids = [t["id"] for t in tasks if t.get("kind") == "verification"]
    review_task_ids = [t["id"] for t in tasks if t.get("kind") == "review"]
    check(bool(technical_review and design_node
               and technical_review.get("return_to") == design_node["id"]),
          "技术方案评审退回模板架构设计节点")
    check(bool(technical_review and design_task_ids
               and set(task_nodes[t]["id"] for t in design_task_ids)
               <= set(technical_review.get("deps") or [])),
          "技术方案评审等待所有设计阶段任务完成")
    outgoing = {}
    for edge in definition["edges"]:
        outgoing.setdefault(edge["source"], []).append(edge["target"])

    def reachable(source, target):
        seen, stack = set(), [source]
        while stack:
            current = stack.pop()
            if current == target:
                return True
            if current in seen:
                continue
            seen.add(current)
            stack.extend(outgoing.get(current, []))
        return False

    check(bool(technical_review and coding_task_ids
               and all(reachable(technical_review["id"], task_nodes[t]["id"])
                       for t in coding_task_ids)),
          "所有编码任务都直接或间接等待技术方案评审通过")
    post_design_ids = {t["id"] for t in tasks if t.get("phase") != "设计"}
    task_by_id = {t["id"]: t for t in tasks}

    def has_post_design_ancestor(task_id):
        seen, stack = set(), list(task_by_id[task_id].get("depends_on") or [])
        while stack:
            current = stack.pop()
            if current in seen:
                continue
            seen.add(current)
            if current in post_design_ids:
                return True
            stack.extend(task_by_id.get(current, {}).get("depends_on") or [])
        return False

    redundant = [t["id"] for t in tasks
                 if t["id"] in post_design_ids
                 and has_post_design_ancestor(t["id"])
                 and technical_review["id"] in (task_nodes[t["id"]].get("deps") or [])]
    check(not redundant,
          "技术方案评审不再重复直连已有上游约束的测试/评审/交付任务")
    check(bool(test_review and verification_task_ids
               and set(task_nodes[t]["id"] for t in verification_task_ids)
               <= set(test_review.get("deps") or [])),
          "测试结果审核等待所有模块测试完成")
    check(bool(review_task_ids
               and all(test_review["id"] not in (task_nodes[t].get("deps") or [])
                       for t in review_task_ids)),
          "模块代码评审不等待测试结果审核汇总门（按功能独立开审）")
    integration_task_ids = [t["id"] for t in tasks if t.get("kind") == "integration"]
    check(bool(not integration_task_ids or
               all(test_review["id"] in (task_nodes[t].get("deps") or [])
                   for t in integration_task_ids)),
          "集成任务等待测试结果审核通过")
    check(bool(test_review and test_review.get("return_to")
               in set(task_nodes[t]["id"] for t in verification_task_ids)),
          "测试结果审核退回到测试任务")
    rollback_nodes = [n for n in definition["nodes"] if n.get("rollback_to")]
    check(rollback_nodes, "测试任务带有显式 rollback_to 映射")
    check(all(next(x for x in definition["nodes"] if x["id"] == n["rollback_to"])
              .get("role") == "coder" for n in rollback_nodes),
          "每个回退目标都是对应的编码节点")
    check(all(not any(e.get("source") == n["id"] and e.get("target") == n["rollback_to"]
                      for e in definition["edges"]) for n in rollback_nodes),
          "受控回退没有给 DAG 增加反向边")
    integration_nodes = [n for n in definition["nodes"]
                         if n.get("kind") == "integration"]
    check(all(n.get("rollback_to") for n in integration_nodes),
          "集成联调节点可回退到装配实现")
    broken = server._clone(definition)
    broken["nodes"] = [n for n in broken["nodes"] if n.get("task_id") != tasks[0]["id"]]
    valid_broken, broken_errors, _, _ = server.validate_workflow(broken)
    check(not valid_broken and any(e["code"] == "E-TASK-NODE" for e in broken_errors),
          "删除任务节点后校验拒绝悬空任务")
    bad_rollback = server._clone(definition)
    mapped = next(n for n in bad_rollback["nodes"] if n.get("rollback_to"))
    # 不能拿 nodes[-1]：契约确认门插在 start 之后，可能是全图上游；
    # 用 end 节点作为明确的“非上游”目标。
    end_node = next(n for n in bad_rollback["nodes"] if n.get("type") == "end")
    mapped["rollback_to"] = end_node["id"]
    valid_rollback, rollback_errors, _, _ = server.validate_workflow(bad_rollback)
    check(not valid_rollback and any(e["code"] == "E-ROLLBACK" for e in rollback_errors),
          "回退目标不是测试节点上游时校验拒绝（E-ROLLBACK）")

    verification = next(t for t in tasks if t["kind"] == "verification")
    test_output = server._mock_output(
        {"id": "N-T", "task_id": verification["id"], "role": "qa",
         "out_schema": "test-v1", "acceptance": verification["acceptance"]},
        {"tasks": tasks},
    )
    ok, reason = server.check_output_schema("test-v1", test_output)
    check(ok, "验收任务产物通过 test-v1：" + (reason or "ok"))
    check(len(test_output.get("acceptance_results") or []) == len(verification["acceptance"]),
          "验收任务逐条返回验收结果与证据")

    print("\n[4] LLM 产物契约与界面字段")
    parsed = server._parse_llm_output(
        '```json\n{"loc": 12, "files": ["a.py"], "sha256": "abc"}\n```',
        "code-result-v1",
    )
    check(parsed.get("artifact") == "code-result-v1", "LLM JSON 按节点 schema 解析，不套 llm-v1")

    with open(os.path.join(ROOT, "static", "app.js"), encoding="utf-8") as f:
        app_js = f.read()
    check("验收标准" in app_js and "规格出处" in app_js,
          "任务清单界面直接渲染验收标准与规格出处")
    check("syncTaskDependencies" in app_js, "任务节点编辑会同步任务依赖")

    if BASE:
        print("\n[5] 规格 API 与编排接口")
        created = call("/api/specs", {
            "name": "API 任务契约测试",
            "summary": "验证规格更新、分解与编排",
            "modules": [
                {"name": "接口模块", "priority": "P0", "acceptance": ["接口可用"]},
                {"name": "测试模块", "priority": "P1", "acceptance": ["回归通过"]},
            ],
        })
        sid = created["spec"]["id"]
        api_before = call("/api/specs/" + sid)
        mods = api_before["spec"]["modules"]
        reordered = [mods[1], mods[0]]
        updated = call("/api/specs/" + sid, {
            "name": api_before["spec"]["name"],
            "summary": api_before["spec"]["summary"],
            "body": api_before["spec"].get("body", ""),
            "constraints": api_before["spec"].get("constraints", []),
            "modules": reordered,
        }, "PUT")
        check(updated["spec"]["revision"] == 2, "API 更新后 revision 递增")
        check(next(m for m in updated["spec"]["modules"] if m["id"] == mods[0]["id"])["name"]
              == "接口模块", "API 重排后模块 ID 不漂移")

        decomposed = call("/api/specs/%s/decompose" % sid, {})
        check(decomposed["ok"] and all(t.get("out_schema") for t in decomposed["tasks"]),
              "分解 API 返回任务级 schema")

        # 预览必须只读：能拿到能画的图，但草稿、版本、任务清单都不能变
        before = call("/api/editor")
        preview = call("/api/specs/%s/preview" % sid, {"template": "default"})
        after = call("/api/editor")
        pdef = preview.get("definition") or {}
        check(preview["ok"] and pdef.get("nodes") and pdef.get("edges"),
              "预览 API 返回可渲染的完整定义")
        check(preview.get("graph", {}).get("nodes") == len(pdef.get("nodes") or []),
              "预览 API 给出图规模（节点数一致）")
        check(len(preview.get("tasks") or []) == len(decomposed["tasks"]),
              "预览复用了同一套 PM 分解结果")
        check(pdef.get("spec_id") == sid and pdef.get("preview") is True,
              "预览定义标注了来源规格与 preview 标记")
        check(before["draft"]["definition"] == after["draft"]["definition"],
              "预览没有改动当前草稿")
        check(after["versions"] == before["versions"],
              "预览没有新增/改动已发布版本")

        # 模板选择必须真的影响产物：同一份规格，标准 SE / 敏捷精简 / 企业合规应是三种结构
        se = call("/api/specs/%s/preview" % sid, {"template": "default"})
        lean = call("/api/specs/%s/preview" % sid, {"template": "lean"})
        ent = call("/api/specs/%s/preview" % sid, {"template": "enterprise"})
        check(se["definition"]["template"] == "default", "预览按所选模板生成（标准 SE）")
        check(ent["definition"]["template"] == "enterprise",
              "预览按所选模板生成（企业合规）")
        check(ent["graph"]["nodes"] > se["graph"]["nodes"],
              "企业合规流程阶段更多（%d > %d 节点）"
              % (ent["graph"]["nodes"], se["graph"]["nodes"]))
        check(lean["graph"]["nodes"] < se["graph"]["nodes"],
              "敏捷精简流程阶段更少（%d < %d 节点）"
              % (lean["graph"]["nodes"], se["graph"]["nodes"]))
        check(ent["definition"]["concurrency_limit"] != se["definition"]["concurrency_limit"]
              or ent["graph"]["nodes"] != se["graph"]["nodes"],
              "模板不只换名字，编排参数也随模板变化")

        planned = call("/api/specs/%s/plan" % sid, {"template": "default"})
        draft = planned["draft"]["definition"]
        check(planned.get("spec_revision") == 2 and len(draft.get("spec_snapshot", {}).get("modules", [])) == 2,
              "编排 API 冻结规格 revision 与快照")
        check(len(draft.get("tasks") or []) == len(decomposed["tasks"]),
              "编排 API 保留完整任务清单")

    passed = sum(RESULTS)
    print("\n结果: %s (%d/%d)" % (
        "PASS" if passed == len(RESULTS) else "FAIL", passed, len(RESULTS)))
    return 0 if passed == len(RESULTS) else 1


if __name__ == "__main__":
    sys.exit(main())
