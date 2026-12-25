#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""项目级规范契约的运行时回归测试。

覆盖：
1. 工作流能生成并校验通过项目契约；
2. 启动前契约会冻结并写入工作区 .autflow/contract.json；
3. 模块测试越界导入应用入口时，会返回可归因的测试失败；
4. 契约写入门禁能拦住禁用导入/写法。
"""

import json
import os
import shutil
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import contract
import server

# 本文件验证强制契约门禁；实际运行默认 soft，测试内显式切换到 strict。
server.CONTRACT_MODE = "strict"


def demo_workflow():
    return {
        "workflow_id": "wf_contract_demo",
        "name": "契约运行时演示",
        "tasks": [
            {
                "id": "T1",
                "title": "模块实现",
                "kind": "implementation",
                "part": "feature",
                "module_id": "M1",
                "module": "认证",
                "files": ["src/a.py"],
                "acceptance": ["模块接口可用"],
                "acceptance_sources": ["/M1/acceptance/1"],
            },
            {
                "id": "T2",
                "title": "模块测试",
                "kind": "verification",
                "part": "test",
                "module_id": "M1",
                "module": "认证",
                "files": ["tests/test_a.py"],
                "depends_on": ["T1"],
            },
            {
                "id": "T3",
                "title": "应用装配",
                "kind": "implementation",
                "part": "integrate",
                "files": ["app/server.py", "requirements.txt"],
                "acceptance": ["应用可导入并启动服务"],
                "acceptance_sources": ["/constraints/1"],
                "depends_on": ["T1"],
            },
            {
                "id": "T4",
                "title": "集成测试",
                "kind": "integration",
                "part": "test",
                "files": ["tests/test_integration.py"],
                "acceptance": ["启动服务后根页面返回200"],
                "acceptance_sources": ["integration-e2e"],
                "depends_on": ["T1", "T3"],
            },
        ],
    }


class ContractRuntimeTest(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="autflow-contract-")
        self.workspace = os.path.join(self.root, "workspace")
        os.makedirs(os.path.join(self.workspace, "src"), exist_ok=True)
        os.makedirs(os.path.join(self.workspace, "tests"), exist_ok=True)
        with open(os.path.join(self.workspace, "src", "a.py"), "w",
                  encoding="utf-8") as fh:
            fh.write("def run():\n    return 'ok'\n")
        self.workflow = demo_workflow()
        self.contract = contract.generate_contract(self.workflow, freeze=True)

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def engine(self):
        engine = server.Engine()
        engine.wf = self.workflow
        engine.run["run_id"] = "RUN-CONTRACT-TEST"
        engine.run["workspace"] = self.workspace
        engine.run["contract"] = self.contract
        return engine

    def test_generate_and_validate(self):
        self.assertEqual([], contract.validate_contract(self.contract, self.workflow))
        tasks = {item["task_id"]: item for item in self.contract["tasks"]}
        self.assertEqual(["src/a.py"], tasks["T1"]["allowed_write"])
        self.assertEqual("module", tasks["T2"]["test_scope"]["level"])
        self.assertFalse(tasks["T2"]["test_scope"]["may_import_app"])
        self.assertTrue(tasks["T4"]["test_scope"]["may_import_app"])
        self.assertEqual("T3", self.contract["integration"]["assembly_task_id"])

    def test_scoped_task_does_not_inject_guessed_public_api(self):
        task = dict(self.workflow["tasks"][1])
        ctask = contract.task_for_node(
            self.contract, {"task_id": "T2"}, task)
        scoped = contract.scoped_task(task, self.contract, ctask)
        self.assertEqual("M1", scoped["module_id"])
        self.assertEqual("backend", scoped["module_kind"])
        # 契约不再假定 Flask；公开入口由设计文档与实际代码共同确定。
        self.assertEqual([], scoped["public_api"])

    def test_http_acceptance_is_verified_by_integration_task(self):
        workflow = json.loads(json.dumps(self.workflow))
        task = workflow["tasks"][1]
        task["acceptance"] = [
            "合法预约 POST /api/a 返回 201，状态为 active。；验证：POST /api/a 断言 201。"
        ]
        task["acceptance_sources"] = ["/M1/acceptance/2"]
        workflow["tasks"][0]["acceptance"] = [
            "合法预约 POST /api/a 返回 201。；验证：POST /api/a 断言 201。"
        ]
        data = contract.generate_contract(workflow, freeze=True)
        ac = next(item for item in data["acceptance"]
                  if "合法预约" in str(item.get("statement") or ""))
        self.assertEqual("module", ac["level"])
        self.assertTrue(ac["requires_app_entry"])
        self.assertEqual("T4", ac["verified_by_task_id"])
        self.assertEqual(["tests/test_integration.py"], ac["test_files"])
        self.assertEqual([], contract.validate_contract(data, workflow))
        tasks = {item["task_id"]: item for item in data["tasks"]}
        self.assertNotIn(ac["acceptance_id"], tasks["T2"]["acceptance_ids"])
        self.assertIn(ac["acceptance_id"], tasks["T4"]["acceptance_ids"])
        self.assertTrue(any("MOD" in aid for aid in tasks["T2"]["acceptance_ids"]))

    def test_prepare_contract_writes_workspace_file(self):
        old_dir = server.WORKSPACES_DIR
        server.WORKSPACES_DIR = self.root
        try:
            engine = server.Engine()
            engine.wf = self.workflow
            engine.run["run_id"] = "RUN-CONTRACT-FILE"
            engine._prepare_contract()
            self.assertIsNotNone(engine.run.get("contract"))
            engine._prepare_workspace()
            path = os.path.join(self.root, "RUN-CONTRACT-FILE",
                                ".autflow", "contract.json")
            self.assertTrue(os.path.isfile(path))
            with open(path, encoding="utf-8") as fh:
                saved = json.load(fh)
            self.assertEqual("frozen", saved["status"])
            self.assertEqual(4, len(saved["tasks"]))
        finally:
            server.WORKSPACES_DIR = old_dir

    def test_scope_violation_is_test_failure(self):
        test_file = os.path.join(self.workspace, "tests", "test_a.py")
        with open(test_file, "w", encoding="utf-8") as fh:
            fh.write("from src.app import create_app\n")
        engine = self.engine()
        task = dict(self.workflow["tasks"][1])
        ctask = contract.task_for_node(self.contract, {"task_id": "T2"}, task)
        node = {"id": "N2", "task_id": "T2"}
        ctx = {
            "workspace": self.workspace,
            "task": task,
            "contract": self.contract,
            "contract_task": ctask,
            "test_stage": ".autflow/test_staging/N2/attempt-1",
        }
        failure = engine._contract_test_scope_failure(
            node, ctx, {"test_files": ["tests/test_a.py"]})
        self.assertIsNotNone(failure)
        self.assertFalse(failure.ok)
        self.assertEqual("test",
                         failure.output["test_report"]["failure_owner"])

    def test_valid_module_test_scope_passes(self):
        test_file = os.path.join(self.workspace, "tests", "test_a.py")
        with open(test_file, "w", encoding="utf-8") as fh:
            fh.write("from src.a import run\n\ndef test_run():\n    assert run() == 'ok'\n")
        engine = self.engine()
        task = dict(self.workflow["tasks"][1])
        ctask = contract.task_for_node(self.contract, {"task_id": "T2"}, task)
        node = {"id": "N2", "task_id": "T2"}
        ctx = {"workspace": self.workspace, "task": task,
               "contract": self.contract, "contract_task": ctask}
        self.assertIsNone(engine._contract_test_scope_failure(
            node, ctx, {"test_files": ["tests/test_a.py"]}))

    def test_source_violation_blocks_forbidden_import(self):
        with open(os.path.join(self.workspace, "src", "a.py"), "w",
                  encoding="utf-8") as fh:
            fh.write("from tests.helper import value\n\ndef run():\n    return value\n")
        ctask = contract.task_for_node(
            self.contract, {"task_id": "T1"}, self.workflow["tasks"][0])
        problems = contract.source_violations(
            self.workspace, self.contract, ctask)
        self.assertTrue(any("禁止导入 tests.helper" in item for item in problems))

    def test_scoped_test_steps_follow_contract_acceptance(self):
        task = dict(self.workflow["tasks"][1])
        task["steps"] = [
            {
                "title": "用例 AC-1：启动服务",
                "how": "启动 python app.py 后走 HTTP",
                "file": "tests/test_a.py",
                "acceptance_id": "AC-1",
                "assertion": "执行 python app.py 能启动 HTTP 服务",
                "est_lines": 12,
            },
            {"title": "运行测试并记录证据", "acceptance_id": "",
             "assertion": "退出码 0 且用例数大于 0"},
        ]
        ctask = contract.task_for_node(
            self.contract, {"task_id": "T2"}, self.workflow["tasks"][1])
        scoped = contract.scoped_task(task, self.contract, ctask)
        case_steps = [s for s in scoped["steps"]
                      if str(s.get("acceptance_id") or "").strip()]
        self.assertEqual(["AC-1"], [s["acceptance_id"] for s in case_steps])
        self.assertIn("模块", case_steps[0]["assertion"])
        self.assertNotIn("启动 HTTP 服务", case_steps[0]["assertion"])
        self.assertEqual(len(scoped["acceptance"]), len(case_steps))
        self.assertTrue(any(
            not str(s.get("acceptance_id") or "").strip()
            for s in scoped["steps"]))

    def test_module_ac_cannot_require_app_entry(self):
        data = json.loads(json.dumps(self.contract))
        module_ac = next(a for a in data["acceptance"] if a["level"] == "module")
        module_ac["requires_app_entry"] = True
        errors = contract.validate_contract(data, self.workflow)
        self.assertTrue(any("需要应用入口" in item for item in errors))

    def test_module_test_cannot_start_server(self):
        with open(os.path.join(self.workspace, "tests", "test_a.py"), "w",
                  encoding="utf-8") as fh:
            fh.write("import subprocess\n\n"
                     "def test_boot():\n"
                     "    subprocess.run(['python', '-m', 'src.app'])\n")
        ctask = contract.task_for_node(
            self.contract, {"task_id": "T2"}, self.workflow["tasks"][1])
        problems = contract.scope_problems(
            self.workspace, ["tests/test_a.py"], self.contract, ctask)
        self.assertTrue(any("禁止启动服务进程" in item for item in problems))

    def test_module_test_may_run_non_server_subprocess(self):
        with open(os.path.join(self.workspace, "tests", "test_a.py"), "w",
                  encoding="utf-8") as fh:
            fh.write("import subprocess\n\n"
                     "def test_ls():\n"
                     "    subprocess.run(['ls', 'data'])\n")
        ctask = contract.task_for_node(
            self.contract, {"task_id": "T2"}, self.workflow["tasks"][1])
        problems = contract.scope_problems(
            self.workspace, ["tests/test_a.py"], self.contract, ctask)
        self.assertFalse(any("禁止启动服务进程" in item for item in problems), problems)

    def test_module_test_blocks_server_via_sys_executable(self):
        with open(os.path.join(self.workspace, "tests", "test_a.py"), "w",
                  encoding="utf-8") as fh:
            fh.write("import subprocess, sys\n\n"
                     "def test_boot():\n"
                     "    subprocess.run([sys.executable, '-m', 'src.app'])\n")
        ctask = contract.task_for_node(
            self.contract, {"task_id": "T2"}, self.workflow["tasks"][1])
        problems = contract.scope_problems(
            self.workspace, ["tests/test_a.py"], self.contract, ctask)
        self.assertTrue(any("禁止启动服务进程" in item for item in problems), problems)

    def test_stale_report_without_provenance_is_rejected(self):
        self.assertFalse(contract.fresh_report(
            {"failure_signature": "old"}, "RUN-1", "N1", 1))
        self.assertTrue(contract.fresh_report(
            {"failure_signature": "new", "run_id": "RUN-1", "node_id": "N1",
             "attempt": 1}, "RUN-1", "N1", 1))

    def test_soft_mode_still_guards_test_scope(self):
        old_mode = server.CONTRACT_MODE
        server.CONTRACT_MODE = "soft"
        try:
            test_file = os.path.join(self.workspace, "tests", "test_a.py")
            with open(test_file, "w", encoding="utf-8") as fh:
                fh.write("from src.app import create_app\n")
            engine = self.engine()
            task = dict(self.workflow["tasks"][1])
            ctask = contract.task_for_node(self.contract, {"task_id": "T2"}, task)
            node = {"id": "N2", "task_id": "T2"}
            ctx = {"workspace": self.workspace, "task": task,
                   "contract": self.contract, "contract_task": ctask}
            failure = engine._contract_test_scope_failure(
                node, ctx, {"test_files": ["tests/test_a.py"]})
            self.assertIsNotNone(failure)
            self.assertFalse(failure.ok)
            self.assertEqual("test",
                             failure.output["test_report"]["failure_owner"])
            self.assertTrue(
                failure.output["test_report"].get("test_repairable"))
        finally:
            server.CONTRACT_MODE = old_mode

    def test_start_rejects_invalid_contract(self):
        from unittest import mock
        engine = server.Engine()
        engine.run = engine._new_run_object() if hasattr(engine, "_new_run_object") else engine.run
        # Engine.__init__ 会从全局 run_state 恢复上次运行状态；测试要构造一个空闲引擎。
        engine.run["status"] = "IDLE"
        workflow = json.loads(json.dumps(self.workflow))
        workflow["nodes"] = [
            {"id": "N%d" % (index + 1), "task_id": task["id"],
             "name": task["title"], "kind": task["kind"]}
            for index, task in enumerate(workflow["tasks"])
        ]
        workflow["edges"] = []
        engine.wf = workflow
        def invalid():
            engine.run["contract"] = None
            engine.run["contract_errors"] = ["模块 M1 缺少写入归属"]
        with mock.patch.object(engine, "_prepare_contract", side_effect=invalid):
            ok, message = engine.start(workflow)
        self.assertFalse(ok)
        self.assertIn("契约校验未通过", message)
        self.assertEqual("IDLE", engine.run["status"])

    def test_positive_ui_constraint_requires_ui_at_decomposition(self):
        api_only = {
            "body": "这次不做：桌面端界面及 Chrome 1366×768 适配验收；允许减少非核心展示页面。",
            "constraints": [],
        }
        self.assertFalse(contract.requires_ui(api_only, [], []))
        with_ui = {
            "body": api_only["body"],
            "constraints": [
                "C7：提供学生端网页入口，页面可完成登录、查询、预约、查看与签到。"
            ],
        }
        self.assertTrue(contract.requires_ui(with_ui, [], []))
        negative = {
            "body": api_only["body"],
            "constraints": ["C7：不提供学生端页面。"],
        }
        self.assertFalse(contract.requires_ui(negative, [], []))


if __name__ == "__main__":
    unittest.main(verbosity=2)
