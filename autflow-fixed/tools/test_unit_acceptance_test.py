#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""阶段 3 测试单元验收：人工门、环境阻断、错误分级、回退熔断和报告门。"""

import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.error
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import test_unit
import review_agent
import llm_client
from tool_agent import ToolAgent, Workspace


def task_with(*criteria):
    return {
        "id": "T-TEST",
        "module": "demo",
        "acceptance": list(criteria),
        "acceptance_sources": ["SPEC/M1/acceptance/%d" % (i + 1)
                               for i in range(len(criteria))],
        "files": ["tests/test_demo.py"],
    }


class TestUnitAcceptance(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="autflow-test-unit-")
        self.workspace = os.path.join(self.root, "workspace")
        os.makedirs(os.path.join(self.workspace, "src"), exist_ok=True)
        with open(os.path.join(self.workspace, "src", "service.py"), "w",
                  encoding="utf-8") as stream:
            stream.write("def add(a, b):\n    return a + b\n")

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def stage(self, code, task=None, node_id="T1", files=None):
        task = task or task_with("两数相加")
        node = {"id": node_id, "task_id": task["id"]}
        stage = test_unit.stage_dir(self.workspace, node_id, 1)
        os.makedirs(stage, exist_ok=True)
        rels = files or ["tests/test_demo.py"]
        for index, rel in enumerate(rels):
            target = os.path.join(stage, *rel.split("/"))
            os.makedirs(os.path.dirname(target), exist_ok=True)
            with open(target, "w", encoding="utf-8") as stream:
                stream.write(code[index] if isinstance(code, list) else code)
        test_unit._write_manifest(stage, rels, task, node)
        return stage, node, task

    def test_acceptance_ids_and_source_mapping(self):
        task = task_with("注册成功", "重复注册被拒")
        items = test_unit.acceptance_spec(task)
        self.assertEqual([item["id"] for item in items], ["AC-1", "AC-2"])
        self.assertEqual(items[1]["source"], "SPEC/M1/acceptance/2")
        mapping = test_unit.scan_acceptance_map({
            "tests/test_demo.py": (
                "# acceptance: AC-2\n"
                "def test_duplicate_register():\n"
                "    assert True\n\n"
                "def test_ac1_register_success():\n"
                "    assert True\n"
            )
        })
        found = {
            item["case_id"]: item["acceptance_ids"]
            for item in mapping["tests/test_demo.py"]
        }
        self.assertEqual(found["test_duplicate_register"], ["AC-2"])
        self.assertEqual(found["test_ac1_register_success"], ["AC-1"])

    def test_node_acceptance_mapping_and_execution(self):
        task = task_with("两数相加")
        task.update({
            "files": ["tests/demo.test.mjs"],
            "test_runner": "node",
            "test_command": "node --test tests/demo.test.mjs",
        })
        with open(os.path.join(self.workspace, "src", "service.mjs"), "w",
                  encoding="utf-8") as stream:
            stream.write("export function add(a, b) { return a + b; }\n")
        code = (
            "import test from 'node:test';\n"
            "import assert from 'node:assert/strict';\n"
            "import { add } from '../src/service.mjs';\n\n"
            "test('AC-1 两数相加', () => { assert.equal(add(1, 2), 3); });\n"
        )
        mapping = test_unit.scan_acceptance_map(
            {"tests/demo.test.mjs": code}, test_unit.acceptance_spec(task))
        self.assertEqual(
            mapping["tests/demo.test.mjs"][0]["acceptance_ids"], ["AC-1"])
        stage, node, task = self.stage(
            code, task=task, files=["tests/demo.test.mjs"])
        result = test_unit.execute_test_unit(
            self.workspace, stage, node, task, timeout=30)
        self.assertTrue(result["ok"], result.get("error"))
        self.assertEqual(result["output"]["passed"], 1)
        self.assertEqual(result["output"]["total"], 1)
        self.assertIn("node --test", result["output"]["command"])

    def test_node_business_frame_is_implementation_failure(self):
        task = task_with("业务函数正常返回")
        task.update({
            "files": ["tests/business.test.mjs"],
            "test_runner": "node",
            "test_command": "node --test tests/business.test.mjs",
        })
        with open(os.path.join(self.workspace, "src", "service.mjs"), "w",
                  encoding="utf-8") as stream:
            stream.write("export function run() { throw new Error('implementation bug'); }\n")
        code = (
            "import test from 'node:test';\n"
            "import assert from 'node:assert/strict';\n"
            "import { run } from '../src/service.mjs';\n"
            "test('AC-1 业务函数正常返回', () => { assert.ok(true); run(); });\n"
        )
        stage, node, task = self.stage(
            code, task=task, files=["tests/business.test.mjs"])
        result = test_unit.execute_test_unit(
            self.workspace, stage, node, task, timeout=30)
        self.assertFalse(result["ok"])
        self.assertEqual(result["status"], "FAILED_ASSERTION")
        self.assertEqual(result["report"]["failure_owner"], "implementation")

    def test_node_assertion_without_business_frame_targets_implementation(self):
        task = task_with("业务函数返回预期值")
        task.update({
            "files": ["tests/assertion.test.mjs"],
            "test_runner": "node",
            "test_command": "node --test tests/assertion.test.mjs",
        })
        with open(os.path.join(self.workspace, "src", "service.mjs"), "w",
                  encoding="utf-8") as stream:
            stream.write("export function value() { return 1; }\n")
        code = (
            "import test from 'node:test';\n"
            "import assert from 'node:assert/strict';\n"
            "import { value } from '../src/service.mjs';\n"
            "test('AC-1 业务函数返回预期值', () => { assert.equal(value(), 2); });\n"
        )
        stage, node, task = self.stage(
            code, task=task, files=["tests/assertion.test.mjs"])
        result = test_unit.execute_test_unit(
            self.workspace, stage, node, task, timeout=30)
        self.assertFalse(result["ok"])
        self.assertEqual(result["status"], "FAILED_ASSERTION")
        self.assertEqual(result["report"]["failure_owner"], "implementation")

    def test_node_assertion_for_undeclared_helper_api_targets_test_generation(self):
        task = task_with("业务函数返回预期值")
        task.update({
            "files": ["tests/assertion.test.mjs"],
            "test_runner": "node",
            "test_command": "node --test tests/assertion.test.mjs",
        })
        with open(os.path.join(self.workspace, "src", "service.mjs"), "w",
                  encoding="utf-8") as stream:
            stream.write("export const controller = {};\n")
        code = (
            "import test from 'node:test';\n"
            "import assert from 'node:assert/strict';\n"
            "import { controller } from '../src/service.mjs';\n"
            "test('AC-1 业务函数返回预期值', () => {\n"
            "  assert.equal(typeof controller.getState, 'function');\n"
            "});\n"
        )
        stage, node, task = self.stage(
            code, task=task, files=["tests/assertion.test.mjs"])
        result = test_unit.execute_test_unit(
            self.workspace, stage, node, task, timeout=30)
        self.assertFalse(result["ok"])
        self.assertEqual(result["status"], "FAILED_TEST")
        self.assertEqual(result["report"]["failure_owner"], "test")

    def test_node_spec_report_skip_marker_is_not_counted_as_failure(self):
        statuses = test_unit._node_output_statuses(
            "✔ AC-1 core behavior (1.2ms)\n"
            "﹣ AC-1 browser rendering (0.2ms) # SKIP requires browser\n"
            "ℹ tests 2\nℹ pass 1\nℹ fail 0\n"
        )
        self.assertEqual(statuses["AC-1 core behavior"], "passed")
        self.assertEqual(statuses["AC-1 browser rendering"], "skipped")

    def test_node_skipped_acceptance_case_is_reported_as_skipped(self):
        task = task_with("两数相加")
        task.update({
            "files": ["tests/skip.test.mjs"],
            "test_runner": "node",
            "test_command": "node --test tests/skip.test.mjs",
        })
        code = (
            "import test from 'node:test';\n"
            "import assert from 'node:assert/strict';\n"
            "test('AC-1 executable behavior', () => assert.equal(1 + 1, 2));\n"
            "test.skip('AC-1 browser-only behavior', () => {});\n"
        )
        stage, node, task = self.stage(
            code, task=task, files=["tests/skip.test.mjs"])
        result = test_unit.execute_test_unit(
            self.workspace, stage, node, task, timeout=30)
        self.assertTrue(result["ok"], result.get("error"))
        self.assertEqual(result["report"]["summary"]["passed"], 1)
        self.assertEqual(result["report"]["summary"]["skipped"], 1)
        self.assertEqual(result["report"]["summary"]["failed"], 0)

    def test_node_all_skipped_is_not_a_success_or_acceptance_coverage(self):
        task = task_with("两数相加")
        task.update({
            "files": ["tests/skip.test.mjs"],
            "test_runner": "node",
            "test_command": "node --test tests/skip.test.mjs",
        })
        code = (
            "import test from 'node:test';\n"
            "test.skip('AC-1 两数相加', () => {});\n"
        )
        stage, node, task = self.stage(
            code, task=task, files=["tests/skip.test.mjs"])
        result = test_unit.execute_test_unit(
            self.workspace, stage, node, task, timeout=30)
        self.assertFalse(result["ok"])
        self.assertEqual(result["status"], "FAILED_COVERAGE")
        self.assertEqual(result["report"]["coverage"][0]["status"], "uncovered")

    def test_pytest_all_skipped_is_not_a_success(self):
        task = task_with("两数相加")
        stage, node, task = self.stage(
            "import pytest\n\n@pytest.mark.skip(reason='not implemented')\n"
            "def test_ac1_add():\n    assert True\n",
            task=task,
        )
        result = test_unit.execute_test_unit(
            self.workspace, stage, node, task, timeout=30)
        self.assertFalse(result["ok"])
        self.assertEqual(result["status"], "FAILED_COVERAGE")
        self.assertEqual(result["report"]["summary"]["skipped"], 1)
        self.assertEqual(result["report"]["coverage"][0]["status"], "uncovered")

    def test_runtime_exception_inheritance_mutation_is_detected(self):
        source = os.path.join(self.workspace, "src", "service.py")
        with open(source, "w", encoding="utf-8") as stream:
            stream.write("AppError.__bases__ = (ValueError,)\n")
        findings = test_unit._unsafe_python_patterns(
            self.workspace, ["src/service.py"])
        self.assertEqual(len(findings), 1)
        self.assertIn("__bases__", findings[0])

    def test_node_invalid_state_setup_is_test_failure_not_implementation(self):
        task = task_with("状态按流程切换")
        task.update({
            "files": ["tests/state.test.mjs"],
            "test_runner": "node",
            "test_command": "node --test tests/state.test.mjs",
        })
        with open(os.path.join(self.workspace, "src", "service.mjs"), "w",
                  encoding="utf-8") as stream:
            stream.write(
                "export function setState(state) {\n"
                "  if (state === 'ready') throw new Error('E_INVALID_STATE: idle -> ready');\n"
                "}\n"
            )
        code = (
            "import test from 'node:test';\n"
            "import { setState } from '../src/service.mjs';\n"
            "test('AC-1 状态按流程切换', () => { setState('ready'); });\n"
        )
        stage, node, task = self.stage(
            code, task=task, files=["tests/state.test.mjs"])
        result = test_unit.execute_test_unit(
            self.workspace, stage, node, task, timeout=30)
        self.assertFalse(result["ok"])
        self.assertEqual(result["status"], "FAILED_TEST")
        self.assertEqual(result["report"]["failure_owner"], "test")

    def test_acceptance_mapping_reads_module_and_function_docstrings(self):
        mapping = test_unit.scan_acceptance_map({
            "tests/test_demo.py": (
                '"""验收条款 #1：错误提示明确。"""\n'
                "\n"
                "def test_login_errors():\n"
                '    """验收：错误提示明确。"""\n'
                "    assert True\n"
            )
        })
        entries = mapping["tests/test_demo.py"]
        self.assertEqual(entries[0]["case_id"], "test_login_errors")
        self.assertEqual(entries[0]["acceptance_ids"], ["AC-1"])

    def test_acceptance_mapping_uses_text_and_chinese_section_comments(self):
        single = test_unit.acceptance_spec(task_with("错误提示明确"))
        mapping = test_unit.scan_acceptance_map({
            "tests/test_demo.py": (
                '"""对应验收条款：错误提示明确。"""\n'
                "def test_login_errors():\n"
                "    assert True\n"
            )
        }, single)
        self.assertEqual(
            mapping["tests/test_demo.py"][0]["acceptance_ids"], ["AC-1"])

        multiple = test_unit.acceptance_spec(
            task_with("状态变更写审计日志", "越权指派被拒绝"))
        mapping = test_unit.scan_acceptance_map({
            "tests/test_demo.py": (
                "# 验收条款 1：状态变更写审计日志\n"
                "def test_status_log():\n"
                "    assert True\n"
                "# 验收条款 2：越权指派被拒绝\n"
                "def test_forbidden_assign():\n"
                "    assert True\n"
            )
        }, multiple)
        found = {
            item["case_id"]: item["acceptance_ids"]
            for item in mapping["tests/test_demo.py"]
        }
        self.assertEqual(found["test_status_log"], ["AC-1"])
        self.assertEqual(found["test_forbidden_assign"], ["AC-2"])

    def test_acceptance_mapping_includes_unittest_class_qualname(self):
        mapping = test_unit.scan_acceptance_map({
            "tests/test_demo.py": (
                "class TestLogin:\n"
                "    def test_ac1_login(self):\n"
                "        assert True\n"
            )
        })
        entry = mapping["tests/test_demo.py"][0]
        self.assertEqual(entry["case_id"], "test_ac1_login")
        self.assertEqual(entry["qualified_name"], "TestLogin::test_ac1_login")

    def test_test_gen_writes_only_staging_and_does_not_execute(self):
        class FakeClient:
            def __init__(self):
                self.calls = 0

            def chat(self, messages, tools=None, timeout=60, ai_id=None,
                     tool_choice=None, max_tokens=None):
                self.calls += 1
                if self.calls == 1:
                    return {
                        "content": "",
                        "tool_calls": [{
                            "id": "w1", "name": "write_file",
                            "arguments": {
                                "path": "tests/test_demo.py",
                                "content": (
                                    "def test_ac1_add():\n"
                                    "    from src.service import add\n"
                                    "    assert add(1, 2) == 3\n"
                                ),
                            },
                        }],
                        "usage": {"in": 1, "out": 1},
                    }
                return {
                    "content": "",
                    "tool_calls": [{
                        "id": "f1", "name": "finish",
                        "arguments": {
                            "summary": "生成 AC-1 用例",
                            "files": ["tests/test_demo.py"],
                        },
                    }],
                    "usage": {"in": 1, "out": 1},
                }

        agent = test_unit.TestGenAgent(
            FakeClient(), {"max_steps": 4}, self.workspace)
        result = agent.run(
            {"id": "T1", "task_id": "T1", "name": "测试", "kind": "verification"},
            {"task": task_with("两数相加"), "attempt": 1},
        )
        self.assertTrue(result["ok"], result.get("error"))
        self.assertEqual(result["output"]["test_files"], ["tests/test_demo.py"])
        self.assertFalse(os.path.exists(
            os.path.join(self.workspace, "tests", "test_demo.py")))
        staged = result["output"]["test_stage"]
        self.assertTrue(os.path.isfile(os.path.join(staged, "tests", "test_demo.py")))
        self.assertFalse(os.path.exists(
            os.path.join(self.workspace, ".autflow", "junit-T1.xml")))

    def test_test_gen_requires_acceptance_mapping_before_review(self):
        class FakeClient:
            def __init__(self):
                self.calls = 0

            def chat(self, messages, tools=None, timeout=60, ai_id=None,
                     tool_choice=None, max_tokens=None):
                self.calls += 1
                if self.calls == 1:
                    return {
                        "content": "",
                        "tool_calls": [{
                            "id": "w1",
                            "name": "write_file",
                            "arguments": {
                                "path": "tests/test_demo.py",
                                "content": "def test_login_errors():\n    assert 2 + 2 == 4\n",
                            },
                        }],
                        "usage": {"in": 1, "out": 1},
                    }
                return {
                    "content": "",
                    "tool_calls": [{
                        "id": "f1",
                        "name": "finish",
                        "arguments": {
                            "summary": "生成登录测试",
                            "files": ["tests/test_demo.py"],
                        },
                    }],
                    "usage": {"in": 1, "out": 1},
                }

        result = test_unit.TestGenAgent(
            FakeClient(), {"max_steps": 4}, self.workspace,
        ).run(
            {"id": "T1", "task_id": "T1", "name": "测试", "kind": "verification"},
            {"task": task_with("错误提示明确"), "attempt": 1},
        )
        self.assertFalse(result["ok"])
        self.assertEqual(result["error"]["code"], "FAILED_COVERAGE")
        self.assertEqual(result["output"]["uncovered_acceptance"], ["AC-1"])
        self.assertTrue(result["output"]["staged_code"])

    def test_node_test_gen_rejects_imports_missing_from_business_module(self):
        os.makedirs(os.path.join(self.workspace, "src", "modules"), exist_ok=True)
        with open(os.path.join(self.workspace, "src", "modules", "png.js"), "w",
                  encoding="utf-8") as stream:
            stream.write(
                "function resolvePngNoticeForFile(file) { return !!file; }\n"
                "export { resolvePngNoticeForFile };\n"
            )

        class FakeClient:
            def __init__(self):
                self.calls = 0

            def chat(self, messages, tools=None, timeout=60, ai_id=None,
                     tool_choice=None, max_tokens=None):
                self.calls += 1
                if self.calls == 1:
                    return {
                        "content": "",
                        "tool_calls": [{
                            "id": "w1", "name": "write_file",
                            "arguments": {
                                "path": "tests/png.test.mjs",
                                "content": (
                                    "import test from 'node:test';\n"
                                    "import { buildPngNotice } from '../src/modules/png.js';\n"
                                    "test('AC-1 png notice', () => {\n"
                                    "  assert.equal(buildPngNotice({}).visible, true);\n"
                                    "});\n"
                                ),
                            },
                        }],
                        "usage": {"in": 1, "out": 1},
                    }
                return {
                    "content": "",
                    "tool_calls": [{
                        "id": "f1", "name": "finish",
                        "arguments": {
                            "summary": "生成 PNG 测试",
                            "files": ["tests/png.test.mjs"],
                        },
                    }],
                    "usage": {"in": 1, "out": 1},
                }

        task = {
            "id": "T-PNG", "title": "PNG 提示测试", "kind": "verification",
            "module_id": "M1", "test_runner": "node",
            "files": ["tests/png.test.mjs"], "acceptance": ["PNG 显示无损提示"],
            "acceptance_sources": ["SP/M1/acceptance/1"],
        }
        result = test_unit.TestGenAgent(
            FakeClient(), {"max_steps": 4}, self.workspace,
        ).run(
            {"id": "N16", "task_id": "T-PNG", "name": "PNG 测试",
             "kind": "verification"},
            {"task": task, "attempt": 1},
        )
        self.assertFalse(result["ok"])
        self.assertEqual(result["error"]["code"], "FAILED_TEST")
        self.assertIn("buildPngNotice", result["error"]["reason"])
        self.assertEqual(result["output"]["test_report"]["failure_owner"], "test")
        self.assertEqual(result["output"]["test_files"], ["tests/png.test.mjs"])

    def test_passing_test_writes_structured_report(self):
        stage, node, task = self.stage(
            "def test_ac1_add():\n"
            "    from src.service import add\n"
            "    assert add(1, 2) == 3\n"
        )
        result = test_unit.execute_test_unit(
            self.workspace, stage, node, task, timeout=10)
        self.assertTrue(result["ok"], result)
        report = result["report"]
        self.assertEqual(report["summary"], {
            "passed": 1, "failed": 0, "skipped": 0, "collect_errors": 0,
        })
        self.assertEqual(report["cases"][0]["acceptance_id"], "AC-1")
        self.assertEqual(report["coverage"][0]["status"], "covered")
        self.assertIn("-m pytest", result["output"]["command"])
        self.assertEqual(result["report"]["runner"], "pytest")
        self.assertTrue(os.path.isfile(os.path.join(
            self.workspace, "test_report.json")))
        self.assertTrue(os.path.isfile(result["output"]["test_report_path"]))
        reviewed = test_unit.review_report(
            self.workspace, task, result["output"]["test_report_path"])
        self.assertTrue(reviewed["ok"], reviewed)
        self.assertTrue(reviewed["output"]["merged"])
        self.assertEqual(
            result["report"]["selected_tests"],
            ["tests/test_demo.py::test_ac1_add"],
        )

    def test_only_acceptance_mapped_tests_gate_the_node(self):
        stage, node, task = self.stage(
            "def test_ac1_add():\n"
            "    assert 1 + 1 == 2\n"
            "\n"
            "def test_extra_unmapped_case():\n"
            "    assert False, 'extra test should not gate acceptance'\n"
        )
        result = test_unit.execute_test_unit(
            self.workspace, stage, node, task, timeout=10)
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["report"]["summary"]["passed"], 1)
        self.assertEqual(result["report"]["summary"]["failed"], 0)

    def test_concurrent_report_writes_use_distinct_atomic_temp_files(self):
        path = os.path.join(self.workspace, "test_report.json")
        failures = []

        def write_one(index):
            try:
                test_unit._write_json(path, {"writer": index, "payload": [index] * 200})
            except Exception as exc:  # capture thread errors for the assertion below
                failures.append(exc)

        threads = [threading.Thread(target=write_one, args=(index,))
                   for index in range(12)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(failures, [])
        with open(path, "r", encoding="utf-8") as stream:
            saved = json.load(stream)
        self.assertIn(saved["writer"], range(12))
        self.assertEqual(saved["payload"], [saved["writer"]] * 200)
        leftovers = [name for name in os.listdir(self.workspace)
                     if name.startswith(".test_report.json-") and name.endswith(".tmp")]
        self.assertEqual(leftovers, [])

    def test_assertion_failure_is_graded_and_keeps_tail(self):
        stage, node, task = self.stage(
            "def test_ac1_add():\n"
            "    assert 1 + 1 == 3, 'intentional assertion'\n"
        )
        result = test_unit.execute_test_unit(
            self.workspace, stage, node, task, timeout=10)
        self.assertFalse(result["ok"])
        # 纯断言失败、不涉及 src 符号：归属不明，先按测试缺陷重写。
        self.assertEqual(result["error"]["code"], "FAILED_TEST")
        self.assertIn("intentional assertion",
                      result["report"]["output_tail"])
        self.assertEqual(result["report"]["summary"]["failed"], 1)

    def test_missing_dependency_is_blocked_before_execution(self):
        stage, node, task = self.stage(
            "def test_ac1_env():\n"
            "    import package_that_does_not_exist_98765\n"
            "    assert package_that_does_not_exist_98765\n"
        )
        failed_install = {
            "ok": False,
            "error": "No matching distribution found for "
                     "package_that_does_not_exist_98765",
            "output": "",
            "installed": [],
            "skipped": [],
        }
        with mock.patch.object(test_unit, "pip_install",
                               return_value=failed_install) as install, \
                mock.patch.object(test_unit, "_run_process") as run:
            result = test_unit.execute_test_unit(
                self.workspace, stage, node, task, timeout=10)
        self.assertEqual(result["error"]["code"], "FAILED_ENV")
        self.assertIn("package_that_does_not_exist_98765",
                      result["error"]["reason"])
        self.assertTrue(install.called)
        self.assertIn("package_that_does_not_exist_98765", install.call_args[0][1])
        run.assert_not_called()

    def test_runtime_missing_package_is_env_not_test(self):
        output = (
            "ERROR tests/test_m1.py - RuntimeError: The starlette.testclient "
            "module requires the httpx2 package to be installed."
        )
        self.assertEqual(test_unit._env_runtime_package(output), "httpx2")

    def test_runtime_missing_package_goes_env_without_retry_loop(self):
        stage, node, task = self.stage(
            "def test_ac1_client():\n"
            "    assert True\n"
        )
        fake = {
            "code": 1, "timeout": False, "duration_ms": 5,
            "output": "E   RuntimeError: The starlette.testclient module "
                      "requires the httpx2 package to be installed.",
        }
        with mock.patch.object(test_unit, "_run_process", return_value=fake):
            with mock.patch.object(test_unit, "pip_install",
                                   return_value={"ok": True, "installed": ["pytest"],
                                                 "output": ""}) as install:
                result = test_unit.execute_test_unit(
                    self.workspace, stage, node, task, timeout=10)
        self.assertEqual(result["error"]["code"], "FAILED_ENV")
        self.assertIn(["httpx2"],
                      [call[0][1] for call in install.call_args_list])
        self.assertNotEqual(result["report"].get("failure_owner"), "implementation")

    def test_syntax_error_is_test_code_error(self):
        stage, node, task = self.stage(
            "def test_ac1_broken(:\n"
            "    assert True\n"
        )
        result = test_unit.execute_test_unit(
            self.workspace, stage, node, task, timeout=10)
        self.assertEqual(result["error"]["code"], "FAILED_TEST")
        self.assertEqual(result["report"]["summary"]["collect_errors"], 1)

    def test_business_package_import_error_blames_implementation(self):
        package = os.path.join(self.workspace, "src", "brokenpkg")
        os.makedirs(package, exist_ok=True)
        with open(os.path.join(package, "models.py"), "w", encoding="utf-8") as stream:
            stream.write("class Existing:\n    pass\n")
        with open(os.path.join(package, "__init__.py"), "w", encoding="utf-8") as stream:
            stream.write("from .models import MissingThing\n")
        stage, node, task = self.stage(
            "def test_ac1_import():\n"
            "    from src.brokenpkg import models\n"
            "    assert models\n"
        )
        result = test_unit.execute_test_unit(
            self.workspace, stage, node, task, timeout=10)
        self.assertFalse(result["ok"])
        self.assertEqual(result["error"]["code"], "FAILED_IMPORT",
                         result["report"].get("output_tail"))
        self.assertIn("src/brokenpkg/__init__.py", result["error"]["reason"])

    def test_pytest_exit_code_four_business_import_error_blames_implementation(self):
        package = os.path.join(self.workspace, "src", "brokenpkg")
        os.makedirs(package, exist_ok=True)
        with open(os.path.join(package, "models.py"), "w", encoding="utf-8") as stream:
            stream.write("class Existing:\n    pass\n")
        with open(os.path.join(package, "service.py"), "w", encoding="utf-8") as stream:
            stream.write("from .models import MissingThing\n")
        stage, node, task = self.stage(
            "from src.brokenpkg import service\n\n"
            "def test_ac1_import():\n"
            "    assert service\n"
        )
        result = test_unit.execute_test_unit(
            self.workspace, stage, node, task, timeout=10)
        self.assertFalse(result["ok"])
        self.assertEqual(result["report"]["exit_code"], 4)
        self.assertEqual(result["error"]["code"], "FAILED_IMPORT",
                         result["report"].get("output_tail"))
        self.assertEqual(result["report"]["failure_owner"], "implementation")

    def test_test_only_missing_symbol_remains_test_error(self):
        stage, node, task = self.stage(
            "def test_ac1_import():\n"
            "    from src.service import missing_symbol\n"
            "    assert missing_symbol\n"
        )
        result = test_unit.execute_test_unit(
            self.workspace, stage, node, task, timeout=10)
        self.assertFalse(result["ok"])
        self.assertEqual(result["error"]["code"], "FAILED_TEST")

    def test_generated_python_imports_missing_symbol_is_rejected_before_review(self):
        tests_dir = os.path.join(self.workspace, "tests")
        os.makedirs(tests_dir, exist_ok=True)
        path = os.path.join(tests_dir, "test_missing_import.py")
        with open(path, "w", encoding="utf-8") as stream:
            stream.write(
                "from src.service import missing_symbol\n\n"
                "def test_ac1_missing():\n"
                "    assert missing_symbol\n"
            )
        problems = test_unit._missing_python_test_imports(
            self.workspace, ["tests/test_missing_import.py"])
        self.assertEqual(len(problems), 1)
        self.assertIn("missing_symbol", problems[0])
        self.assertIn("src/service.py", problems[0])

    def test_transitive_business_import_missing_symbol_is_caught_before_review(self):
        module_dir = os.path.join(self.workspace, "src", "m1")
        os.makedirs(module_dir, exist_ok=True)
        with open(os.path.join(module_dir, "models.py"), "w", encoding="utf-8") as stream:
            stream.write("class AppError(Exception):\n    pass\n")
        with open(os.path.join(module_dir, "service.py"), "w", encoding="utf-8") as stream:
            stream.write("from .models import AppError, ErrorCode\n")
        tests_dir = os.path.join(self.workspace, "tests")
        os.makedirs(tests_dir, exist_ok=True)
        with open(os.path.join(tests_dir, "test_m1.py"), "w", encoding="utf-8") as stream:
            stream.write("from src.m1 import models, service\n\n"
                         "def test_ac1_smoke():\n    assert models and service\n")

        problems = test_unit._missing_python_source_imports(
            self.workspace, ["tests/test_m1.py"])
        self.assertEqual(problems["test"], [])
        self.assertEqual(len(problems["implementation"]), 1, problems)
        self.assertIn("service.py", problems["implementation"][0])
        self.assertIn("ErrorCode", problems["implementation"][0])

    def test_module_api_call_missing_from_business_service_is_implementation_error(self):
        module_dir = os.path.join(self.workspace, "src", "m1")
        api_dir = os.path.join(self.workspace, "src", "api")
        os.makedirs(module_dir, exist_ok=True)
        os.makedirs(api_dir, exist_ok=True)
        with open(os.path.join(module_dir, "service.py"), "w", encoding="utf-8") as stream:
            stream.write("class TaskService:\n    def health(self):\n        return True\n")
        with open(os.path.join(api_dir, "m1.py"), "w", encoding="utf-8") as stream:
            stream.write("from src.m1 import service as m1_service\n"
                         "def health():\n    return m1_service.health_check()\n")
        tests_dir = os.path.join(self.workspace, "tests")
        os.makedirs(tests_dir, exist_ok=True)
        with open(os.path.join(tests_dir, "test_m1.py"), "w", encoding="utf-8") as stream:
            stream.write("from src.api import m1\n\n"
                         "def test_ac1_health():\n    assert m1.health()\n")

        problems = test_unit._missing_python_source_imports(
            self.workspace, ["tests/test_m1.py"])
        self.assertEqual(problems["test"], [])
        self.assertTrue(any("health_check" in problem
                            for problem in problems["implementation"]), problems)

    def test_test_module_call_to_undeclared_service_function_is_test_error(self):
        module_dir = os.path.join(self.workspace, "src", "m1")
        os.makedirs(module_dir, exist_ok=True)
        with open(os.path.join(module_dir, "service.py"), "w", encoding="utf-8") as stream:
            stream.write("def create_service():\n    return object()\n")
        tests_dir = os.path.join(self.workspace, "tests")
        os.makedirs(tests_dir, exist_ok=True)
        with open(os.path.join(tests_dir, "test_m1.py"), "w", encoding="utf-8") as stream:
            stream.write("from src.m1 import service as m1_service\n"
                         "def test_ac1_setup():\n"
                         "    m1_service.configure_database('tmp.db')\n")

        problems = test_unit._missing_python_source_imports(
            self.workspace, ["tests/test_m1.py"])
        self.assertTrue(any("configure_database" in problem
                            for problem in problems["test"]), problems)

    def test_pytest_compact_test_frame_prevents_false_implementation_attribution(self):
        source = os.path.join(self.workspace, "src", "service.py")
        with open(source, "a", encoding="utf-8") as stream:
            stream.write("\n\ndef _transmit_item():\n    return None\n")
        detail = (
            "AssertionError: assert <coroutine object post_items at 0x1234> == {'code': 1001}\n"
            "def test_ac1_api_post_items_whitespace_name_returns_1001():\n"
            "    # _transmit_item raises ValueError -> code=1001\n"
            "    resp = post_items({'name': '   '})\n"
            ">   assert resp == {'code': 1001}\n"
            "tests\\test_m2.py:282: AssertionError"
        )
        self.assertEqual(test_unit.failure_owner(detail, self.workspace), "test")

    def test_http_500_response_mismatch_is_implementation_failure(self):
        detail = (
            "AssertionError: assert 500 == 400\n"
            "tests\\test_m1.py:151: AssertionError"
        )
        self.assertEqual(test_unit.failure_owner(detail, self.workspace),
                         "implementation")

    def test_missing_whitelist_fixture_is_test_owner(self):
        detail = (
            "AssertionError: assert 202 == 200\n"
            "status, payload = login_student({'studentId': '2021001'})\n"
            "tests\\test_m2_ac1.py:55: AssertionError\n"
            "payload={'code': 'NOT_IN_WHITELIST'}"
        )
        self.assertEqual(test_unit.failure_owner(detail, self.workspace),
                         "test")

    def test_fake_session_header_is_test_owner(self):
        detail = (
            "AssertionError: assert 401 == 200\n"
            "headers={'X-Session-Id': 'session-m6-ac1'}\n"
            "tests\\test_m6_ac1.py:146: AssertionError\n"
            "{'code': 'UNAUTHORIZED', 'message': '请先登录'}"
        )
        self.assertEqual(test_unit.failure_owner(detail, self.workspace),
                         "test")

    def test_collection_error_in_imported_app_module_blames_implementation(self):
        app_dir = os.path.join(self.workspace, "app", "apply")
        os.makedirs(app_dir, exist_ok=True)
        source = os.path.join(app_dir, "models.py")
        with open(source, "w", encoding="utf-8") as stream:
            stream.write("router = APIRouter()\n")
        detail = (
            "collection failure\n"
            "tests\\test_apply_contract.py:7: in <module>\n"
            "    from app.apply.models import Apply\n"
            "app\\apply\\models.py:1: in <module>\n"
            "    router = APIRouter()\n"
            "NameError: name 'APIRouter' is not defined"
        )
        self.assertEqual(test_unit.failure_owner(detail, self.workspace),
                         "implementation")

    def test_collection_error_confined_to_test_module_blames_test(self):
        detail = (
            "collection failure\n"
            "tests\\test_contract.py:3: in <module>\n"
            "    from app.service import missing_symbol\n"
            "ImportError: cannot import name 'missing_symbol'"
        )
        self.assertEqual(test_unit.failure_owner(detail, self.workspace), "test")

    def test_fake_http_helper_inside_test_is_rejected(self):
        code = (
            "def test_ac1_put():\n"
            "    def _apply_put(path, body):\n"
            "        if not body.get('title'):\n"
            "            return 400\n"
            "        return 200\n"
            "    assert _apply_put('/api/notes/1', {'title': 'x'}) == 200\n"
        )
        problem = test_unit._test_file_problem(code)
        self.assertTrue(problem and "HTTP" in problem, problem)

    def test_single_file_exit_before_ready_blames_implementation(self):
        detail = (
            "subprocess exited before ready\n"
            "notes.py 在就绪前已退出（退出码 1）\n"
            "tests/test_m1.py:12: AssertionError"
        )
        self.assertEqual(test_unit.failure_owner(detail, self.workspace),
                         "implementation")

    def test_test_execution_runs_all_cases_after_first_failure(self):
        task = task_with("断言失败", "断言通过")
        code = (
            "from src.service import add\n\n"
            "def test_ac1_fails():\n"
            "    assert add(1, 2) == 4\n\n"
            "def test_ac2_passes():\n"
            "    assert add(1, 2) == 3\n"
        )
        stage, node, task = self.stage(code, task=task)
        result = test_unit.execute_test_unit(
            self.workspace, stage, node, task, timeout=10)
        summary = result["report"]["summary"]
        self.assertEqual(summary["failed"], 1)
        self.assertEqual(summary["passed"], 1)
        self.assertEqual(len(result["report"]["cases"]), 2)

    def test_test_execution_uses_isolated_copy(self):
        code = (
            "from pathlib import Path\n\n"
            "def test_ac1_add():\n"
            "    Path('probe.txt').write_text('x', encoding='utf-8')\n"
            "    from src.service import add\n"
            "    assert add(1, 2) == 3\n"
        )
        stage, node, task = self.stage(code)
        result = test_unit.execute_test_unit(
            self.workspace, stage, node, task, timeout=10)
        self.assertTrue(result["ok"], result)
        self.assertFalse(os.path.exists(
            os.path.join(self.workspace, "probe.txt")),
            "测试运行不得改写工作区，必须只作用于冻结执行副本")

    def test_tautology_only_test_file_is_rejected(self):
        problem = test_unit._test_file_problem(
            "def test_ac1_add():\n"
            "    # 占位测试，没有导入或调用任何业务代码\n"
            "    assert True\n")
        self.assertTrue(problem and "恒真占位" in problem, problem)

    def test_test_gen_prompt_requires_awaiting_async_business_functions(self):
        agent = test_unit.TestGenAgent(None, {}, self.workspace)
        prompt = agent._prompt(
            {"id": "T1", "name": "测试", "kind": "verification"},
            task_with("异步接口返回正确响应"),
        )
        self.assertIn("async def", prompt)
        self.assertIn("asyncio.run(async_func(...))", prompt)
        self.assertIn("不能直接对 coroutine 做下标", prompt)

    def test_test_gen_prompt_respects_constructor_validation(self):
        agent = test_unit.TestGenAgent(None, {}, self.workspace)
        prompt = agent._prompt(
            {"id": "T1", "name": "测试", "kind": "verification"},
            task_with("异常输入给出可见提示"),
            rework="ValidationError: FileRequest.file_id string_too_short",
        )
        self.assertIn("Pydantic BaseModel", prompt)
        self.assertIn("禁止让构造异常冒充入口返回值", prompt)
        self.assertIn("不得再次产生上面的错误签名", prompt)

    def test_node_prompt_prioritizes_current_module_and_exact_target(self):
        os.makedirs(os.path.join(self.workspace, "src", "modules"), exist_ok=True)
        with open(os.path.join(self.workspace, "src", "modules", "m7.js"), "w",
                  encoding="utf-8") as stream:
            stream.write("export function detectBrowser() { return 'chromium'; }\n")
        task = {
            "id": "T7", "module_id": "M7", "test_runner": "node",
            "files": ["tests/m7.test.mjs"], "acceptance": ["Chrome 可用"],
            "acceptance_sources": ["SP/M7/acceptance/1"],
        }
        prompt = test_unit.TestGenAgent(None, {}, self.workspace)._prompt(
            {"id": "N7", "name": "浏览器兼容性测试", "kind": "verification"}, task)
        self.assertIn("path 必须精确填写：tests/m7.test.mjs", prompt)
        self.assertIn("src/modules/m7.js", prompt)
        self.assertIn("detectBrowser", prompt)
        self.assertIn("不得猜测不存在的导出函数", prompt)

    def test_test_gen_prompt_injects_design_contract_and_anti_guess_rules(self):
        """测试生成 prompt 必须附上模块设计文档，并禁止臆造错误码/字段名。"""
        docs = os.path.join(self.workspace, "docs")
        os.makedirs(docs, exist_ok=True)
        with open(os.path.join(docs, "design-m3.md"), "w", encoding="utf-8") as stream:
            stream.write("- 结束时间不晚于开始时间：reason=END_BEFORE_START\n"
                         "- 状态：RESERVED / CANCELLED\n")
        agent = test_unit.TestGenAgent(None, {}, self.workspace)
        prompt = agent._prompt(
            {"id": "N1", "name": "测试"},
            {"id": "T1", "files": ["tests/test_x.py", "src/m3/service.py"],
             "acceptance": ["AC-1：非法时间段被拒绝"]})
        self.assertIn("【设计文档契约", prompt)
        self.assertIn("END_BEFORE_START", prompt)
        self.assertIn("不得臆造", prompt)
        self.assertIn("datetime.fromisoformat", prompt)
        self.assertIn("NO_SHOW_RELEASED 必须带 released_at", prompt)
        self.assertIn("测试必须自包含", prompt)
        self.assertIn("禁止手写 session-xxx", prompt)
        self.assertIn("不要把界面展示标签（如 '1-2'）当参数", prompt)
        self.assertIn("不得为了构造登录态/会话而 import 其他模块", prompt)
        self.assertIn("dataclasses.is_dataclass/asdict", prompt)
        self.assertIn("带 to_dict() 的普通类", prompt)
        self.assertIn("classroomId 优先于 id", prompt)
        self.assertIn("canceled 优先于 cancelled", prompt)
        self.assertIn("2025-05-12", prompt)
        self.assertIn("dataclass 模型会被误判", prompt)
        self.assertIn("禁止实例化或调用实现内部的 Repository", prompt)
        self.assertIn("app.url_map", prompt)
        self.assertIn("不得因为枚举不到内部路由表", prompt)

    def test_missing_acceptance_case_is_reported(self):
        stage, node, task = self.stage(
            "def test_ac1_add():\n"
            "    assert True\n",
            task=task_with("两数相加", "非法输入被拒"),
        )
        result = test_unit.execute_test_unit(
            self.workspace, stage, node, task, timeout=10)
        self.assertFalse(result["ok"])
        self.assertEqual(result["error"]["code"], "FAILED_COVERAGE")
        self.assertEqual(result["report"]["uncovered_acceptance"], ["AC-2"])
        self.assertIn("有未验证的验收条款", result["error"]["reason"])

    def test_timeout_kills_test_process_tree(self):
        stage, node, task = self.stage(
            "import time\n"
            "def test_ac1_slow():\n"
            "    time.sleep(30)\n"
        )
        started = os.times().elapsed
        result = test_unit.execute_test_unit(
            self.workspace, stage, node, task, timeout=1)
        elapsed = os.times().elapsed - started
        self.assertEqual(result["error"]["code"], "FAILED_TIMEOUT")
        self.assertTrue(result["report"]["timeout"])
        self.assertLess(elapsed, 8)
        self.assertIn("强制终止进程树", result["error"]["reason"])

    def test_review_rejects_broken_or_incomplete_report(self):
        task = task_with("两数相加")
        path = os.path.join(self.workspace, "test_report.json")
        with open(path, "w", encoding="utf-8") as stream:
            json.dump({
                "summary": {"passed": 1, "failed": 0, "skipped": 0,
                            "collect_errors": 0},
                "cases": [{"id": "test_ac1_add", "acceptance_id": "AC-1",
                           "status": "passed", "file": "tests/test_demo.py"}],
                "coverage": [{"acceptance_id": "AC-1", "status": "uncovered",
                              "case_id": ""}],
            }, stream)
        result = test_unit.review_report(self.workspace, task, path)
        self.assertFalse(result["ok"])
        self.assertIn("有未验证的验收条款", result["error"]["reason"])

    def test_review_rejects_empty_report_even_with_zero_failures(self):
        task = task_with("两数相加")
        path = os.path.join(self.workspace, "test_report.json")
        with open(path, "w", encoding="utf-8") as stream:
            json.dump({
                "summary": {"passed": 0, "failed": 0, "skipped": 0,
                            "collect_errors": 0},
                "cases": [],
                "coverage": [],
            }, stream)
        result = test_unit.review_report(self.workspace, task, path)
        self.assertFalse(result["ok"])
        self.assertIn("没有任何测试用例", result["error"]["reason"])


class ReviewAgentStaticGuardTest(unittest.TestCase):
    def test_status_todo_string_is_not_reported_as_unfinished_work(self):
        result = review_agent.static_review([{
            "path": "src/models.py",
            "code": 'STATUS_TODO = "todo"\n',
        }])
        self.assertFalse(any("未完成标记" in item.get("title", "")
                             for item in result["findings"]))

    def test_explicit_todo_comment_is_still_reported(self):
        result = review_agent.static_review([{
            "path": "src/models.py",
            "code": "# TODO: implement this\n",
        }])
        self.assertTrue(any("未完成标记" in item.get("title", "")
                            for item in result["findings"]))

    def test_static_review_parses_full_code_not_ai_truncated_fragment(self):
        full_code = "def build():\n    return (\n        1\n    )\n"
        result = review_agent.static_review([{
            "path": "src/service.py",
            "code": "def build():\n    return (\n",
            "full_code": full_code,
        }])
        self.assertEqual(result["syntax_errors"], 0)
        self.assertFalse(any(
            item.get("title", "").startswith("语法错误")
            for item in result["findings"]
        ))

    def test_ai_prompt_says_display_truncation_is_not_source_damage(self):
        messages = review_agent._ai_messages({
            "files": [{
                "path": "src/service.py", "code": "def build():\n    return (\n",
                "lines": 500,
            }],
            "static": {"checked_files": 1, "syntax_errors": 0, "findings": []},
        })
        prompt = messages[-1]["content"]
        self.assertIn("不属于源文件", prompt)
        self.assertIn("语法错误 0 个", prompt)
        self.assertIn("不得仅凭展示片段", prompt)


class LLMErrorClassificationTest(unittest.TestCase):
    def test_http_402_is_non_retryable_quota_error(self):
        error = urllib.error.HTTPError(
            "https://example.invalid/v1/chat/completions", 402,
            "Payment Required", {},
            io.BytesIO(b'{"error":{"message":"Insufficient Balance"}}'),
        )
        client = llm_client.LLMClient(None)
        with mock.patch("urllib.request.urlopen", side_effect=error):
            with self.assertRaises(llm_client.LLMError) as raised:
                client._post("https://example.invalid", {}, {}, 1)
        self.assertEqual(raised.exception.code, "E-QUOTA")
        self.assertIn("余额", raised.exception.message)


class ToolAgentOutputGuardTest(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="autflow-tool-output-")
        self.workspace = Workspace(
            os.path.join(self.root, "workspace")).ensure()
        self.task = {
            "id": "T2",
            "files": ["src/service.py", "tests/test_service.py"],
        }
        self.node = {
            "id": "I1",
            "name": "实现服务",
            "kind": "implementation",
            "out_schema": "code-result-v1",
        }

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def run_agent(self, replies):
        class FakeClient:
            def __init__(self):
                self.replies = list(replies)

            def chat(self, messages, tools=None, timeout=60, ai_id=None,
                     tool_choice=None, max_tokens=None):
                reply = self.replies.pop(0) if len(self.replies) > 1 else self.replies[0]
                return dict(reply, usage={"in": 1, "out": 1})

        return ToolAgent(
            FakeClient(), {"max_steps": 4, "model": "fake"},
            self.workspace, run_tests=False,
        ).run(self.node, {"task": self.task, "attempt": 1})

    @staticmethod
    def write_reply(path, content):
        return {
            "content": "",
            "tool_calls": [{
                "id": "write",
                "name": "write_file",
                "arguments": {"path": path, "content": content},
            }],
        }

    @staticmethod
    def finish_reply():
        return {
            "content": "",
            "tool_calls": [{
                "id": "finish",
                "name": "finish",
                "arguments": {"summary": "完成了", "files": []},
            }],
        }

    def test_text_only_summary_cannot_complete_implementation(self):
        result = self.run_agent([{
            "content": "已经完成登录功能。",
            "tool_calls": [],
        }])
        self.assertFalse(result["ok"])
        self.assertIn("src/service.py", result["error"]["reason"])
        self.assertIn("没有写出任务目标文件", result["error"]["reason"])

    def test_unrelated_file_cannot_replace_required_targets(self):
        result = self.run_agent([
            self.write_reply(".keep", "done\n"),
            self.finish_reply(),
        ])
        self.assertFalse(result["ok"])
        self.assertTrue(os.path.isfile(
            os.path.join(self.workspace.root, ".keep")))
        self.assertIn("src/service.py", result["output"]["missing_files"])
        self.assertIn("无关文件", result["error"]["reason"])

    def test_task_write_scope_rejects_files_owned_by_other_tasks(self):
        agent = ToolAgent(
            None, {}, self.workspace, allowed_files=["docs/design-m2.md"])
        rejected = agent._exec_tool("write_file", {
            "path": "src/modules/m2.js", "content": "export const x = 1;\n"})
        self.assertFalse(rejected["ok"])
        self.assertIn("只能写入声明的目标文件", rejected["error"])
        self.assertFalse(os.path.exists(
            os.path.join(self.workspace.root, "src", "modules", "m2.js")))
        accepted = agent._exec_tool("write_file", {
            "path": "docs/design-m2.md", "content": "# Design\n"})
        self.assertTrue(accepted["ok"], accepted.get("error"))

    def test_placeholder_cannot_overwrite_existing_task_file(self):
        self.workspace.write("src/service.py", "def login():\n    return True\n")
        agent = ToolAgent(
            None, {}, self.workspace, allowed_files=["src/service.py"])

        rejected = agent._exec_tool("write_file", {
            "path": "src/service.py", "content": "placeholder"})

        self.assertFalse(rejected["ok"])
        self.assertIn("拒绝用占位词覆盖", rejected["error"])
        with open(os.path.join(self.workspace.root, "src", "service.py"),
                  encoding="utf-8") as stream:
            self.assertIn("def login", stream.read())

    def test_design_task_requires_declared_design_document(self):
        required = ToolAgent._required_targets(
            {"id": "D1", "kind": "design"},
            {"task": {"kind": "design", "files": ["docs/design-m2.md"]}},
        )
        self.assertEqual(required, ["docs/design-m2.md"])
        prompt = ToolAgent(None, {}, self.workspace)._system_prompt(
            {"id": "D1", "name": "压缩模块设计", "kind": "design"})
        self.assertIn("不得创建或修改 src/", prompt)
        self.assertIn("design-v1 JSON", prompt)

    def test_required_target_file_allows_normal_completion(self):
        result = self.run_agent([
            self.write_reply("src/service.py", "def login():\n    return True\n"),
            self.write_reply("tests/test_service.py", "def test_login():\n    assert login() is True\n"),
            self.finish_reply(),
        ])
        self.assertTrue(result["ok"], result.get("error"))
        self.assertIn("src/service.py", result["output"]["files"])
        self.assertIn("tests/test_service.py", result["output"]["files"])
        self.assertGreater(result["output"]["loc"], 0)

    def test_single_missing_target_repairs_empty_write_path(self):
        self.task = {
            "id": "T-test",
            "files": ["tests/browser.test.mjs"],
        }
        self.node = {
            "id": "V1",
            "name": "浏览器兼容性测试",
            "kind": "verification",
            "out_schema": "test-v1",
        }
        result = self.run_agent([
            self.write_reply("", (
                "import test from 'node:test';\n"
                "import assert from 'node:assert/strict';\n"
                "test('AC-1 browser', () => assert.equal(true, true));\n"
            )),
            self.finish_reply(),
        ])
        self.assertTrue(result["ok"], result.get("error"))
        self.assertTrue(os.path.isfile(os.path.join(
            self.workspace.root, "tests", "browser.test.mjs")))
        self.assertIn("tests/browser.test.mjs", result["output"]["files"])

    def test_single_missing_target_repairs_empty_path_before_content_retry(self):
        self.task = {"id": "T-design", "kind": "design",
                     "files": ["docs/design-demo.md"]}
        self.node = {"id": "D1", "name": "模块设计", "kind": "design",
                     "out_schema": "design-v1"}
        result = self.run_agent([
            self.write_reply("", ""),
            self.write_reply("docs/design-demo.md", "# 模块设计\n接口与状态约定。\n"),
            {"content": "", "tool_calls": [{
                "id": "finish", "name": "finish",
                "arguments": {"summary": json.dumps({
                    "artifact": "design-v1", "endpoints": [], "entities": []},
                    ensure_ascii=False), "files": ["docs/design-demo.md"]},
            }]},
        ])
        self.assertTrue(result["ok"], result.get("error"))
        with open(os.path.join(self.workspace.root, "docs", "design-demo.md"),
                  encoding="utf-8") as stream:
            self.assertIn("接口与状态约定", stream.read())

    def test_length_truncation_raises_budget_and_retries_tool_call(self):
        class FakeClient:
            def __init__(self):
                self.budgets = []
                self.calls = 0

            def chat(self, messages, tools=None, timeout=60, ai_id=None,
                     tool_choice=None, max_tokens=None):
                self.calls += 1
                self.budgets.append(max_tokens)
                if self.calls == 1:
                    reply = {
                        "content": "先做一段很长但被截断的分析",
                        "tool_calls": [],
                        "finish": "length",
                    }
                elif self.calls == 2:
                    reply = ToolAgentOutputGuardTest.write_reply(
                        "src/service.py", "def login():\n    return True\n")
                elif self.calls == 3:
                    reply = ToolAgentOutputGuardTest.write_reply(
                        "tests/test_service.py",
                        "def test_login():\n    assert login() is True\n")
                else:
                    reply = ToolAgentOutputGuardTest.finish_reply()
                return dict(reply, usage={"in": 1, "out": 1})

        client = FakeClient()
        result = ToolAgent(
            client, {"max_steps": 5, "model": "fake", "max_tokens": 4096},
            self.workspace, run_tests=False,
        ).run(self.node, {"task": self.task, "attempt": 1})
        self.assertTrue(result["ok"], result.get("error"))
        self.assertEqual(client.budgets[:2], [4096, 8192])

    def test_length_truncation_raises_budget_beyond_16384(self):
        """设置里已是 16384 时，编码阶段长度截断仍要有继续扩额的空间。"""

        class FakeClient:
            def __init__(self):
                self.budgets = []
                self.calls = 0

            def chat(self, messages, tools=None, timeout=60, ai_id=None,
                     tool_choice=None, max_tokens=None):
                self.calls += 1
                self.budgets.append(max_tokens)
                if self.calls == 1:
                    reply = {
                        "content": "输出很长，写到一半被截断",
                        "tool_calls": [],
                        "finish": "length",
                    }
                elif self.calls == 2:
                    reply = ToolAgentOutputGuardTest.write_reply(
                        "src/service.py", "def login():\n    return True\n")
                elif self.calls == 3:
                    reply = ToolAgentOutputGuardTest.write_reply(
                        "tests/test_service.py",
                        "def test_login():\n    assert login() is True\n")
                else:
                    reply = ToolAgentOutputGuardTest.finish_reply()
                return dict(reply, usage={"in": 1, "out": 1})

        client = FakeClient()
        result = ToolAgent(
            client, {"max_steps": 5, "model": "fake", "max_tokens": 16384},
            self.workspace, run_tests=False,
        ).run(self.node, {"task": self.task, "attempt": 1})
        self.assertTrue(result["ok"], result.get("error"))
        self.assertEqual(client.budgets[:2], [16384, 32768])

    def test_finish_is_forced_after_all_targets_are_written(self):
        class FakeClient:
            def __init__(self):
                self.calls = 0
                self.tool_choices = []

            def chat(self, messages, tools=None, timeout=60, ai_id=None,
                     tool_choice=None, max_tokens=None):
                self.calls += 1
                self.tool_choices.append(tool_choice)
                if self.calls == 1:
                    return {
                        "content": "",
                        "tool_calls": [
                            {
                                "id": "source",
                                "name": "write_file",
                                "arguments": {
                                    "path": "src/service.py",
                                    "content": "def login():\n    return True\n",
                                },
                            },
                            {
                                "id": "test",
                                "name": "write_file",
                                "arguments": {
                                    "path": "tests/test_service.py",
                                    "content": "def test_login():\n    assert login() is True\n",
                                },
                            },
                        ],
                        "usage": {"in": 1, "out": 1},
                    }
                return dict(
                    ToolAgentOutputGuardTest.finish_reply(),
                    usage={"in": 1, "out": 1},
                )

        client = FakeClient()
        result = ToolAgent(
            client, {"max_steps": 3, "model": "fake"},
            self.workspace, run_tests=False,
        ).run(self.node, {"task": self.task, "attempt": 1})
        self.assertTrue(result["ok"], result.get("error"))
        self.assertEqual(client.tool_choices[1], {
            "type": "function",
            "function": {"name": "finish"},
        })

    def test_out_of_scope_write_after_all_targets_does_not_erase_success(self):
        class FakeClient:
            def __init__(self):
                self.calls = 0

            def chat(self, messages, tools=None, timeout=60, ai_id=None,
                     tool_choice=None, max_tokens=None):
                self.calls += 1
                return {
                    "content": "",
                    "tool_calls": [
                        {
                            "id": "source",
                            "name": "write_file",
                            "arguments": {
                                "path": "src/service.py",
                                "content": "def login():\n    return True\n",
                            },
                        },
                        {
                            "id": "test",
                            "name": "write_file",
                            "arguments": {
                                "path": "tests/test_service.py",
                                "content": "def test_login():\n    assert login() is True\n",
                            },
                        },
                        {
                            "id": "extra",
                            "name": "write_file",
                            "arguments": {
                                "path": "src/foundation/errors.py",
                                "content": "class AppError(Exception):\n    pass\n",
                            },
                        },
                    ],
                    "usage": {"in": 1, "out": 1},
                }

        client = FakeClient()
        result = ToolAgent(
            client, {"max_steps": 4, "model": "fake"},
            self.workspace, run_tests=False,
            allowed_files=self.task["files"],
        ).run(self.node, {"task": self.task, "attempt": 1})

        self.assertTrue(result["ok"], result.get("error"))
        self.assertEqual(client.calls, 1)
        self.assertIn("src/service.py", result["output"]["files"])
        self.assertIn("tests/test_service.py", result["output"]["files"])
        self.assertTrue(result["output"].get("tool_errors"))
        self.assertFalse(os.path.exists(os.path.join(
            self.workspace.root, "src", "foundation", "errors.py")))

    def test_out_of_scope_writes_do_not_abort_before_target_is_written(self):
        self.task = {"id": "T3", "files": ["src/service.py"]}

        class FakeClient:
            def __init__(self):
                self.calls = 0

            def chat(self, messages, tools=None, timeout=60, ai_id=None,
                     tool_choice=None, max_tokens=None):
                self.calls += 1
                if self.calls <= 3:
                    return dict(ToolAgentOutputGuardTest.write_reply(
                        "docs/_tmp_note.md", "临时笔记"), usage={"in": 1, "out": 1})
                if self.calls == 4:
                    return dict(ToolAgentOutputGuardTest.write_reply(
                        "src/service.py", "def login():\n    return True\n"),
                        usage={"in": 1, "out": 1})
                return dict(ToolAgentOutputGuardTest.finish_reply(),
                            usage={"in": 1, "out": 1})

        client = FakeClient()
        result = ToolAgent(
            client, {"max_steps": 6, "model": "fake"},
            self.workspace, run_tests=False, allowed_files=["src/service.py"],
        ).run(self.node, {"task": self.task, "attempt": 1})
        self.assertTrue(result["ok"], result.get("error"))
        self.assertIn("src/service.py", result["output"]["files"])
        self.assertFalse(os.path.exists(os.path.join(
            self.workspace.root, "docs", "_tmp_note.md")))

    def test_truncated_write_failure_does_not_count_toward_invalid_budget(self):
        self.task = {"id": "T3", "files": ["src/service.py"]}
        truncated = {
            "content": "",
            "tool_calls": [{
                "id": "write",
                "name": "write_file",
                "arguments": {
                    "path": "src/service.py",
                    "content": 'def login():\n    """未闭合的文档字符串',
                },
            }],
            "finish": "length",
        }

        class FakeClient:
            def __init__(self):
                self.calls = 0
                self.budgets = []

            def chat(self, messages, tools=None, timeout=60, ai_id=None,
                     tool_choice=None, max_tokens=None):
                self.calls += 1
                self.budgets.append(max_tokens)
                if self.calls <= 2:
                    return dict(truncated, usage={"in": 1, "out": 1})
                if self.calls == 3:
                    return dict(ToolAgentOutputGuardTest.write_reply(
                        "src/service.py", "def login():\n    return True\n"),
                        usage={"in": 1, "out": 1})
                return dict(ToolAgentOutputGuardTest.finish_reply(),
                            usage={"in": 1, "out": 1})

        client = FakeClient()
        result = ToolAgent(
            client, {"max_steps": 6, "model": "fake", "max_tokens": 4096},
            self.workspace, run_tests=False,
        ).run(self.node, {"task": self.task, "attempt": 1})
        self.assertTrue(result["ok"], result.get("error"))
        self.assertEqual(client.budgets[:2], [4096, 8192])

    def test_retry_reports_required_files_written_by_previous_attempt(self):
        self.workspace.write("src/service.py", "def login():\n    return True\n")
        self.workspace.write("tests/test_service.py", "def test_login():\n    assert login() is True\n")

        result = self.run_agent([self.finish_reply()])

        self.assertTrue(result["ok"], result.get("error"))
        self.assertEqual(result["output"]["files"], [
            "src/service.py", "tests/test_service.py",
        ])
        self.assertNotEqual(result["output"]["sha256"], "e3b0c44298fc1c14")

    def test_concurrent_unrelated_change_is_not_reported_as_task_output(self):
        self.workspace.write("src/service.py", "def login():\n    return True\n")
        self.workspace.write("tests/test_service.py", "def test_login():\n    assert login() is True\n")

        class FakeClient:
            def __init__(self, workspace):
                self.workspace = workspace

            def chat(self, messages, tools=None, timeout=60, ai_id=None,
                     tool_choice=None, max_tokens=None):
                self.workspace.write(
                    ".autflow/test_staging/N99/manifest.json", '{"other": true}\n')
                return dict(ToolAgentOutputGuardTest.finish_reply(),
                            usage={"in": 1, "out": 1})

        result = ToolAgent(
            FakeClient(self.workspace), {"max_steps": 2, "model": "fake"},
            self.workspace, run_tests=False,
        ).run(self.node, {"task": self.task, "attempt": 2})

        self.assertTrue(result["ok"], result.get("error"))
        self.assertEqual(result["output"]["files"], self.task["files"])
        self.assertNotIn(".autflow/test_staging/N99/manifest.json",
                         result["output"]["files"])

    def test_rework_cannot_finish_without_changing_a_target_file(self):
        self.workspace.write("src/service.py", "def login():\n    return False\n")
        self.workspace.write("tests/test_service.py", "def test_login():\n    assert login() is True\n")

        class FakeClient:
            def chat(self, messages, tools=None, timeout=60, ai_id=None,
                     tool_choice=None, max_tokens=None):
                return dict(ToolAgentOutputGuardTest.finish_reply(),
                            usage={"in": 1, "out": 1})

        result = ToolAgent(
            FakeClient(), {"max_steps": 2, "model": "fake"},
            self.workspace, run_tests=False,
        ).run(self.node, {
            "task": self.task,
            "attempt": 2,
            "rework_context": "AssertionError: src/service.py login returned false",
        })

        self.assertFalse(result["ok"])
        self.assertIn("返工没有修改任何任务目标文件", result["error"]["reason"])

    def test_rework_empty_arguments_fall_back_to_file_named_by_failure(self):
        self.task = {
            "id": "T6",
            "files": ["src/m2/models.py", "src/m2/service.py", "src/m2/repository.py"],
        }
        self.node = {
            "id": "N10", "name": "任务管理模块功能实现",
            "kind": "implementation", "out_schema": "code-result-v1",
        }
        old_models = "OLD_MODELS = True\n"
        old_service = "SERVICE = True\n"
        old_repository = "REPOSITORY = True\n"
        self.workspace.write("src/m2/models.py", old_models)
        self.workspace.write("src/m2/service.py", old_service)
        self.workspace.write("src/m2/repository.py", old_repository)

        class FakeClient:
            def __init__(self):
                self.calls = 0

            def chat(self, messages, tools=None, timeout=60, ai_id=None,
                     tool_choice=None, max_tokens=None):
                self.calls += 1
                if tools is None:
                    return {
                        "content": "DEFAULT_PAGE_SIZE = 20\nMAX_PAGE_SIZE = 100\n",
                        "tool_calls": [], "usage": {"in": 2, "out": 3},
                    }
                return {
                    "content": "", "tool_calls": [{
                        "id": "empty-%d" % self.calls,
                        "name": "write_file", "arguments": {},
                    }], "usage": {"in": 1, "out": 1},
                }

        result = ToolAgent(
            FakeClient(), {"max_steps": 5, "model": "fake"},
            self.workspace, run_tests=False, allowed_files=self.task["files"],
        ).run(self.node, {
            "task": self.task,
            "attempt": 2,
            "rework_context": (
                "src\\m2\\service.py:20 imports constants; "
                "ImportError: cannot import DEFAULT_PAGE_SIZE from src.m2.models "
                "(workspace\\src\\m2\\models.py)"
            ),
        })

        self.assertTrue(result["ok"], result.get("error"))
        with open(os.path.join(self.workspace.root, "src", "m2", "models.py"),
                  encoding="utf-8") as stream:
            self.assertIn("DEFAULT_PAGE_SIZE = 20", stream.read())
        with open(os.path.join(self.workspace.root, "src", "m2", "service.py"),
                  encoding="utf-8") as stream:
            self.assertEqual(stream.read(), old_service)
        with open(os.path.join(self.workspace.root, "src", "m2", "repository.py"),
                  encoding="utf-8") as stream:
            self.assertEqual(stream.read(), old_repository)

    def test_empty_tool_arguments_fall_back_to_plain_single_file_code(self):
        self.task = {"id": "T-api", "files": ["src/api/m1.py"]}
        self.node = {"id": "N6", "name": "接口实现", "kind": "implementation",
                     "out_schema": "code-result-v1"}

        class FakeClient:
            def __init__(self):
                self.calls = 0
                self.tools_seen = []

            def chat(self, messages, tools=None, timeout=60, ai_id=None,
                     tool_choice=None, max_tokens=None):
                self.calls += 1
                self.tools_seen.append(tools)
                if tools is None:
                    return {
                        "content": "```python\ndef get_audits(task_id):\n    return []\n```",
                        "tool_calls": [], "usage": {"in": 2, "out": 3},
                    }
                return {
                    "content": "", "tool_calls": [{
                        "id": "empty-%d" % self.calls,
                        "name": "write_file", "arguments": {},
                    }], "usage": {"in": 1, "out": 1},
                }

        client = FakeClient()
        result = ToolAgent(
            client, {"max_steps": 6, "model": "fake"}, self.workspace,
            run_tests=False, allowed_files=self.task["files"],
        ).run(self.node, {"task": self.task, "attempt": 1})

        self.assertTrue(result["ok"], result.get("error"))
        self.assertEqual(client.calls, 3)
        target = os.path.join(self.workspace.root, "src", "api", "m1.py")
        self.assertGreater(os.path.getsize(target), 0)
        with open(target, encoding="utf-8") as stream:
            self.assertIn("def get_audits", stream.read())
        self.assertIn(None, client.tools_seen)

    def test_multiple_empty_writes_in_one_reply_use_plain_fallback_before_circuit(self):
        """真实兼容端点可能在一个响应里同时返回多个空 write_file。"""
        self.task = {"id": "T-api", "files": ["src/api/m3.py"]}
        self.node = {"id": "N12", "name": "状态审计接口实现",
                     "kind": "implementation", "out_schema": "code-result-v1"}

        class FakeClient:
            def __init__(self):
                self.calls = 0

            def chat(self, messages, tools=None, timeout=60, ai_id=None,
                     tool_choice=None, max_tokens=None):
                self.calls += 1
                if tools is None:
                    return {
                        "content": (
                            "```python\n"
                            "def get_task_audits(task_id):\n"
                            "    return {\"data\": [], \"task_id\": task_id}\n"
                            "```"
                        ),
                        "tool_calls": [], "usage": {"in": 2, "out": 3},
                    }
                return {
                    "content": "",
                    "tool_calls": [
                        {"id": "empty-1", "name": "write_file", "arguments": {}},
                        {"id": "empty-2", "name": "write_file", "arguments": {}},
                        {"id": "empty-3", "name": "write_file", "arguments": {}},
                    ],
                    "usage": {"in": 1, "out": 1},
                }

        client = FakeClient()
        result = ToolAgent(
            client, {"max_steps": 4, "model": "fake"}, self.workspace,
            run_tests=False, allowed_files=self.task["files"],
        ).run(self.node, {"task": self.task, "attempt": 1})

        self.assertTrue(result["ok"], result.get("error"))
        self.assertEqual(client.calls, 2)
        target = os.path.join(self.workspace.root, "src", "api", "m3.py")
        self.assertTrue(os.path.isfile(target))
        with open(target, encoding="utf-8") as stream:
            self.assertIn("def get_task_audits", stream.read())

    def test_empty_write_fallback_handles_remaining_files_in_multifile_task(self):
        self.task = {
            "id": "T-m1",
            "kind": "implementation",
            "files": ["src/m1/models.py", "src/m1/service.py", "src/api/m1.py"],
        }
        self.node = {"id": "N6", "name": "基础支撑模块功能实现",
                     "kind": "implementation", "out_schema": "code-result-v1"}

        class FakeClient:
            def __init__(self):
                self.tool_turns = 0
                self.fallback_turns = 0

            def chat(self, messages, tools=None, timeout=60, ai_id=None,
                     tool_choice=None, max_tokens=None):
                if tools is None:
                    self.fallback_turns += 1
                    prompt = messages[-1]["content"]
                    if "src/m1/service.py" in prompt:
                        return {"content": "```python\ndef list_tasks():\n    return []\n```",
                                "tool_calls": [], "usage": {"in": 1, "out": 1}}
                    raise AssertionError("unexpected fallback target: " + prompt[-300:])
                self.tool_turns += 1
                if self.tool_turns == 1:
                    return {"content": "", "tool_calls": [{
                        "id": "models", "name": "write_file",
                        "arguments": {"path": "src/m1/models.py",
                                      "content": ("class Task:\n"
                                                  "    def __init__(self, title):\n"
                                                  "        self.title = title\n")},
                    }], "usage": {"in": 1, "out": 1}}
                if self.tool_turns == 2:
                    return {"content": "", "tool_calls": [
                        {"id": "empty-1", "name": "write_file", "arguments": {}},
                        {"id": "empty-2", "name": "write_file", "arguments": {}},
                        {"id": "empty-3", "name": "write_file", "arguments": {}},
                    ], "usage": {"in": 1, "out": 1}}
                return {"content": "", "tool_calls": [{
                    "id": "api", "name": "write_file",
                    "arguments": {"path": "src/api/m1.py",
                                  "content": "def get_tasks():\n    return []\n"},
                }], "usage": {"in": 1, "out": 1}}

        client = FakeClient()
        result = ToolAgent(
            client, {"max_steps": 5, "model": "fake"}, self.workspace,
            run_tests=False, allowed_files=self.task["files"],
        ).run(self.node, {"task": self.task, "attempt": 1})

        self.assertTrue(result["ok"], result.get("error"))
        self.assertEqual(client.fallback_turns, 1)
        for rel in self.task["files"]:
            full = os.path.join(self.workspace.root, *rel.split("/"))
            self.assertTrue(os.path.isfile(full), rel)
            self.assertGreater(os.path.getsize(full), 0, rel)
        self.assertEqual(result["output"]["files"], self.task["files"])

    def test_single_empty_write_does_not_create_zero_byte_target(self):
        self.task = {"id": "T-api", "files": ["src/api/m1.py"]}
        self.node = {"id": "N6", "name": "接口实现", "kind": "implementation",
                     "out_schema": "code-result-v1"}
        result = self.run_agent([{
            "content": "", "tool_calls": [{
                "id": "empty", "name": "write_file", "arguments": {},
            }],
        }])
        self.assertFalse(result["ok"])
        self.assertFalse(os.path.exists(os.path.join(
            self.workspace.root, "src", "api", "m1.py")))

    def test_integration_node_can_finish_from_successful_test_without_writing_files(self):
        class FakeClient:
            def chat(self, messages, tools=None, timeout=60, ai_id=None,
                     tool_choice=None, max_tokens=None):
                return {
                    "content": "",
                    "tool_calls": [{
                        "id": "test", "name": "run_command",
                        "arguments": {"command": "npm test"},
                    }],
                    "usage": {"in": 1, "out": 1},
                }

        node = {"id": "N40", "name": "集成测试执行与结果汇总",
                "role": "tester", "out_schema": "test-v1"}
        task = {"id": "T-INTEG", "kind": "integration",
                "files": ["tests/test_integration.py"]}
        result = {"ok": True, "code": 0, "ms": 5,
                  "output": "ℹ tests 1\nℹ pass 1\nℹ fail 0", "timeout": False}
        with mock.patch("tool_agent.detect_test_command", return_value="npm test --silent"), \
                mock.patch.object(self.workspace, "run", return_value=result) as run:
            output = ToolAgent(
                FakeClient(), {"max_steps": 14, "model": "fake"},
                self.workspace,
            ).run(node, {"task": task, "attempt": 1})

        self.assertTrue(output["ok"], output.get("error"))
        self.assertEqual(output["output"].get("passed"), 1)
        self.assertEqual(output["output"].get("total"), 1)
        self.assertEqual(output["output"].get("command"), "npm test --silent")
        self.assertEqual(run.call_count, 1)

    def test_template_test_v1_tester_infers_integration_kind(self):
        node = {"id": "N40", "role": "tester", "out_schema": "test-v1"}
        self.assertEqual(ToolAgent._effective_kind(node, {}), "integration")
        self.assertEqual(ToolAgent._required_targets(node, {}), [])

    def test_integration_exit_zero_without_test_counts_is_not_green(self):
        class FakeClient:
            def chat(self, messages, tools=None, timeout=60, ai_id=None,
                     tool_choice=None, max_tokens=None):
                return {
                    "content": "",
                    "tool_calls": [{
                        "id": "test", "name": "run_command",
                        "arguments": {"command": "npm test --silent"},
                    }],
                    "usage": {"in": 1, "out": 1},
                }

        node = {"id": "N40", "role": "tester", "out_schema": "test-v1"}
        task = {"kind": "integration", "files": []}
        result = {"ok": True, "code": 0, "ms": 5,
                  "output": "command completed", "timeout": False}
        with mock.patch("tool_agent.detect_test_command", return_value="npm test --silent"), \
                mock.patch.object(self.workspace, "run", return_value=result):
            output = ToolAgent(
                FakeClient(), {"max_steps": 14, "model": "fake"},
                self.workspace,
            ).run(node, {"task": task, "attempt": 1})

        self.assertFalse(output["ok"])
        self.assertIn("没有识别到实际测试用例统计", output["error"]["reason"])

class EngineTestUnitIntegration(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.data_dir = tempfile.TemporaryDirectory(prefix="autflow-test-engine-")
        os.environ["AUTFLOW_DATA_DIR"] = cls.data_dir.name
        os.environ.pop("AUTFLOW_ENABLE_LOCAL_CODE_EXECUTION", None)
        global server
        import server as server_module
        server = server_module

    @classmethod
    def tearDownClass(cls):
        cls.data_dir.cleanup()

    def setUp(self):
        with server.ENGINE.lock:
            server.ENGINE.run["status"] = "IDLE"
            server.ENGINE.run["artifacts"] = []
            server.ENGINE.run["stats"] = {
                "dispatched": 0, "retries": 0, "skipped": 0,
                "human_waits": 0, "approval_returns": 0,
            }
            server.ENGINE.run["workspace"] = self.data_dir.name
            server.ENGINE.run["elapsed"] = 10
            server.ENGINE._thread = None

    def test_verification_agent_is_not_replaced_by_ai_review(self):
        node = {
            "id": "N17",
            "kind": "verification",
            "role": "tester",
            "ai_review": True,
            "task_id": "T-REVIEW-METADATA",
        }
        previous_local = server.LOCAL_CODE_EXECUTION_ENABLED
        try:
            server.LOCAL_CODE_EXECUTION_ENABLED = False
            server.ENGINE.run["tasks"] = [{
                "id": "T-REVIEW-METADATA",
                "kind": "review",
                "files": ["tests/test_review.py"],
            }]
            with mock.patch.object(server.SETTINGS, "public", return_value={"active": False}):
                self.assertTrue(server.ENGINE._is_code_review_node(node))
                self.assertEqual(server.ENGINE._agent_kind(node), "mock")
        finally:
            server.LOCAL_CODE_EXECUTION_ENABLED = previous_local

    def test_module_review_scope_excludes_other_or_global_modules(self):
        workspace = os.path.join(self.data_dir.name, "review-scope")
        for rel, body in {
            "README.md": "global foundation\n",
            "src/m2/service.py": "def create():\n    return True\n",
            "tests/test_m2.py": "def test_create():\n    assert True\n",
        }.items():
            target = os.path.join(workspace, *rel.split("/"))
            os.makedirs(os.path.dirname(target), exist_ok=True)
            with open(target, "w", encoding="utf-8") as stream:
                stream.write(body)
        server.ENGINE.run["workspace"] = workspace
        server.ENGINE.run["tasks"] = [
            {"id": "T1", "kind": "foundation", "module_id": "",
             "files": ["README.md"], "acceptance": ["一键启动"]},
            {"id": "T6", "kind": "implementation", "module_id": "M2",
             "files": ["src/m2/service.py"], "acceptance": ["实现创建"]},
            {"id": "T7", "kind": "verification", "module_id": "M2",
             "files": ["tests/test_m2.py"], "acceptance": ["测试创建"]},
            {"id": "T8", "kind": "review", "module_id": "M2",
             "files": [], "acceptance": ["评审创建功能"]},
        ]
        server.ENGINE.run["nodes"] = {
            "N5": {"id": "N5", "task_id": "T1", "kind": "foundation",
                   "deps": [], "files": []},
            "N10": {"id": "N10", "task_id": "T6", "kind": "implementation",
                    "deps": ["N5"], "files": []},
            "N11": {"id": "N11", "task_id": "T7", "kind": "verification",
                    "deps": ["N10"], "files": []},
            "N12": {"id": "N12", "task_id": "T8", "kind": "review",
                    "deps": ["N11"], "files": []},
        }

        scope = server.ENGINE._collect_review_scope(server.ENGINE.run["nodes"]["N12"])

        self.assertEqual(scope["review_nodes"], ["N10", "N11"])
        self.assertEqual([item["path"] for item in scope["files"]],
                         ["src/m2/service.py", "tests/test_m2.py"])
        self.assertEqual([item["text"] for item in scope["acceptance"]],
                         ["评审创建功能"])

    def test_run_state_store_falls_back_to_last_valid_backup(self):
        path = os.path.join(self.data_dir.name, "state-backup-test.json")
        store = server.RunStateStore(path)
        first = {"run": {"run_id": "RUN-first", "status": "RUNNING"}}
        second = {"run": {"run_id": "RUN-second", "status": "WAITING_REVIEW"}}
        store.save(first)
        store.save(second)
        with open(path, "wb") as stream:
            stream.write(b"\x00" * 64)

        recovered = store.load()

        self.assertEqual(recovered, first)

    def test_run_state_store_recovers_newest_valid_temp_file(self):
        path = os.path.join(self.data_dir.name, "state-tmp-test.json")
        store = server.RunStateStore(path)
        payload = {"run": {"run_id": "RUN-from-tmp", "status": "RUNNING"}}
        older = path + ".1.tmp"
        newer = path + ".2.tmp"
        with open(older, "w", encoding="utf-8") as stream:
            json.dump({"run": {"run_id": "RUN-older"}}, stream)
        with open(newer, "w", encoding="utf-8") as stream:
            json.dump(payload, stream)
        os.utime(older, (100, 100))
        os.utime(newer, (200, 200))

        recovered = store.load()

        self.assertEqual(recovered, payload)
        with open(path, encoding="utf-8") as stream:
            self.assertEqual(json.load(stream), payload)
        self.assertFalse(os.path.exists(newer))

    def test_run_state_store_prunes_stale_temp_files_when_main_is_valid(self):
        path = os.path.join(self.data_dir.name, "state-prune-test.json")
        store = server.RunStateStore(path)
        payload = {"run": {"run_id": "RUN-main", "status": "RUNNING"}}
        store.save(payload)
        stale = path + ".999.tmp"
        with open(stale, "w", encoding="utf-8") as stream:
            json.dump({"run": {"run_id": "RUN-stale"}}, stream)
        os.utime(stale, (0, 0))

        store.save(payload)
        self.assertFalse(os.path.exists(stale))

    def test_recovered_workspace_rebases_to_current_project_data_dir(self):
        old_ws = r"C:\Users\old\project\data\workspaces\RUN-moved"
        new_ws = os.path.join(self.data_dir.name, "workspaces", "RUN-moved")
        run = {
            "run_id": "RUN-moved",
            "status": "WAITING_REVIEW",
            "workspace": old_ws,
            "nodes": {
                "N1": {
                    "logs": ["报告：" + old_ws + r"\.autflow\reports\N1.json"],
                    "test_report_path": old_ws + "/.autflow/reports/N1.json",
                    "source": {"root_abs": old_ws.upper()},
                },
                "N2": {"path": old_ws + "2\\other.txt"},
            },
        }
        previous = server.WORKSPACES_DIR
        try:
            server.WORKSPACES_DIR = os.path.join(self.data_dir.name, "workspaces")
            normalized = server.ENGINE._normalize_run(run)
        finally:
            server.WORKSPACES_DIR = previous

        self.assertEqual(normalized["workspace"], new_ws)
        node = normalized["nodes"]["N1"]
        self.assertEqual(node["test_report_path"], new_ws + "/.autflow/reports/N1.json")
        self.assertEqual(node["source"]["root_abs"], new_ws)
        self.assertEqual(node["logs"][0], "报告：" + new_ws + r"\.autflow\reports\N1.json")
        self.assertIn(old_ws + "2", normalized["nodes"]["N2"]["path"])

    def test_same_format_error_escalates_to_human_on_second_attempt(self):
        engine = server.ENGINE
        node = {"id": "N-format", "kind": "coding", "status": "RUNNING",
                "logs": [], "retry_count": 0, "max_retries": 3}
        engine._fail(node, server.make_error(
            "E-FORMAT", "代码生成失败：第 3 行 invalid syntax\n出错行：</final>"))
        self.assertEqual("READY", node["status"])
        self.assertEqual(1, node["format_failure_count"])
        engine._fail(node, server.make_error(
            "E-FORMAT", "代码生成失败：第 5 行 invalid syntax\n出错行：</final>"))
        self.assertEqual("WAITING_HUMAN", node["status"])
        self.assertEqual("same_signature", node["failure_route"]["reason"])
        self.assertEqual(2, node["format_failure_count"])

    def test_mixed_success_and_skipped_dependencies_do_not_stall(self):
        run = server.ENGINE.run
        previous = {key: run.get(key) for key in ("nodes", "edges", "events", "seq")}
        run["nodes"] = {
            "A": {"id": "A", "status": "SUCCESS", "deps": [], "logs": []},
            "B": {"id": "B", "status": "SKIPPED", "deps": [], "logs": []},
            "C": {"id": "C", "status": "PENDING", "deps": ["A", "B"],
                  "logs": [], "join": "all"},
            "D": {"id": "D", "status": "PENDING", "deps": ["A", "B"],
                  "logs": [], "join": "any"},
            "E": {"id": "E", "status": "SKIPPED", "deps": [], "logs": []},
            "F": {"id": "F", "status": "PENDING", "deps": ["B", "E"],
                  "logs": [], "join": "any"},
        }
        run["edges"] = []
        run["events"] = []
        run["seq"] = 0
        try:
            with server.ENGINE.lock:
                server.ENGINE._compute_ready()
            self.assertEqual(run["nodes"]["C"]["status"], "READY")
            self.assertEqual(run["nodes"]["D"]["status"], "READY")
            self.assertEqual(run["nodes"]["F"]["status"], "SKIPPED")
        finally:
            for key, value in previous.items():
                if value is None:
                    run.pop(key, None)
                else:
                    run[key] = value

    def make_nodes(self):
        impl = {
            "id": "I1", "type": "agent", "kind": "implementation",
            "role": "coder", "status": "SUCCESS", "attempts": [{"attempt": 1}],
            "deps": [], "logs": [], "output": {}, "gate": {},
        }
        test = {
            "id": "T1", "type": "agent", "kind": "verification",
            "role": "tester", "status": "RUNNING", "deps": ["I1"],
            "attempts": [{"attempt": 1, "result": "running"}],
            "logs": [], "output": {}, "gate": {},
            "test_phase": "approved", "test_stage": "",
            "test_timeout": 60, "max_rollbacks": 3, "rollback_count": 0,
            "rework_history": [],
        }
        server.ENGINE.run["nodes"] = {"I1": impl, "T1": test}
        server.ENGINE.run["edges"] = [{"source": "I1", "target": "T1", "active": True}]
        return impl, test

    def failure(self, code, reason):
        return server.AgentResult.failure(server.make_error(code, reason))

    def test_assertion_rework_targets_implementation_with_last_50_lines(self):
        impl, test = self.make_nodes()
        lines = "\n".join("line-%d" % i for i in range(1, 81))
        result = self.failure("FAILED_ASSERTION", "assertion")
        result.output = {"artifact": "test-v1", "passed": 0, "total": 1,
                         "output_tail": lines, "test_report": {},
                         "test_report_path": "", "test_files": []}
        with server.ENGINE.lock:
            server.ENGINE._handle_test_failure(test, result)
        self.assertEqual(impl["status"], "READY")
        self.assertEqual(test["status"], "PENDING")
        self.assertNotIn("line-1\n", impl["rework_context"])
        self.assertIn("line-80", impl["rework_context"])
        self.assertEqual(len(impl["rework_context"].splitlines()), 50)

    def test_implementation_import_error_targets_implementation(self):
        impl, test = self.make_nodes()
        with server.ENGINE.lock:
            server.ENGINE._handle_test_failure(
                test, self.failure(
                    "FAILED_IMPORT",
                    "实现代码导入失败：src/m1/__init__.py 第 8 行"))
        self.assertEqual(impl["status"], "READY")
        self.assertEqual(test["status"], "PENDING")
        self.assertIn("src/m1/__init__.py", impl["rework_context"])

    def test_environment_failure_escalates_without_rollback(self):
        _impl, test = self.make_nodes()
        with server.ENGINE.lock:
            server.ENGINE._handle_test_failure(
                test, self.failure("FAILED_ENV", "缺少依赖"))
        self.assertEqual(test["status"], "WAITING_HUMAN")
        self.assertEqual(test["rollback_count"], 0)
        self.assertEqual(server.ENGINE.run["status"], "WAITING_HUMAN")

    def test_injected_acceptance_failure_uses_controlled_rollback(self):
        impl, test = self.make_nodes()
        test.update({"rollback_to": "I1", "max_rollbacks": 2})
        server.ENGINE.run["stats"]["rollbacks"] = 0
        server.ENGINE.run["events"] = []
        with server.ENGINE.lock:
            server.ENGINE._handle_test_failure(
                test, self.failure("E-TEST-FAIL", "验收结果不符合预期"))
        self.assertEqual(test["rollback_count"], 1)
        self.assertEqual(test["status"], "PENDING")
        self.assertEqual(impl["status"], "PENDING")
        self.assertEqual(server.ENGINE.run["stats"]["rollbacks"], 1)
        self.assertEqual(test["rollback_history"][0]["error_code"], "E-TEST-FAIL")
        self.assertIn("rollback.started", [
            event.get("type") for event in server.ENGINE.run["events"]
        ])

    def test_rollback_persists_failed_integration_test_report(self):
        impl, test = self.make_nodes()
        test.update({
            "kind": "integration", "task_id": "T40", "rollback_to": "I1",
            "files": [{"path": "tests/test_integration.py"}],
            "max_rollbacks": 2,
        })
        result = self.failure("E-TEST-FAIL", "测试失败：pytest 退出码 1")
        result.output = {
            "artifact": "test-v1", "passed": 40, "total": 49,
            "command": "pytest -q",
            "output_tail": (
                "FAILED tests/test_integration.py::test_ac_m4_01 - assert 404 == 200\n"
                "9 failed, 40 passed"),
        }
        with server.ENGINE.lock:
            server.ENGINE._handle_test_failure(test, result)
        self.assertEqual(test["status"], "PENDING")
        report = test.get("test_report") or {}
        self.assertTrue(report)
        self.assertEqual(report["summary"]["passed"], 40)
        self.assertEqual(report["summary"]["failed"], 9)
        self.assertEqual(
            [case["case_id"] for case in report["cases"]],
            ["tests/test_integration.py::test_ac_m4_01"])
        self.assertTrue(os.path.isfile(test.get("test_report_path") or ""))
        self.assertEqual(
            test["rollback_history"][-1]["report"]["test_report"]["cases"][0]
            ["case_id"], "tests/test_integration.py::test_ac_m4_01")

    def test_fail_path_persists_failed_integration_report(self):
        """`_fail` 也必须先落盘失败报告，否则 N44 报告为空、回退无证据。"""
        impl, test = self.make_nodes()
        test.update({
            "kind": "integration", "task_id": "T40", "rollback_to": "I1",
            "files": [{"path": "tests/test_integration.py"}],
            "max_rollbacks": 2,
        })
        result = self.failure("E-TEST-FAIL", "测试失败：pytest 退出码 1")
        result.output = {
            "artifact": "test-v1", "passed": 16, "total": 34,
            "command": "pytest -q",
            "output_tail": (
                "FAILED tests/test_integration.py::test_ac_m5_03 - assert 200 == 409\n"
                "18 failed, 16 passed"),
        }
        with server.ENGINE.lock:
            server.ENGINE._fail(test, result.error, result.output)
        self.assertEqual(test["status"], "PENDING")
        report = test.get("test_report") or {}
        self.assertEqual(report["summary"]["passed"], 16)
        self.assertEqual(report["summary"]["failed"], 18)
        self.assertEqual(
            [case["case_id"] for case in report["cases"]],
            ["tests/test_integration.py::test_ac_m5_03"])
        self.assertTrue(os.path.isfile(test.get("test_report_path") or ""))
        self.assertEqual(
            test["rollback_history"][-1]["report"]["test_report"]["cases"][0]
            ["case_id"], "tests/test_integration.py::test_ac_m5_03")

    def test_non_acceptance_integration_failure_repairs_test_not_assembly(self):
        impl, test = self.make_nodes()
        test.update({
            "kind": "integration", "task_id": "T40", "rollback_to": "I1",
            "files": [{"path": "tests/test_integration.py"}],
            "max_rollbacks": 2,
        })
        result = self.failure("E-TEST-FAIL", "测试失败：pytest 退出码 1")
        result.output = {
            "artifact": "test-v1", "passed": 5, "total": 6,
            "command": "pytest -q",
            "output_tail": (
                "FAILED tests/test_integration.py::test_seed_data_matches_fixed_requirements - assert False is True\n"
                "1 failed, 5 passed"),
        }
        server.ENGINE.run["events"] = []
        with server.ENGINE.lock:
            server.ENGINE._handle_test_failure(test, result)
        self.assertEqual(test["status"], "PENDING")
        self.assertEqual(impl["status"], "SUCCESS")
        self.assertEqual(test.get("rollback_count", 0), 0)
        self.assertEqual(test.get("test_phase"), "generate")
        self.assertEqual(
            (test.get("test_report") or {}).get("failure_owner"), "test")

    def test_integration_interface_error_rewrites_test_before_implementation_rollback(self):
        impl, test = self.make_nodes()
        test.update({"kind": "integration", "task_id": "T40",
                     "rollback_to": "I1", "max_rollbacks": 2})
        result = self.failure("E-TEST-FAIL", "测试失败")
        result.output = {
            "artifact": "test-v1", "passed": 40, "total": 49,
            "output_tail": (
                "FAILED tests/test_m6.py::test_health - NameError\n"
                "ERROR tests/test_integration.py::test_login - Attr...\n"
                "9 failed, 40 passed, 18 errors"),
            "acceptance_results": [],
        }
        server.ENGINE.run["events"] = []
        with server.ENGINE.lock:
            server.ENGINE._handle_test_failure(test, result)
        self.assertEqual(test["status"], "PENDING")
        self.assertEqual(impl["status"], "SUCCESS")
        self.assertEqual(test.get("rollback_count", 0), 0)
        self.assertEqual(test.get("test_gen_retries"), 1)
        self.assertEqual(test.get("failure_route", {}).get("action"), "test_rewrite")
        self.assertEqual(test.get("failure_route", {}).get("owner"), "test")
        self.assertEqual(test.get("test_phase"), "generate")
        report = test.get("test_report") or {}
        self.assertEqual(report.get("failure_owner"), "test")
        self.assertTrue(os.path.isfile(test.get("test_report_path") or ""))
        self.assertNotIn("rollback.started", [
            event.get("type") for event in server.ENGINE.run["events"]
        ])

    def test_controlled_rollback_uses_file_owner_and_forwards_failure_context(self):
        owner = {
            "id": "N39", "type": "agent", "kind": "implementation", "role": "coder",
            "status": "SUCCESS", "attempts": [{"attempt": 1}], "deps": [], "logs": [],
            "output": {"files": [{"path": "src/m6/service.py"}]}, "gate": {},
            "task_id": "T35", "executing": False,
        }
        assembly = {
            "id": "N43", "type": "agent", "kind": "implementation", "role": "coder",
            "status": "SUCCESS", "attempts": [{"attempt": 1}], "deps": ["N39"], "logs": [],
            "output": {"files": [{"path": "src/app.py"}]}, "gate": {},
            "task_id": "T39", "executing": False,
        }
        test = {
            "id": "N44", "type": "agent", "kind": "integration", "role": "tester",
            "status": "RUNNING", "attempts": [{"attempt": 1, "result": "running"}],
            "deps": ["N43"], "logs": [], "output": {}, "gate": {},
            "rollback_to": "N43", "max_rollbacks": 3, "rollback_count": 0,
            "rework_history": [], "task_id": "T40", "executing": False,
        }
        server.ENGINE.run["nodes"] = {"N39": owner, "N43": assembly, "N44": test}
        server.ENGINE.run["edges"] = [
            {"source": "N39", "target": "N43", "active": True},
            {"source": "N43", "target": "N44", "active": True},
        ]
        result = self.failure("E-TEST-FAIL", "测试失败")
        result.output = {
            "artifact": "test-v1", "passed": 49, "total": 67,
            "test_report": {"failure_owner": "implementation",
                            "failure_signature": "E-TEST-FAIL"},
            "output_tail": (
                "E   NameError: name 'BaseHTTPRequestHandler' is not defined\n"
                "src\\m6\\service.py:275: NameError\n18 failed, 49 passed"),
        }
        with server.ENGINE.lock:
            server.ENGINE._handle_test_failure(test, result)
        self.assertEqual(test["rollback_history"][-1]["target"], "N39")
        self.assertEqual(test["rollback_count"], 1)
        self.assertEqual(owner["status"], "PENDING")
        self.assertEqual(assembly["status"], "PENDING")
        self.assertIn("BaseHTTPRequestHandler", owner.get("rework_context", ""))

    def test_rollback_target_uses_failing_test_symbols_when_no_impl_path_in_traceback(self):
        ws = self.data_dir.name
        for rel in ("tests/test_m5_ac1.py", "src/m5/service.py",
                    "src/m5/models.py", "src/api/m5.py"):
            path = os.path.join(ws, *rel.split("/"))
            os.makedirs(os.path.dirname(path), exist_ok=True)
            if not os.path.exists(path):
                with open(path, "w", encoding="utf-8") as stream:
                    stream.write("# test fixture\n")
        tests_dir = os.path.join(ws, "tests")
        os.makedirs(tests_dir, exist_ok=True)
        with open(os.path.join(tests_dir, "test_m5_ac1.py"), "w",
                  encoding="utf-8") as stream:
            stream.write(
                "from src.m5 import service as m5_service\n"
                "from src.m5 import models as m5_models\n"
                "from src.api import m5 as api_m5\n"
                "\n"
                "def test_service_checkin():\n"
                "    assert m5_service.checkin('R-1', '2025001', '123456')['id']\n"
                "\n"
                "def test_api_checkin():\n"
                "    assert api_m5.handle_request('GET', '/x') is not None\n"
            )
        service = {
            "id": "N33", "kind": "implementation", "status": "SUCCESS",
            "deps": [], "task_id": "T29", "executing": False,
            "output": {"files": [{"path": "src/m5/service.py"},
                                 {"path": "src/m5/models.py"}]},
            "logs": [], "gate": {},
        }
        api = {
            "id": "N34", "kind": "implementation", "status": "SUCCESS",
            "deps": [], "task_id": "T30", "executing": False,
            "output": {"files": [{"path": "src/api/m5.py"}]},
            "logs": [], "gate": {},
        }
        test = {
            "id": "N35", "kind": "verification", "status": "RUNNING",
            "deps": ["N33", "N34"], "rollback_to": "N34",
            "test_files": ["tests/test_m5_ac1.py"], "logs": [], "gate": {},
            "attempts": [{"attempt": 1, "result": "running"}],
        }
        run = server.ENGINE.run
        old = {k: run.get(k) for k in ("nodes", "edges", "workspace")}
        run["nodes"] = {"N33": service, "N34": api, "N35": test}
        run["edges"] = [
            {"source": "N33", "target": "N35", "active": True},
            {"source": "N34", "target": "N35", "active": True},
        ]
        run["workspace"] = ws
        try:
            tail = ("FAILED tests/test_m5_ac1.py::test_service_checkin - "
                    "KeyError: 'id'\n")
            target = server.ENGINE._rollback_target_for_failure(test, tail)
            self.assertEqual((target or {}).get("id"), "N33")
        finally:
            for key, value in old.items():
                if value is None:
                    run.pop(key, None)
                else:
                    run[key] = value

    def test_integration_failure_routes_to_acceptance_owner_and_propagates_context(self):
        ws = self.data_dir.name
        meta = os.path.join(ws, ".autflow")
        os.makedirs(meta, exist_ok=True)
        contract_data = {
            "tasks": [
                {"task_id": "T23", "module_id": "M4", "allowed_write": ["src/m4/service.py"]},
                {"task_id": "T24", "module_id": "M4", "allowed_write": ["src/api/m4.py"]},
                {"task_id": "T39", "module_id": "APP", "allowed_write": ["src/app.py"]},
            ],
            "acceptance": [
                {"acceptance_id": "AC-M4-01", "implemented_by_task_id": "T23"},
            ],
        }
        with open(os.path.join(meta, "contract.json"), "w", encoding="utf-8") as stream:
            json.dump(contract_data, stream, ensure_ascii=False)
        service = {
            "id": "N27", "kind": "implementation", "status": "SUCCESS",
            "deps": [], "task_id": "T23", "executing": False,
            "output": {"files": [{"path": "src/m4/service.py"}]}, "logs": [], "gate": {},
        }
        api = {
            "id": "N28", "kind": "implementation", "status": "SUCCESS",
            "deps": ["N27"], "task_id": "T24", "executing": False,
            "output": {"files": [{"path": "src/api/m4.py"}]}, "logs": [], "gate": {},
        }
        assembly = {
            "id": "N43", "kind": "implementation", "status": "SUCCESS",
            "deps": ["N28"], "task_id": "T39", "executing": False,
            "output": {"files": [{"path": "src/app.py"}]}, "logs": [], "gate": {},
        }
        test = {
            "id": "N44", "kind": "integration", "status": "RUNNING",
            "deps": ["N43"], "rollback_to": "N43", "max_rollbacks": 3,
            "rollback_count": 0, "task_id": "T40", "attempts": [{"attempt": 1, "result": "running"}],
            "logs": [], "gate": {}, "executing": False, "output": {},
        }
        run = server.ENGINE.run
        old = {k: run.get(k) for k in ("nodes", "edges", "tasks", "workspace")}
        run["nodes"] = {"N27": service, "N28": api, "N43": assembly, "N44": test}
        run["edges"] = [
            {"source": "N27", "target": "N28", "active": True},
            {"source": "N28", "target": "N43", "active": True},
            {"source": "N43", "target": "N44", "active": True},
        ]
        run["tasks"] = [
            {"id": "T23", "module_id": "M4"},
            {"id": "T24", "module_id": "M4"},
            {"id": "T39", "module_id": "APP"},
            {"id": "T40", "module_id": None},
        ]
        run["workspace"] = ws
        tail = ("FAILED tests/test_integration.py::test_ac_m4_01_mine_only_own_"
                "and_cancel_releases_slot - AssertionError: assert 404 == 200\n"
                "1 failed, 59 passed")
        try:
            target = server.ENGINE._rollback_target_for_failure(test, tail)
            self.assertEqual((target or {}).get("id"), "N27")
            failure_output = {
                "artifact": "test-v1", "summary": "测试失败",
                "output_tail": tail,
                "cases": [{"name": "test_ac_m4_01_mine_only_own_and_cancel_releases_slot",
                           "passed": False, "message": "assert 404 == 200"}],
            }
            with server.ENGINE.lock:
                ok = server.ENGINE._controlled_rollback(
                    test, {"code": "E-TEST-FAIL", "reason": "测试失败"},
                    failure_output, target)
            self.assertTrue(ok)
            self.assertEqual(service["status"], "PENDING")
            self.assertEqual(api["status"], "PENDING")
            self.assertIn("test_ac_m4_01", service.get("rework_context", ""))
            self.assertIn("test_ac_m4_01", api.get("rework_context", ""))
        finally:
            for key, value in old.items():
                if value is None:
                    run.pop(key, None)
                else:
                    run[key] = value

    def test_max_rollbacks_allows_that_many_repairs_before_circuit(self):
        impl, test = self.make_nodes()
        test.update({"max_rollbacks": 2, "rollback_count": 1})
        with server.ENGINE.lock:
            server.ENGINE._handle_test_failure(
                test, self.failure("FAILED_ASSERTION", "第二次失败仍应允许返工"))
        self.assertEqual(test["rollback_count"], 2)
        self.assertEqual(test["status"], "PENDING")
        self.assertEqual(impl["status"], "READY")

    def test_failure_after_max_rollbacks_opens_circuit(self):
        _impl, test = self.make_nodes()
        test["rollback_count"] = 3
        with server.ENGINE.lock:
            server.ENGINE._handle_test_failure(
                test, self.failure("FAILED_ASSERTION", "测试代码错误"))
        self.assertEqual(test["rollback_count"], 4)
        self.assertEqual(test["status"], "WAITING_HUMAN")
        self.assertEqual(server.ENGINE.run["status"], "WAITING_HUMAN")

    def test_manual_retry_resets_test_generation_budget(self):
        _impl, test = self.make_nodes()
        test["status"] = "WAITING_HUMAN"
        test["message"] = "测试生成重试预算耗尽，等待人工处理"
        test["test_gen_retries"] = 3
        test["rollback_count"] = 5
        test["failure_owner_history"] = [
            {"owner": "test", "signature": "old failure"}
        ]
        test["retry_signature"] = "old-workspace-signature"
        server.ENGINE.run["status"] = "WAITING_HUMAN"
        with mock.patch.object(server.ENGINE, "_ensure_loop"), \
                mock.patch.object(server.ENGINE, "persist"), \
                mock.patch.object(server.ENGINE, "_workspace_signature",
                                  return_value="new-workspace-signature"):
            with server.ENGINE.lock:
                ok, reason = server.ENGINE.retry_node("T1")
        self.assertTrue(ok, reason)
        self.assertEqual(test["test_gen_retries"], 0)
        # 人工重试只给一次新的执行预算，不能清空失败熔断历史。
        self.assertEqual(test["rollback_count"], 5)
        self.assertEqual(test["rollback_budget_floor"], 5)
        self.assertEqual(test["failure_owner_history"],
                         [{"owner": "test", "signature": "old failure"}])
        self.assertEqual(test["test_phase"], "generate")
        self.assertEqual(test["status"], "READY")

    def test_manual_retry_can_regenerate_frozen_test_once(self):
        _impl, test = self.make_nodes()
        server.ENGINE.run["tasks"] = [{
            "id": "T1", "kind": "verification", "test_frozen": True,
            "testgen_only": False, "files": ["tests/test_m1_ac1.py"],
        }]
        test.update({
            "task_id": "T1", "status": "WAITING_HUMAN",
            "test_phase": "approved", "test_files": ["tests/test_m1_ac1.py"],
            "message": "冻结测试失败但无法归因到实现",
        })
        server.ENGINE.run["status"] = "WAITING_HUMAN"
        with mock.patch.object(server.ENGINE, "_ensure_loop"), \
                mock.patch.object(server.ENGINE, "persist"):
            with server.ENGINE.lock:
                ok, reason = server.ENGINE.retry_node(
                    "T1", "按设计文档修正测试响应断言")
        self.assertTrue(ok, reason)
        self.assertEqual(test["test_phase"], "generate")
        self.assertTrue(test.get("manual_test_regen"))
        with mock.patch.object(server.ENGINE, "_emit"), \
                mock.patch.object(server.ENGINE, "persist"):
            server.ENGINE._start_node(test)
        self.assertEqual(test["test_phase"], "generate")
        self.assertNotIn("manual_test_regen", test)
        self.assertTrue(any("允许按反馈重新生成冻结测试" in line
                            for line in test["logs"]))
        # 一次性授权消费完后，普通调度仍必须执行已冻结测试，不能被测试生成绕过。
        test["test_phase"] = "generate"
        with mock.patch.object(server.ENGINE, "_emit"), \
                mock.patch.object(server.ENGINE, "persist"):
            server.ENGINE._start_node(test)
        self.assertEqual(test["test_phase"], "approved")

    def test_review_gate_requires_explicit_approval(self):
        _impl, test = self.make_nodes()
        test["status"] = "WAITING_REVIEW"
        test["test_phase"] = "review"
        server.ENGINE.run["status"] = "WAITING_REVIEW"
        with server.ENGINE.lock:
            ok, reason = server.ENGINE.review_test("T1", "approve", "验收映射完整")
        self.assertTrue(ok, reason)
        self.assertEqual(test["status"], "READY")
        self.assertEqual(test["test_phase"], "approved")
        self.assertEqual(server.ENGINE.run["status"], "RUNNING")

    def test_design_agent_returns_json_without_tools(self):
        class FakeClient:
            def __init__(self):
                self.calls = []

            def chat(self, messages, tools=None, force_json=False, timeout=60,
                     ai_id=None, max_tokens=None):
                self.calls.append({
                    "tools": tools,
                    "force_json": force_json,
                    "max_tokens": max_tokens,
                })
                return {
                    "content": json.dumps({
                        "artifact": "design-v1",
                        "endpoints": [{"method": "POST", "path": "/api/login"}],
                        "entities": [{"name": "User"}],
                    }),
                    "tool_calls": [],
                    "finish": "stop",
                    "usage": {"in": 1, "out": 1},
                }

        client = FakeClient()
        node = {
            "id": "N3",
            "name": "架构与接口设计",
            "kind": None,
            "out_schema": "design-v1",
        }
        previous = server.ENGINE.cfg.get("agent")
        previous_local = server.LOCAL_CODE_EXECUTION_ENABLED
        server.ENGINE.cfg["agent"] = "llm"
        server.LOCAL_CODE_EXECUTION_ENABLED = True
        try:
            self.assertEqual(server.ENGINE._agent_kind(node), "design")
        finally:
            server.ENGINE.cfg["agent"] = previous
            server.LOCAL_CODE_EXECUTION_ENABLED = previous_local
        result = server.DesignAgent(client).run(node, {"task": {}, "spec": {}})
        self.assertTrue(result.ok, result.error)
        self.assertEqual(result.output["endpoints"][0]["path"], "/api/login")
        self.assertIsNone(client.calls[0]["tools"])
        self.assertTrue(client.calls[0]["force_json"])
        self.assertGreaterEqual(client.calls[0]["max_tokens"], 8192)

    def test_design_agent_retries_after_length_truncation(self):
        class FakeClient:
            def __init__(self):
                self.budgets = []

            def chat(self, messages, tools=None, force_json=False, timeout=60,
                     ai_id=None, max_tokens=None):
                self.budgets.append(max_tokens)
                if len(self.budgets) == 1:
                    return {
                        "content": "",
                        "tool_calls": [],
                        "finish": "length",
                        "usage": {"in": 1, "out": 1},
                    }
                return {
                    "content": json.dumps({
                        "artifact": "design-v1",
                        "endpoints": [],
                        "entities": [],
                    }),
                    "tool_calls": [],
                    "finish": "stop",
                    "usage": {"in": 1, "out": 1},
                }

        client = FakeClient()
        previous_tokens = server.SETTINGS.data.get("max_tokens")
        server.SETTINGS.data["max_tokens"] = 8192
        try:
            result = server.DesignAgent(client).run(
                {"id": "N3", "name": "架构设计", "out_schema": "design-v1"},
                {"task": {}, "spec": {}},
            )
        finally:
            server.SETTINGS.data["max_tokens"] = previous_tokens
        self.assertTrue(result.ok, result.error)
        self.assertEqual(client.budgets[:2], [8192, 16384])

    def test_global_design_node_ignores_cross_module_public_api(self):
        class FakeClient:
            def chat(self, messages, **kwargs):
                self.messages = messages
                return {
                    "content": json.dumps({
                        "artifact": "design-v1",
                        "endpoints": [
                            {"method": "POST", "path": "/api/session"}
                        ],
                        "entities": [{"name": "Student"}],
                        "public_api": [
                            "src.app.create_app",
                            "src.m1.service.handle_request",
                        ],
                    }),
                    "tool_calls": [],
                    "finish": "stop",
                    "usage": {"in": 1, "out": 1},
                }

        client = FakeClient()
        contract = {
            "modules": [{
                "module_id": "M1",
                "owned_paths": ["src/m1/service.py"],
            }],
            "tasks": [],
        }
        result = server.DesignAgent(client).run(
            {
                "id": "N4",
                "name": "架构与接口设计",
                "out_schema": "design-v1",
            },
            {"task": {}, "spec": {}, "contract": contract},
        )
        self.assertTrue(result.ok, result.error)
        self.assertEqual(result.output["public_api"], [])
        self.assertEqual(result.output["endpoints"][0]["path"], "/api/session")
        prompt = "\n".join(
            str(item.get("content") or "") for item in client.messages
        )
        self.assertIn("public_api 必须为空数组", prompt)

    def test_test_unit_duration_accumulates_across_review_and_runner(self):
        node = {
            "id": "N6",
            "type": "agent",
            "kind": "verification",
            "role": "tester",
            "status": "READY",
            "attempts": [],
            "logs": [],
            "output": {},
            "gate": {},
            "duration": 0.0,
            "duration_base": 0.0,
            "phase_started_at": None,
            "test_phase": "generate",
        }
        with server.ENGINE.lock:
            server.ENGINE.run["nodes"] = {"N6": node}
            server.ENGINE.run["status"] = "RUNNING"
            server.ENGINE.run["elapsed"] = 10.0
            server.ENGINE._start_node(node)
            server.ENGINE.run["elapsed"] = 18.0
            server.ENGINE._sync_running_durations()
            self.assertEqual(node["duration"], 8.0)

            node["status"] = "WAITING_REVIEW"
            node["test_phase"] = "review"
            node["status"] = "READY"
            node["test_phase"] = "approved"
            server.ENGINE.run["elapsed"] = 25.0
            server.ENGINE._start_node(node)
            server.ENGINE.run["elapsed"] = 31.0
            server.ENGINE._sync_running_durations()
            self.assertEqual(node["duration"], 14.0)
            self.assertIsNone(node["finished_at"])

    def test_tool_timeout_uses_model_settings_instead_of_60_second_hard_limit(self):
        node = {
            "id": "N8",
            "type": "agent",
            "kind": "implementation",
            "role": "coder",
            "status": "RUNNING",
            "executing": True,
            "exec_started": 0.0,
            "started_at": 0.0,
            "attempts": [{"attempt": 1, "result": "running"}],
            "logs": [],
            "gate": {},
            "timeout": None,
        }
        previous = server.SETTINGS.data.get("timeout")
        try:
            server.SETTINGS.data["timeout"] = 180
            with server.ENGINE.lock:
                server.ENGINE.run["nodes"] = {"N8": node}
                server.ENGINE.run["status"] = "RUNNING"
                server.ENGINE.run["elapsed"] = 100.0
                server.ENGINE._check_exec_timeouts()
            self.assertEqual(node["status"], "RUNNING")
            self.assertTrue(node["executing"])
        finally:
            server.SETTINGS.data["timeout"] = previous

    def test_llm_prompt_declares_test_v1_required_fields(self):
        prompt = server._llm_prompt(
            {
                "role": "qa",
                "name": "回归测试",
                "out_schema": "test-v1",
                "acceptance": ["回归既有功能无退化"],
            },
            {"requirement": "完整回归", "deps": ["N13"]},
        )
        self.assertIn("passed 整数", prompt)
        self.assertIn("total 整数", prompt)
        self.assertIn("acceptance_results 数组", prompt)

class TestGeneratedTestImportAttribution(unittest.TestCase):
    """RUN-20261213-727F/N16：测试文件 import 写错名字被判成"实现缺陷"，
    引擎于是去改业务实现而不是重写测试，导致 0/28 后连续 3 次转人工。"""

    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="autflow-import-attribution-")
        self.addCleanup(shutil.rmtree, self.root, True)
        self.workspace = os.path.join(self.root, "workspace")
        os.makedirs(self.workspace, exist_ok=True)

    def _write(self, rel, text):
        path = os.path.join(self.workspace, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(text)
        return path

    def test_generated_test_import_mistake_is_a_test_defect(self):
        self._write("src/pkg/__init__.py", "")
        self._write("src/pkg/models.py", "class Thing:\n    pass\n")
        self._write("tests/test_x.py",
                    "from src.pkg.models import Nope, Thing\n\n\n"
                    "def test_thing():\n    assert Thing\n")
        scan = test_unit._missing_python_source_imports(
            self.workspace, ["tests/test_x.py"])
        self.assertTrue(any("Nope" in item for item in scan["test"]), scan)
        self.assertEqual([], scan["implementation"],
                         "测试侧 import 错误被误判给实现：%r" % (scan["implementation"],))

    def test_business_module_import_mistake_still_blames_implementation(self):
        self._write("src/pkg/__init__.py", "")
        self._write("src/pkg/models.py", "class Thing:\n    pass\n")
        self._write("src/pkg/service.py",
                    "from .models import Missing, Thing\n\n\n"
                    "def serve():\n    return Thing()\n")
        self._write("tests/test_x.py",
                    "from src.pkg.service import serve\n\n\n"
                    "def test_serve():\n    assert serve is not None\n")
        scan = test_unit._missing_python_source_imports(
            self.workspace, ["tests/test_x.py"])
        self.assertTrue(
            any("Missing" in item for item in scan["implementation"]),
            "业务模块自身的坏 import 必须仍归实现：%r" % (scan,))
        self.assertEqual([], scan["test"])

    def test_import_of_defined_name_not_listed_in_all_is_not_missing(self):
        self._write("src/pkg/__init__.py", "")
        self._write("src/pkg/models.py",
                    "__all__ = ['Thing']\n\n"
                    "class Thing:\n    pass\n\n"
                    "def seed():\n    return []\n")
        self._write("src/pkg/service.py",
                    "from .models import Thing, seed\n\n\n"
                    "def serve():\n    return Thing(), seed()\n")
        self._write("tests/test_x.py",
                    "from src.pkg.service import serve\n\n\n"
                    "def test_serve():\n    assert serve is not None\n")
        scan = test_unit._missing_python_source_imports(
            self.workspace, ["tests/test_x.py"])
        self.assertEqual([], scan["test"], scan)
        self.assertEqual([], scan["implementation"], scan)
        self.assertIn("seed", test_unit._python_module_exports(
            os.path.join(self.workspace, "src", "pkg", "models.py")))

    def test_test_prompt_lists_real_api_surface(self):
        """测试生成 prompt 必须给出真实类/构造器签名，避免模型臆造
        BorrowService()/add_book 这类不存在的接口。"""
        self._write("src/pkg/service.py",
                    "class BorrowService:\n"
                    "    def __init__(self, readers, rules, items, clock=None):\n"
                    "        self.readers = readers\n"
                    "    def confirm_checkout(self, barcode, operator_id):\n"
                    "        return barcode\n")
        agent = test_unit.TestGenAgent(None, {}, self.workspace)
        prompt = agent._prompt(
            {"id": "N1", "name": "测试"},
            {"id": "T1", "files": ["tests/test_x.py", "src/pkg/service.py"],
             "acceptance": ["AC-1：能确认借出"]})
        self.assertIn("__init__(self, readers, rules, items, clock=None)", prompt)
        self.assertIn("confirm_checkout(self, barcode, operator_id)", prompt)
        # 被测模块必须排在上下文最前，不能被 src/api/* 挤出 20k 预算。
        body = prompt.split("【被测业务代码全文】", 1)[1]
        first_header = body.split("### ", 1)[1].split("\n", 1)[0]
        self.assertEqual("src/pkg/service.py", first_header)

    def test_rework_prompt_forbids_dropping_passed_tests(self):
        """返工提示必须要求“保留已通过测试、只补未覆盖 AC”，防止 AC 覆盖倒退。"""
        self._write("src/pkg/__init__.py", "")
        self._write("src/pkg/service.py",
                    "class Service:\n"
                    "    def __init__(self, db):\n        self.db = db\n")
        agent = test_unit.TestGenAgent(None, {}, self.workspace)
        prompt = agent._prompt(
            {"id": "N1", "name": "测试"},
            {"id": "T1", "files": ["tests/test_x.py"],
             "acceptance": ["AC-1：能创建", "AC-2：能查询"]},
            rework="pytest 失败：缺 AC-2 覆盖")
        self.assertIn("验收覆盖只增不减", prompt)
        self.assertIn("保留上一轮已经能通过", prompt)

    def test_rework_attempt_must_change_test_file(self):
        """重试轮若原样复制旧测试文件，必须判 FAILED_TEST 而不是再次 promote。"""
        self._write("tests/test_x.py",
                    "import pytest\n\n\n"
                    "def test_ac1_normal():\n    assert 1 == 1\n\n\n"
                    "def test_ac1_boundary():\n    assert 0 == 0\n\n\n"
                    "def test_ac1_error():\n    with pytest.raises(ValueError):\n"
                    "        int('x')\n")

        class _FakeTool(object):
            def __init__(self, *args, **kwargs):
                pass

            def run(self, node, ctx):
                return {"output": {"files": []}}

        original = test_unit._ToolGenAdapter
        test_unit._ToolGenAdapter = _FakeTool
        try:
            agent = test_unit.TestGenAgent(None, {}, self.workspace)
            result = agent.generate(
                {"id": "N9", "type": "test.integration", "name": "测试"},
                {"attempt": 2,
                 "task": {"files": ["tests/test_x.py"], "acceptance": []},
                 "rework_context": "上一轮 pytest 失败"})
        finally:
            test_unit._ToolGenAdapter = original
        self.assertFalse(result["ok"])
        self.assertEqual("FAILED_TEST", result["error"]["code"])
        self.assertIn("没有改写", result["error"]["reason"])



class TestGeneratedTestCtorArguments(unittest.TestCase):
    """RUN-20261213-727F/N16：测试里 ``BorrowService()`` 漏传 readers/rules/items，
    引擎要能在落盘前按真实 __init__ 签名拦下，而不是等 pytest 28 个全红。"""

    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="autflow-ctor-args-")
        self.addCleanup(shutil.rmtree, self.root, True)
        self.workspace = os.path.join(self.root, "workspace")
        os.makedirs(self.workspace, exist_ok=True)

    def _write(self, rel, text):
        path = os.path.join(self.workspace, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(text)
        return path

    def _service(self):
        self._write("src/m3/__init__.py", "")
        self._write("src/m3/service.py",
                    "class BorrowService:\n"
                    "    def __init__(self, readers, rules, items, clock=None):\n"
                    "        self.readers = readers\n")

    def test_missing_ctor_args_are_reported_before_running(self):
        self._service()
        self._write("tests/test_m3.py",
                    "from src.m3.service import BorrowService\n\n\n"
                    "def test_ac1_build():\n    BorrowService()\n")
        problems = test_unit._python_test_api_problems(
            self.workspace, ["tests/test_m3.py"])
        self.assertTrue(any("缺少必需参数" in item for item in problems), problems)
        self.assertIn("readers、rules、items", problems[0])
        self.assertIn("src/m3/service.py", problems[0])

    def test_complete_keyword_args_pass(self):
        self._service()
        self._write("tests/test_m3.py",
                    "from src.m3.service import BorrowService\n\n\n"
                    "def test_ac1_build():\n"
                    "    BorrowService(readers={}, rules={}, items={})\n")
        self.assertEqual([], test_unit._python_test_api_problems(
            self.workspace, ["tests/test_m3.py"]))

    def test_star_kwargs_call_is_not_flagged(self):
        self._service()
        self._write("tests/test_m3.py",
                    "from src.m3.service import BorrowService\n\n\n"
                    "def test_ac1_build(**config):\n"
                    "    BorrowService(**config)\n")
        self.assertEqual([], test_unit._python_test_api_problems(
            self.workspace, ["tests/test_m3.py"]))

    def test_same_class_name_in_another_module_is_not_used_as_fallback(self):
        """同名类不能跨模块套签名：m4 的 dataclass Reservation 没有显式
        __init__，不能被误用 m3 Reservation 的必填参数判成构造缺参。"""
        self._write("src/__init__.py", "")
        self._write("src/m3/__init__.py", "")
        self._write("src/m3/models.py",
                    "class Reservation:\n"
                    "    def __init__(self, purpose, headcount, contact):\n"
                    "        self.purpose = purpose\n")
        self._write("src/m4/__init__.py", "")
        self._write("src/m4/models.py",
                    "from dataclasses import dataclass\n\n\n"
                    "@dataclass\n"
                    "class Reservation:\n"
                    "    id: str\n"
                    "    studentId: str\n")
        self._write("tests/test_m4.py",
                    "from src.m4.models import Reservation\n\n\n"
                    "def test_ac1_build():\n"
                    "    Reservation(id='R1', studentId='2025001')\n")
        self.assertEqual([], test_unit._python_test_api_problems(
            self.workspace, ["tests/test_m4.py"]))

    def test_ctor_without_required_args_pass(self):
        self._write("src/m3/__init__.py", "")
        self._write("src/m3/service.py",
                    "class Plain:\n    def __init__(self):\n        self.x = 1\n")
        self._write("tests/test_m3.py",
                    "from src.m3.service import Plain\n\n\n"
                    "def test_ac1_build():\n    Plain()\n")
        self.assertEqual([], test_unit._python_test_api_problems(
            self.workspace, ["tests/test_m3.py"]))

    def test_generate_blocks_missing_ctor_args(self):
        """generate() 必须在落盘前拦下 BorrowService()，而不是等 pytest 全红。"""
        self._service()
        self._write("tests/test_x.py",
                    "def test_ac1_placeholder():\n    assert True\n")

        class _FakeTool(object):
            def __init__(self, *args, **kwargs):
                self.root = args[2].root

            def run(self, node, ctx):
                path = os.path.join(self.root, "tests", "test_x.py")
                with open(path, "w", encoding="utf-8") as fh:
                    fh.write("from src.m3.service import BorrowService\n\n\n"
                             "def test_ac1_build():\n"
                             "    service = BorrowService()\n"
                             "    assert service is not None\n")
                return {"output": {"files": ["tests/test_x.py"]}, "ok": True}

        original = test_unit._ToolGenAdapter
        test_unit._ToolGenAdapter = _FakeTool
        try:
            agent = test_unit.TestGenAgent(None, {}, self.workspace)
            result = agent.generate(
                {"id": "N1", "name": "测试"},
                {"attempt": 1,
                 "task": {"files": ["tests/test_x.py"], "acceptance": []}})
        finally:
            test_unit._ToolGenAdapter = original
        self.assertFalse(result["ok"])
        self.assertEqual("FAILED_TEST", result["error"]["code"])
        self.assertIn("缺少必需参数", result["error"]["reason"])
        self.assertIn("readers、rules、items", result["error"]["reason"])


class TestGeneratedTestCallInterfaces(unittest.TestCase):
    """RUN-20261223-BAB6：测试直接调用公开函数时，参数名/必填参数和返回值
    解包形状都要按真实实现提前校验，不能等 pytest 报 TypeError 再猜归属。"""

    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="autflow-call-iface-")
        self.addCleanup(shutil.rmtree, self.root, True)
        self.workspace = os.path.join(self.root, "workspace")
        os.makedirs(self.workspace, exist_ok=True)

    def _write(self, rel, text):
        path = os.path.join(self.workspace, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(text)
        return path

    def _service(self):
        self._write("src/m4/__init__.py", "")
        self._write(
            "src/m4/service.py",
            "def create_reservation(payload, session, *, root=None, student_id=None):\n"
            "    return 201, {'status': 'reserved'}\n\n"
            "def handle_request(method, path, payload, session=None) "
            "-> Tuple[int, Dict[str, Any], Dict[str, str]]:\n"
            "    return 200, {}, 'x'\n")

    def test_unknown_keyword_argument_is_reported(self):
        self._service()
        self._write("tests/test_m4.py",
                    "from src.m4 import service\n\n\n"
                    "def test_ac1():\n"
                    "    service.create_reservation({}, {}, bad=1)\n")
        problems = test_unit._python_test_call_problems(
            self.workspace, ["tests/test_m4.py"])
        self.assertTrue(any("真实签名没有的关键字参数：bad" in item
                            for item in problems), problems)
        self.assertIn("src/m4/service.py", problems[0])

    def test_missing_required_argument_is_reported(self):
        self._service()
        self._write("tests/test_m4.py",
                    "from src.m4 import service\n\n\n"
                    "def test_ac1():\n"
                    "    service.create_reservation({})\n")
        problems = test_unit._python_test_call_problems(
            self.workspace, ["tests/test_m4.py"])
        self.assertTrue(any("缺少必需参数：session" in item
                            for item in problems), problems)

    def test_getattr_unknown_public_entry_is_reported(self):
        self._service()
        self._write("tests/test_m4.py",
                    "from src.m4 import service\n\n\n"
                    "def test_ac1():\n"
                    "    handler = getattr(service, 'list_my_reservations', None)\n"
                    "    assert handler is not None\n")
        problems = test_unit._python_test_call_problems(
            self.workspace, ["tests/test_m4.py"])
        self.assertTrue(any("getattr(service, 'list_my_reservations')" in item
                            for item in problems), problems)
        self.assertIn("src/m4/service.py", problems[0])

    def test_return_tuple_unpack_shape_is_reported(self):
        self._service()
        self._write("tests/test_m4.py",
                    "from src.m4 import service\n\n\n"
                    "def test_ac1():\n"
                    "    status, body = service.handle_request('GET', '/api/x', {})\n")
        problems = test_unit._python_test_call_problems(
            self.workspace, ["tests/test_m4.py"])
        self.assertTrue(any("返回值被解包为 2 个值，但真实返回 3 元组" in item
                            for item in problems), problems)

    def test_real_signature_and_unpack_pass(self):
        self._service()
        self._write("tests/test_m4.py",
                    "from src.m4 import service\n\n\n"
                    "def test_ac1():\n"
                    "    status, body, headers = service.handle_request('GET', '/api/x', {})\n"
                    "    service.create_reservation({}, {}, root=None, student_id='S1')\n")
        self.assertEqual([], test_unit._python_test_call_problems(
            self.workspace, ["tests/test_m4.py"]))

    def test_calls_inside_pytest_raises_are_not_flagged(self):
        self._service()
        self._write("tests/test_m4.py",
                    "import pytest\nfrom src.m4 import service\n\n\n"
                    "def test_ac1():\n"
                    "    with pytest.raises(TypeError):\n"
                    "        service.create_reservation({}, {}, bad=1)\n")
        self.assertEqual([], test_unit._python_test_call_problems(
            self.workspace, ["tests/test_m4.py"]))

    def test_temp_data_with_api_handler_without_chdir_is_reported(self):
        self._write("src/api/__init__.py", "")
        self._write("src/api/m5.py",
                    "def handle_request(method, path, **kwargs):\n"
                    "    return 200, {}\n")
        self._write("tests/test_m5.py",
                    "from src.api.m5 import handle_request\n\n\n"
                    "def test_ac1(tmp_path):\n"
                    "    data_dir = tmp_path / 'data'\n"
                    "    data_dir.mkdir()\n"
                    "    status, body = handle_request('POST', '/api/x', now=None)\n"
                    "    assert status == 200\n")
        problems = test_unit._python_test_call_problems(
            self.workspace, ["tests/test_m5.py"])
        self.assertTrue(any("未传 data_dir" in item for item in problems), problems)
        self.assertIn("tests/test_m5.py", problems[0])

    def test_api_handler_with_monkeypatch_chdir_alone_is_still_reported(self):
        self._write("src/api/__init__.py", "")
        self._write("src/api/m5.py",
                    "def handle_request(method, path, **kwargs):\n"
                    "    return 200, {}\n")
        self._write("tests/test_m5.py",
                    "from src.api.m5 import handle_request\n\n\n"
                    "def test_chdir(tmp_path, monkeypatch):\n"
                    "    monkeypatch.chdir(tmp_path)\n"
                    "    status, body = handle_request('POST', '/api/x')\n"
                    "    assert status == 200\n")
        problems = test_unit._python_test_call_problems(
            self.workspace, ["tests/test_m5.py"])
        self.assertTrue(any("仅 monkeypatch.chdir" in item for item in problems), problems)

    def test_data_dir_fixture_with_api_handler_is_reported(self):
        self._write("src/api/__init__.py", "")
        self._write("src/api/m5.py",
                    "def handle_request(method, path, **kwargs):\n"
                    "    return 200, {}\n")
        self._write("tests/test_m5.py",
                    "from src.api.m5 import handle_request\n\n\n"
                    "def test_ac1(data_dir):\n"
                    "    status, body = handle_request('POST', '/api/x')\n"
                    "    assert status == 200\n")
        problems = test_unit._python_test_call_problems(
            self.workspace, ["tests/test_m5.py"])
        self.assertTrue(any("未传 data_dir" in item for item in problems), problems)

    def test_api_handler_with_data_dir_is_allowed(self):
        self._write("src/api/__init__.py", "")
        self._write("src/api/m5.py",
                    "def handle_request(method, path, **kwargs):\n"
                    "    return 200, {}\n")
        self._write("tests/test_m5.py",
                    "from src.api.m5 import handle_request\n\n\n"
                    "def test_data_dir(tmp_path):\n"
                    "    status, body = handle_request('POST', '/api/x', data_dir=str(tmp_path))\n"
                    "    assert status == 200\n")
        self.assertEqual([], test_unit._python_test_call_problems(
            self.workspace, ["tests/test_m5.py"]))

    def test_dict_returning_handler_cannot_be_tuple_unpacked(self):
        self._write("src/api/__init__.py", "")
        self._write("src/api/m5.py",
                    "def handle_request(method, path, **kwargs) -> dict:\n"
                    "    return {'http_status': 200, 'body': {}}\n")
        self._write("tests/test_m5.py",
                    "from src.api.m5 import handle_request\n\n\n"
                    "def test_ac1(data_dir):\n"
                    "    status, body = handle_request('POST', '/api/x', data_dir=str(data_dir))\n"
                    "    assert status == 200\n")
        problems = test_unit._python_test_call_problems(
            self.workspace, ["tests/test_m5.py"])
        self.assertTrue(any("返回值是 dict" in item and "解包" in item for item in problems), problems)

    def test_fixture_function_name_used_as_path_is_reported(self):
        self._write("tests/test_m3.py",
                    "from pathlib import Path\n\n\n"
                    "def data_dir(tmp_path):\n"
                    "    root = Path(data_dir)\n"
                    "    root.mkdir()\n"
                    "    return root\n\n\n"
                    "def test_ac1(data_dir):\n"
                    "    assert data_dir.exists()\n")
        problems = test_unit._python_test_call_problems(
            self.workspace, ["tests/test_m3.py"])
        self.assertTrue(any("把函数名当成路径" in item for item in problems), problems)
        self.assertTrue(any("Path(data_dir)" in item for item in problems), problems)

    def test_fixture_function_using_own_argument_is_allowed(self):
        self._write("tests/test_m3.py",
                    "from pathlib import Path\n\n\n"
                    "def data_dir(tmp_path):\n"
                    "    root = Path(tmp_path)\n"
                    "    root.mkdir()\n"
                    "    return root\n\n\n"
                    "def test_ac1(data_dir):\n"
                    "    assert data_dir.exists()\n")
        self.assertEqual([], test_unit._python_test_call_problems(
            self.workspace, ["tests/test_m3.py"]))


    def test_shared_module_service_fixture_with_writes_is_reported(self):
        source = (
            "import pytest\n"
            "class Service:\n"
            "    def __init__(self, root):\n"
            "        self.root = root\n"
            "@pytest.fixture(scope='module')\n"
            "def service(tmp_path_factory):\n"
            "    return Service(tmp_path_factory.mktemp('svc'))\n"
            "def test_ac_m4_01_cancel(client, service):\n"
            "    response = client.post('/api/reservations')\n"
            "    assert response.status_code == 201\n")
        problems = test_unit.python_test_file_structure_problems(
            source, "tests/test_integration.py")
        self.assertTrue(any("共享服务/存储" in item and "function scope" in item
                            for item in problems), problems)

    def test_shared_class_service_fixture_with_writes_is_reported(self):
        source = (
            "import pytest\n"
            "class Service:\n"
            "    def __init__(self, root):\n"
            "        self.root = root\n"
            "@pytest.fixture(scope='class')\n"
            "def service(tmp_path_factory):\n"
            "    return Service(tmp_path_factory.mktemp('svc'))\n"
            "def test_ac_m4_01_cancel(client, service):\n"
            "    response = client.post('/api/reservations')\n"
            "    assert response.status_code == 201\n")
        problems = test_unit.python_test_file_structure_problems(
            source, "tests/test_integration.py")
        self.assertTrue(any("共享服务/存储" in item and "function scope" in item
                            for item in problems), problems)

    def test_function_scoped_service_fixture_is_allowed(self):
        source = (
            "import pytest\n"
            "class Service:\n"
            "    def __init__(self, root):\n"
            "        self.root = root\n"
            "@pytest.fixture\n"
            "def service(tmp_path):\n"
            "    return Service(tmp_path)\n"
            "def test_ac_m4_01_cancel(client, service):\n"
            "    response = client.post('/api/reservations')\n"
            "    assert response.status_code == 201\n")
        self.assertEqual([], test_unit.python_test_file_structure_problems(
            source, "tests/test_integration.py"))

    def test_module_level_shared_service_with_writes_is_reported(self):
        source = (
            "class Service:\n"
            "    def __init__(self, root):\n"
            "        self.root = root\n"
            "service = Service('data')\n"
            "def test_ac_m4_01_cancel(client):\n"
            "    response = client.post('/api/reservations')\n"
            "    assert response.status_code == 201\n")
        problems = test_unit.python_test_file_structure_problems(
            source, "tests/test_integration.py")
        self.assertTrue(any("service (module-level)" in item for item in problems),
                        problems)

    def test_pytest_path_attribute_is_reported(self):
        source = (
            "import pytest\n"
            "def test_ac_m5_01_checkin(tmp_path):\n"
            "    (pytest.Path(str(tmp_path)) / 'reservations.json').write_text('[]')\n")
        problems = test_unit.python_test_file_structure_problems(
            source, "tests/test_m5_ac1.py")
        self.assertTrue(any("pytest.Path" in item for item in problems), problems)


class TestStaleReportCleanup(unittest.TestCase):
    def test_integration_start_removes_previous_root_report(self):
        root = tempfile.mkdtemp(prefix="autflow-stale-report-")
        self.addCleanup(shutil.rmtree, root, True)
        ws = os.path.join(root, "workspace")
        os.makedirs(ws, exist_ok=True)
        stale = os.path.join(ws, "test_report.json")
        with open(stale, "w", encoding="utf-8") as stream:
            stream.write('{"summary": {"passed": 10}, "stale": true}')
        node = {
            "id": "N44", "type": "agent", "kind": "integration", "role": "tester",
            "task_id": "T40", "name": "集成测试", "status": "READY",
            "logs": [], "deps": [], "attempts": [], "duration": 0.0,
            "timeout": 60, "test_timeout": 60, "message": "",
        }
        import server as server_module
        engine = server_module.Engine()
        engine.run = {
            "run_id": "RUN-STALE", "status": "RUNNING", "elapsed": 1.0,
            "workspace": ws, "nodes": {"N44": node}, "events": [],
            "workflow": {}, "edges": [], "tasks": [],
            "stats": {"retries": 0, "dispatched": 0, "human_waits": 0},
        }
        engine._start_node(node)
        self.assertFalse(os.path.exists(stale))
        self.assertEqual("RUNNING", node["status"])


class TestFailureContextExcerpt(unittest.TestCase):
    """实现节点返工时，失败现场必须带上失败测试的源码片段。"""

    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="autflow-excerpt-")
        os.makedirs(os.path.join(self.root, "tests"), exist_ok=True)
        path = os.path.join(self.root, "tests", "m1.test.mjs")
        with open(path, "w", encoding="utf-8") as stream:
            stream.write("\n".join([
                "import assert from 'node:assert';",
                "test('回归：扩展名回退', () => {",
                "  const mime = detectMime(makeFile('a.jpeg', 10, ''));",
                "  assert.strictEqual(mime, 'image/jpeg');",
                "});",
            ]) + "\n")

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def test_failure_context_appends_test_source_window(self):
        output = {"output": "\n".join([
            "not ok 13 - 回归：扩展名回退",
            "  AssertionError [ERR_ASSERTION]: Expected values to be strictly equal:",
            "    actual: 'image/png'",
            "    expected: 'image/jpeg'",
            "      at TestContext.<anonymous> (tests/m1.test.mjs:4:10)",
        ])}
        context = test_unit.failure_context(output, self.root)
        self.assertIn("【失败测试源码】tests/m1.test.mjs:4", context)
        self.assertIn("assert.strictEqual(mime, 'image/jpeg');", context)
        self.assertIn("ERR_ASSERTION", context)

    def test_failure_context_keeps_old_shape_without_workspace(self):
        output = {"output": "AssertionError: boom\n  at x (tests/a.mjs:3:1)"}
        context = test_unit.failure_context(output)
        self.assertIn("AssertionError: boom", context)
        self.assertNotIn("【失败测试源码】", context)

    def test_failure_excerpts_empty_when_no_test_location(self):
        self.assertEqual("", test_unit.failure_excerpts(self.root, "TypeError: nope"))


class TestNodeReportStatistics(unittest.TestCase):
    """Node 报告要把“没映射到 AC 的回归用例失败”统计进来。"""

    def test_unmapped_failed_titles_are_reported(self):
        statuses = {"AC-1 通过": "passed", "回归：坏": "failed", "AC-2 跳过": "skipped"}
        cases = [{"case_id": "AC-1 通过"}]
        self.assertEqual(["回归：坏"],
                         test_unit._unmapped_failed_titles(statuses, cases))

    def test_unmapped_failed_titles_ignore_mapped_failures(self):
        statuses = {"AC-1 坏": "failed"}
        cases = [{"case_id": "AC-1 坏"}]
        self.assertEqual([], test_unit._unmapped_failed_titles(statuses, cases))



class TestJsTestFileGuard(unittest.TestCase):
    """RUN-20261213-6BDE：截断的 tests/*.test.mjs 必须在落盘校验时被拒绝。"""

    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="autflow-js-guard-")

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def _write(self, name, text):
        path = os.path.join(self.root, name)
        with open(path, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
        return path

    @unittest.skipUnless(shutil.which("node"), "需要 node 才能做语法校验")
    def test_truncated_test_file_reports_truncation(self):
        path = self._write(
            "m1.test.mjs",
            "import test from 'node:test';\n"
            "test('AC-1', () => {\n  const rendered =\n")
        problem = test_unit._js_syntax_problem(path)
        self.assertIn("文件被截断", problem)
        self.assertIn("第", problem)

    @unittest.skipUnless(shutil.which("node"), "需要 node 才能做语法校验")
    def test_complete_esm_test_file_passes(self):
        path = self._write(
            "m1.test.mjs",
            "import test from 'node:test';\n"
            "import assert from 'node:assert/strict';\n"
            "test('AC-1', () => { assert.equal(1, 1); });\n")
        self.assertEqual("", test_unit._js_syntax_problem(path))

    def test_prompt_requires_complete_file_and_every_ac(self):
        agent = test_unit.TestGenAgent(None, {}, self.root)
        js_task = {
            "id": "T4", "module_id": "m1",
            "files": ["tests/m1.test.mjs"],
            "acceptance": ["a", "b", "c", "d"],
            "acceptance_sources": ["SP/M1/acceptance/%d" % i
                                   for i in (1, 2, 3, 4)],
        }
        prompt = agent._prompt({"id": "N8", "name": "测试"}, js_task)
        self.assertIn("不允许在半截停止", prompt)
        self.assertIn("包括最后一条", prompt)
        py_task = dict(js_task, files=["tests/test_m1.py"])
        py_prompt = agent._prompt({"id": "N8", "name": "测试"}, py_task)
        self.assertIn("不允许写到一半", py_prompt)


class TestFailureDiagnosis(unittest.TestCase):
    """失败归类：日志要能直接看出是截断、依赖、契约还是断言问题。"""

    def test_truncated_output_is_classified(self):
        diag = test_unit.diagnose_failure(
            "FAILED_TEST",
            "dom.selectBtn.dispatch('click',\n\n"
            "SyntaxError: Unexpected end of input\n"
            "    at compileSourceTextModule (node:internal/modules/esm/utils:318:16)")
        self.assertEqual("TRUNCATED_OUTPUT", diag["class"])
        self.assertIn("SyntaxError", diag["evidence"])
        self.assertTrue(diag["advice"])

    def test_missing_dependency_is_classified(self):
        diag = test_unit.diagnose_failure(
            "FAILED_TEST", "Error [ERR_MODULE_NOT_FOUND]: Cannot find package 'jsdom'")
        self.assertEqual("MISSING_DEPENDENCY", diag["class"])

    def test_local_import_mismatch_is_contract_problem(self):
        diag = test_unit.diagnose_failure(
            "FAILED_TEST", "Cannot find module '../src/modules/m1.js'")
        self.assertEqual("IMPORT_CONTRACT", diag["class"])

    def test_scope_failure_signature_is_not_coverage_gap(self):
        diag = test_unit.diagnose_failure(
            "FAILED_TEST", "",
            report={"failure_signature": "contract test scope violation",
                    "uncovered_acceptance": ["AC-1", "AC-2"]})
        self.assertEqual("IMPORT_CONTRACT", diag["class"])

    def test_uncovered_acceptance_is_coverage_gap(self):
        diag = test_unit.diagnose_failure(
            "FAILED_COVERAGE", "有未验证的验收条款：AC-4",
            report={"uncovered_acceptance": ["AC-4"]})
        self.assertEqual("COVERAGE_GAP", diag["class"])

    def test_assertion_failure_is_implementation_problem(self):
        diag = test_unit.diagnose_failure(
            "FAILED_ASSERTION", "AssertionError [ERR_ASSERTION]: expected 20 received 19")
        self.assertEqual("ASSERTION_MISMATCH", diag["class"])

    def test_timeout_and_env_are_classified(self):
        self.assertEqual("TIMEOUT", test_unit.diagnose_failure("FAILED_TIMEOUT", "")["class"])
        self.assertEqual("ENVIRONMENT", test_unit.diagnose_failure("FAILED_ENV", "")["class"])

    def test_interface_typeerror_beats_failed_case_assertion(self):
        report = {"failed": 1, "cases": [{
            "status": "failed",
            "detail": "TypeError: handle_login() got an unexpected keyword argument 'root'",
            "traceback": "tests/test_m2_ac1.py:121: TypeError: handle_login() "
                         "got an unexpected keyword argument 'root'",
        }]}
        diag = test_unit.diagnose_failure("FAILED_TEST", "", report=report)
        self.assertEqual("INTERFACE_MISMATCH", diag["class"])
        self.assertIn("unexpected keyword argument", diag["evidence"])

    def test_return_unpack_shape_is_interface_mismatch(self):
        diag = test_unit.diagnose_failure(
            "FAILED_TEST",
            "tests/test_m7.py:542: ValueError: too many values to unpack (expected 2)")
        self.assertEqual("INTERFACE_MISMATCH", diag["class"])

    def test_failed_case_beats_coverage_gap(self):
        """有用例跑挂时先报告断言问题，不能拿"有条款未覆盖"盖住真实失败。"""
        report = {
            "failed": 1, "uncovered_acceptance": ["AC-3", "AC-6"],
            "cases": [
                {"status": "passed", "case_id": "AC-1"},
                {"status": "failed", "case_id": "边界：取消仅在 running 时生效",
                 "detail": "expected 'cancelled', got 'partial'",
                 "traceback": "at m2.test.mjs:293:12\n"
                              "AssertionError [ERR_ASSERTION]: expected 'cancelled', actual 'partial'"}]}
        diag = test_unit.diagnose_failure(
            "FAILED_ASSERTION",
            "✔ 边界：mount 需要可查询容器，否则抛 TypeError (0.5606ms)",
            "有未验证的验收条款：AC-3、AC-6", report)
        self.assertEqual("ASSERTION_MISMATCH", diag["class"])
        self.assertIn("cancelled", diag["evidence"])
        self.assertNotIn("file:///", diag["evidence"])

    def test_evidence_does_not_use_passing_line(self):
        diag = test_unit.diagnose_failure(
            "FAILED_TEST",
            "✔ 边界：mount 需要可查询容器，否则抛 TypeError (0.5606ms)\n"
            "﹣ AC-3 Network 面板无图片上传请求 # SKIP\n"
            "✖ 边界：取消仅在 running 时生效 (2.1ms)\n"
            "AssertionError [ERR_ASSERTION]: expected 'cancelled', actual 'partial'")
        self.assertNotIn("✔", diag["evidence"])
        self.assertTrue(diag["evidence"].startswith("✖")
                        or "AssertionError" in diag["evidence"])


class TestExecTimeLimit(unittest.TestCase):
    """测试节点生成阶段不能套 60s 的 test_timeout，否则正常生成会被误杀。"""

    def _engine(self):
        import server
        engine = server.Engine.__new__(server.Engine)
        engine.run = {"nodes": {}, "events": [], "seq": 0}
        engine.version = 0
        return engine

    def test_generation_phase_gets_generation_budget(self):
        import server
        engine = self._engine()
        limit = engine._exec_time_limit(
            {"kind": "verification", "test_timeout": 60,
             "test_phase": "generate"})
        self.assertGreaterEqual(limit, server.GEN_TIMEOUT_DEFAULT)

    def test_approved_phase_still_uses_test_timeout(self):
        engine = self._engine()
        self.assertEqual(65.0, engine._exec_time_limit(
            {"kind": "verification", "test_timeout": 60,
             "test_phase": "approved"}))

    def test_explicit_node_timeout_wins_in_generation(self):
        engine = self._engine()
        self.assertEqual(600.0, engine._exec_time_limit(
            {"kind": "verification", "test_timeout": 60,
             "test_phase": "generate", "timeout": 600}))

    def _coding_node(self, elapsed, activity_at):
        engine = self._engine()
        engine.run.update({
            "elapsed": float(elapsed), "status": "RUNNING",
            "stats": {"retries": 0, "skipped": 0},
        })
        node = {
            "id": "N8", "kind": "implementation", "status": "RUNNING",
            "executing": True, "exec_started": 0.0,
            "exec_activity_at": float(activity_at),
            "attempts": [{"attempt": 1, "result": "running"}],
            "logs": [], "retry_count": 0, "max_retries": 2,
            "timeout": None,
        }
        engine.run["nodes"] = {"N8": node}
        return engine, node

    def test_coding_node_with_recent_activity_survives_total_timeout(self):
        import server
        previous = server.SETTINGS.data.get("timeout")
        try:
            server.SETTINGS.data["timeout"] = 180
            engine, node = self._coding_node(260.0, 250.0)
            engine._check_exec_timeouts()
            self.assertTrue(node["executing"])
            self.assertEqual("RUNNING", node["status"])
        finally:
            server.SETTINGS.data["timeout"] = previous

    def test_coding_node_idle_beyond_grace_is_killed(self):
        import server
        previous = server.SETTINGS.data.get("timeout")
        try:
            server.SETTINGS.data["timeout"] = 180
            engine, node = self._coding_node(200.0, 0.0)
            engine._check_exec_timeouts()
            self.assertFalse(node["executing"])
            self.assertEqual("E-TIMEOUT", node["attempts"][-1].get("error_code"))
            self.assertTrue(any("没有新的进展" in line for line in node["logs"]))
        finally:
            server.SETTINGS.data["timeout"] = previous

    def test_agent_log_refreshes_exec_activity_and_ignores_stale_token(self):
        import queue
        engine = self._engine()
        engine.run["elapsed"] = 120.0
        engine._log_q = queue.Queue()
        engine._results = queue.Queue()
        node = {
            "id": "N8", "status": "RUNNING", "executing": True,
            "exec_token": 7, "exec_started": 0.0,
            "exec_activity_at": 0.0, "logs": [],
        }
        engine.run["nodes"] = {"N8": node}
        engine._log_q.put(("N8", 7, "调用模型（第 1 步）"))
        engine._log_q.put(("N8", 6, "旧执行的日志"))
        engine._drain_results()
        self.assertEqual(120.0, node["exec_activity_at"])
        self.assertEqual(["调用模型（第 1 步）"], node["logs"])


class TestBlockedReason(unittest.TestCase):
    """上游等人工时，下游阻断原因要写清楚是谁、什么状态。"""

    def test_blocked_note_names_waiting_upstream(self):
        import server
        engine = server.Engine.__new__(server.Engine)
        engine.run = {
            "nodes": {
                "N12": {"id": "N12", "name": "生成测试", "status": "WAITING_HUMAN",
                        "deps": [], "message": "等待人工"},
                "N13": {"id": "N13", "name": "代码评审", "status": "PENDING",
                        "deps": ["N12"], "message": ""},
            },
            "edges": [], "events": [], "seq": 0, "stats": {"skipped": 0},
            "conditional": False,
        }
        engine.version = 0
        engine._branch_excluded = lambda n: False
        engine._degraded_review_ready = lambda n, deps: False
        engine._compute_ready()
        node = engine.run["nodes"]["N13"]
        self.assertEqual("BLOCKED", node["status"])
        self.assertIn("N12", node["message"])
        self.assertIn("待人工", node["message"])


class TestAutoApproveSelftest(unittest.TestCase):
    """方案 A：生成后 staging 自测；绿灯自动放行、红灯走重写，人工可打回。"""

    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="autflow_selftest_")
        self.addCleanup(shutil.rmtree, self.root, True)
        os.makedirs(os.path.join(self.root, "tests"), exist_ok=True)
        with open(os.path.join(self.root, "tests", "test_m3.py"), "w",
                  encoding="utf-8") as handle:
            handle.write("def test_old():\n    assert True\n")

    def _engine(self):
        import server
        engine = server.Engine.__new__(server.Engine)
        engine.run = {"workspace": self.root, "elapsed": 1.0}
        engine._agent_log = lambda node_id, message: None
        return engine

    def test_snapshot_and_restore_roundtrip(self):
        path = os.path.join(self.root, "tests", "test_new.py")
        snapshot = test_unit._snapshot_test_files(
            self.root, ["tests/test_m3.py", "tests/test_new.py"])
        self.assertIn("tests/test_m3.py", snapshot)
        self.assertIsNone(snapshot["tests/test_new.py"])
        with open(path, "w", encoding="utf-8") as handle:
            handle.write("broken")
        with open(os.path.join(self.root, "tests", "test_m3.py"),
                  "w", encoding="utf-8") as handle:
            handle.write("changed")
        test_unit._restore_test_files(self.root, snapshot)
        self.assertFalse(os.path.exists(path))
        with open(os.path.join(self.root, "tests", "test_m3.py"),
                  encoding="utf-8") as handle:
            self.assertIn("test_old", handle.read())

    def test_selftest_pass_keeps_files_and_marks_ok(self):
        engine = self._engine()
        node = {"id": "N16", "logs": []}
        out = {"test_stage": "stage", "test_files": ["tests/test_m3.py"]}
        fake = {"ok": True, "output": {"passed": 2, "total": 2, "duration_ms": 5},
                "error": None, "report": {"summary": {"passed": 2}}}
        with mock.patch.object(test_unit, "execute_test_unit",
                               return_value=fake) as run:
            result = engine._selftest_tests(node, out)
        self.assertTrue(result["ok"])
        self.assertTrue(node["selftest"]["ok"])
        self.assertEqual(2, node["selftest"]["passed"])
        run.assert_called_once()

    def test_selftest_failure_restores_workspace_files(self):
        engine = self._engine()
        node = {"id": "N16", "logs": []}
        out = {"test_stage": "stage", "test_files": ["tests/test_m3.py"]}
        target = os.path.join(self.root, "tests", "test_m3.py")

        def fake_execute(workspace, stage, node_, task, timeout=None):
            # 模拟 execute_test_unit 先把测试拷进工作区、随后执行失败
            with open(target, "w", encoding="utf-8") as handle:
                handle.write("generated broken test")
            return {"ok": False, "status": "FAILED_TEST",
                    "error": {"code": "FAILED_TEST", "reason": "boom"},
                    "output": {"passed": 0, "total": 1}}

        with mock.patch.object(test_unit, "execute_test_unit",
                               side_effect=fake_execute):
            result = engine._selftest_tests(node, out)
        self.assertFalse(result["ok"])
        self.assertFalse(node["selftest"]["ok"])
        with open(target, encoding="utf-8") as handle:
            self.assertIn("test_old", handle.read())

    def test_auto_approve_setting_defaults_and_switch(self):
        import server
        engine = self._engine()
        with mock.patch.object(server, "SETTINGS") as settings:
            settings.data = {}
            self.assertTrue(engine._auto_approve_setting())
            settings.data = {"test_auto_approve": False}
            self.assertFalse(engine._auto_approve_setting())

    def test_review_auto_approve_returns_fail_before_limit(self):
        import server
        engine = self._engine()
        engine.run.update({"review_policy": "off", "elapsed": 0,
                           "nodes": {}, "events": [], "seq": 0})
        node = {"id": "R1", "kind": "review", "ai_review": True,
                "status": "WAITING_REVIEW", "logs": [],
                "ai_report": {"verdict": "fail", "score": 20}}
        engine.run["nodes"]["R1"] = node
        engine._default_return_target = lambda n: "N1"
        calls = []
        engine.return_review = lambda node_id, target, reason, by: (
            calls.append(("return", target, by)) or (True, "ok"))
        engine.approve_review = lambda node_id, comment, by: (
            calls.append(("approve", comment, by)) or (True, "ok"))
        with mock.patch.object(server, "SETTINGS") as settings:
            settings.data = {"review_auto_approve": True,
                             "review_auto_max_rounds": 1,
                             "review_auto_min_score": 70,
                             "review_auto_accept_unresolved": False}
            self.assertTrue(engine._auto_resolve_review(node))
        self.assertEqual([("return", "N1", "自动审核")], calls)
        self.assertEqual(1, node["auto_review_rounds"])

    def test_review_warn_with_high_finding_is_returned_not_auto_approved(self):
        import server
        engine = self._engine()
        engine.run.update({"review_policy": "off", "elapsed": 0,
                           "nodes": {}, "events": [], "seq": 0})
        node = {"id": "R3", "kind": "review", "ai_review": True,
                "status": "WAITING_REVIEW", "logs": [],
                "ai_report": {"verdict": "warn", "score": 85,
                              "findings": [{"severity": "high",
                                            "file": "src/api/m6.py",
                                            "title": "return shape mismatch"}]},
                "auto_review_rounds": 0}
        engine.run["nodes"]["R3"] = node
        engine._default_return_target = lambda n: "N40"
        calls = []
        engine.return_review = lambda node_id, target, reason, by: (
            calls.append(("return", target, by)) or (True, "ok"))
        engine.approve_review = lambda *a, **k: self.fail("high 问题不应自动放行")
        with mock.patch.object(server, "SETTINGS") as settings:
            settings.data = {"review_auto_approve": True,
                             "review_auto_max_rounds": 1,
                             "review_auto_min_score": 70,
                             "review_auto_accept_unresolved": False}
            self.assertTrue(engine._auto_resolve_review(node))
        self.assertEqual([("return", "N40", "自动审核")], calls)

    def test_review_auto_resolve_accepts_unresolved_with_risk(self):
        import server
        engine = self._engine()
        engine.run.update({"review_policy": "auto", "elapsed": 0,
                           "nodes": {}, "events": [], "seq": 0})
        node = {"id": "R2", "kind": "review", "ai_review": True,
                "status": "WAITING_REVIEW", "logs": [],
                "ai_report": {"verdict": "fail", "score": 20},
                "auto_review_rounds": 0}
        engine.run["nodes"]["R2"] = node
        engine._default_return_target = lambda n: "N1"
        calls = []
        engine.approve_review = lambda node_id, comment, by: (
            calls.append((comment, by)) or (True, "ok"))
        with mock.patch.object(server, "SETTINGS") as settings:
            settings.data = {"review_auto_approve": True,
                             "review_auto_max_rounds": 0,
                             "review_auto_accept_unresolved": True}
            self.assertTrue(engine._auto_resolve_review(node))
        self.assertTrue(node["auto_review_risk_accepted"])
        self.assertIn("风险放行", calls[0][0])
        self.assertEqual("自动审核（风险放行）", calls[0][1])

    def test_review_fail_with_blocking_finding_is_not_risk_accepted(self):
        import server
        engine = self._engine()
        engine.run.update({"review_policy": "auto", "elapsed": 0,
                           "nodes": {}, "events": [], "seq": 0})
        node = {"id": "R4", "kind": "review", "ai_review": True,
                "status": "WAITING_REVIEW", "logs": [],
                "ai_report": {"verdict": "fail", "score": 40,
                              "findings": [{"severity": "high",
                                            "file": "src/m5/service.py",
                                            "title": "签到窗口校验缺少下界"}]},
                "auto_review_rounds": 0}
        engine.run["nodes"]["R4"] = node
        engine._default_return_target = lambda n: "N1"
        engine.approve_review = lambda *a, **k: self.fail("high 问题不应风险放行")
        engine.return_review = lambda *a, **k: self.fail("达到上限后不应继续退回")
        with mock.patch.object(server, "SETTINGS") as settings:
            settings.data = {"review_auto_approve": True,
                             "review_auto_max_rounds": 0,
                             "review_auto_min_score": 70,
                             "review_auto_accept_unresolved": True}
            self.assertFalse(engine._auto_resolve_review(node))
        self.assertFalse(node.get("auto_review_risk_accepted"))

    def test_review_per_feature_does_not_auto_return_fail(self):
        import server
        engine = self._engine()
        engine.run.update({"review_policy": "per_feature", "elapsed": 0,
                           "nodes": {}, "events": [], "seq": 0})
        node = {"id": "R3", "kind": "review", "ai_review": True,
                "status": "WAITING_REVIEW", "logs": [],
                "ai_report": {"verdict": "fail", "score": 20}}
        engine.approve_review = lambda *a, **k: self.fail("不应自动放行")
        engine.return_review = lambda *a, **k: self.fail("不应自动退回")
        with mock.patch.object(server, "SETTINGS") as settings:
            settings.data = {"review_auto_approve": True,
                             "review_auto_max_rounds": 2,
                             "review_auto_accept_unresolved": True}
            self.assertFalse(engine._auto_resolve_review(node))


    def test_generation_branch_auto_approves_green_selftest(self):
        import server
        engine = self._engine()
        engine.run = {"workspace": self.root, "elapsed": 1.0, "status": "RUNNING"}
        calls = {}
        engine._store_test_result = lambda n, out: calls.setdefault("stored", out)
        def _succeed(n, msg):
            calls["succeed"] = msg
            return "ok"
        engine._succeed = _succeed
        def _failed(n, r):
            calls["failed"] = r
            return "fail"
        engine._handle_test_failure = _failed
        engine._emit = lambda *args, **kwargs: None
        node = {"id": "N16", "kind": "verification", "logs": [], "attempts": [{}],
                "test_phase": "generate", "out_schema": None}
        result = server.AgentResult.success({
            "test_stage": "stage", "test_files": ["tests/test_m3.py"],
            "uncovered_acceptance": []})
        fake_ok = {"ok": True,
                   "output": {"passed": 2, "total": 2, "test_stage": "stage"},
                   "error": None, "report": {"summary": {"passed": 2}}}
        def _fake_selftest(n, out):
            n["selftest"] = {"ok": True, "passed": 2, "total": 2, "error_code": ""}
            return fake_ok
        engine._selftest_tests = _fake_selftest
        with mock.patch.object(server, "SETTINGS") as settings:
            settings.data = {}
            outcome = engine._apply_agent_result(node, result)
        self.assertEqual("ok", outcome)
        self.assertEqual("auto", node["test_review"]["status"])
        self.assertEqual("success", node["attempts"][-1]["result"])
        self.assertEqual(2, node["selftest"]["passed"])
        self.assertIn("succeed", calls)
        self.assertNotIn("failed", calls)

    def test_generation_branch_selftest_red_goes_to_rewrite(self):
        import server
        engine = self._engine()
        engine.run = {"workspace": self.root, "elapsed": 1.0, "status": "RUNNING"}
        calls = {}
        engine._store_test_result = lambda n, out: None
        engine._succeed = lambda n, msg: "ok"
        def _failed(n, r):
            calls["failed"] = r
            return "fail"
        engine._handle_test_failure = _failed
        engine._emit = lambda *args, **kwargs: None
        node = {"id": "N16", "kind": "verification", "logs": [], "attempts": [{}],
                "test_phase": "generate", "out_schema": None}
        result = server.AgentResult.success({
            "test_stage": "stage", "test_files": ["tests/test_m3.py"],
            "uncovered_acceptance": []})
        fake_fail = {"ok": False,
                     "output": {"passed": 0, "total": 1},
                     "error": {"code": "FAILED_TEST", "reason": "boom"},
                     "report": {"summary": {"passed": 0}}}
        engine._selftest_tests = lambda n, out: fake_fail
        with mock.patch.object(server, "SETTINGS") as settings:
            settings.data = {}
            outcome = engine._apply_agent_result(node, result)
        self.assertEqual("fail", outcome)
        self.assertIn("failed", calls)
        self.assertEqual("FAILED_TEST", calls["failed"].error["code"])


class TestReviewDegradation(unittest.TestCase):
    """方案 B：评审节点在上游未全部成功时降级运行，给出 runtime_verified=false。"""

    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="autflow_review_degrade_")
        self.addCleanup(shutil.rmtree, self.root, True)
        os.makedirs(os.path.join(self.root, "src", "modules"), exist_ok=True)

    def _engine(self, nodes, policy="on"):
        import server
        engine = server.Engine.__new__(server.Engine)
        engine.run = {"workspace": self.root, "elapsed": 1.0, "nodes": nodes,
                      "tasks": [], "ai_review_policy": policy}
        engine._agent_log = lambda node_id, message: None
        engine._emit = lambda *args, **kwargs: None
        engine._ai_review_enabled = lambda n: True
        return engine

    def _node(self, nid, status, deps=None, kind="agent"):
        return {"id": nid, "status": status, "deps": deps or [], "kind": kind,
                "logs": [], "deps_status": None}

    def test_degraded_ready_only_for_review_nodes_with_settled_failed_deps(self):
        ok_dep = self._node("N1", "SUCCESS")
        bad_dep = self._node("N2", "FAILED")
        engine = self._engine({"N1": ok_dep, "N2": bad_dep})
        review = {"id": "N3", "kind": "review", "deps": ["N2"]}
        self.assertTrue(engine._degraded_review_ready(review, [bad_dep]))
        # 依赖还在跑时不能降级
        self.assertFalse(engine._degraded_review_ready(
            review, [self._node("N2", "RUNNING")]))
        # 依赖全成功时走正常路径
        self.assertFalse(engine._degraded_review_ready(review, [ok_dep]))
        # 非评审节点不放宽
        impl = {"id": "N4", "kind": "implementation", "deps": ["N2"]}
        self.assertFalse(engine._degraded_review_ready(impl, [bad_dep]))
        # 显式关闭时不降级
        off = {"id": "N3", "kind": "review", "deps": ["N2"], "degraded_review": False}
        self.assertFalse(engine._degraded_review_ready(off, [bad_dep]))

    def test_compute_ready_marks_review_ready_and_impl_blocked(self):
        nodes = {
            "N2": self._node("N2", "FAILED"),
            "N3": dict(self._node("N3", "PENDING", ["N2"]), kind="review"),
            "N4": dict(self._node("N4", "PENDING", ["N2"]), kind="implementation"),
        }
        engine = self._engine(nodes)
        engine._branch_excluded = lambda n: False
        engine._set_status = lambda n, status, msg=None: n.update(
            status=status, message=msg or "")
        engine._compute_ready()
        self.assertEqual("READY", nodes["N3"]["status"])
        self.assertTrue(nodes["N3"]["degraded_review"])
        self.assertFalse(nodes["N3"]["runtime_verified"])
        self.assertEqual("BLOCKED", nodes["N4"]["status"])

    def test_frozen_test_waits_for_same_module_testgen_regeneration(self):
        impl = self._node("N19", "SUCCESS")
        testgen = self._node("N18", "READY")
        testgen["kind"] = "verification"
        test = self._node("N20", "PENDING", ["N19"])
        test["kind"] = "verification"
        tasks = {
            "N18": {"testgen_only": True, "module_id": "M3", "test_frozen": True},
            "N19": {},
            "N20": {"test_frozen": True, "module_id": "M3"},
        }
        nodes = {"N18": testgen, "N19": impl, "N20": test}
        engine = self._engine(nodes)
        engine._branch_excluded = lambda n: False
        engine._set_status = lambda n, status, msg=None: n.update(
            status=status, message=msg or "")
        engine._task_of = lambda n: tasks.get(n["id"], {})
        engine._compute_ready()
        self.assertEqual("PENDING", test["status"])
        testgen["status"] = "SUCCESS"
        engine._compute_ready()
        self.assertEqual("READY", test["status"])

    def test_ai_review_without_code_still_returns_degraded_report(self):
        import server
        nodes = {"N2": self._node("N2", "FAILED")}
        engine = self._engine(nodes)
        engine._collect_review_scope = lambda n: {
            "files": [], "review_nodes": [], "missing": [],
            "acceptance": [{"text": "AC-1：可提交", "node_id": "N7"}]}
        engine._task_of = lambda n: {"acceptance": ["AC-1：可提交"]}
        node = {"id": "N3", "kind": "review", "name": "代码评审",
                "deps": ["N2"], "out_schema": "review-v1"}
        result = engine._run_ai_review({"node": node})
        self.assertTrue(result.ok)
        out = result.output or {}
        self.assertTrue(out.get("degraded"))
        self.assertFalse(out.get("runtime_verified"))
        self.assertEqual("warn", out.get("verdict"))
        self.assertTrue(any("运行时未验证" in x for x in out.get("blocking") or []))

    def test_ai_review_with_code_caps_pass_to_warn_when_degraded(self):
        import server
        nodes = {"N2": self._node("N2", "FAILED")}
        engine = self._engine(nodes)
        engine._collect_review_scope = lambda n: {
            "files": [{"path": "src/modules/m1.js",
                       "code": "export const a = 1;\n"}],
            "review_nodes": [], "missing": [], "acceptance": []}
        engine._task_of = lambda n: {}
        node = {"id": "N3", "kind": "review", "name": "代码评审",
                "deps": ["N2"], "out_schema": "review-v1", "ai": None}
        with mock.patch.object(server, "SETTINGS") as settings:
            settings.public.return_value = {"active": False, "any_active": False}
            settings.data = {"max_tokens": 4000}
            result = engine._run_ai_review({"node": node, "ai_id": None})
        self.assertTrue(result.ok)
        out = result.output or {}
        self.assertTrue(out.get("degraded"))
        self.assertEqual("warn", out.get("verdict"))
        self.assertFalse(out.get("runtime_verified"))
        self.assertTrue(any("运行时未验证" in x for x in out.get("blocking") or []))

    def test_tool_review_without_report_degrades_instead_of_failing(self):
        import server
        nodes = {"N2": self._node("N2", "FAILED")}
        engine = self._engine(nodes)
        engine._task_of = lambda n: {"acceptance": ["AC-2：可读"]}
        node = {"id": "N3", "kind": "review", "name": "代码评审",
                "deps": ["N2"], "out_schema": "verify-v1"}
        result = engine._run_tool_agent(
            {"node": node, "workspace": self.root, "task": {},
             "ai_id": None, "deps": ["N2"]})
        self.assertTrue(result.ok)
        out = result.output or {}
        self.assertTrue(out.get("degraded"))
        self.assertFalse(out.get("runtime_verified"))
        self.assertFalse(out.get("merged"))

    def test_review_findings_split_by_task_owned_files(self):
        engine = self._engine({})
        engine._task_of = lambda node: {
            "files": ["src/api/m6.py"] if node["id"] == "N40"
            else ["src/m6/models.py"]}
        review = {"ai_report": {"findings": [
            {"severity": "critical", "file": "src/m6/models.py", "line": 345,
             "title": "parse crash", "detail": "malformed json raises",
             "suggestion": "catch parse errors"},
            {"severity": "critical", "file": "src/api/m6.py", "line": 88,
             "title": "return shape mismatch", "detail": "status vs status_code",
             "suggestion": "use design shape"},
            {"severity": "critical", "file": "start.sh",
             "title": "missing startup script"},
        ]}}
        models = engine._review_task_rework_note(
            review, {"id": "N39", "kind": "implementation", "files": []})
        api = engine._review_task_rework_note(
            review, {"id": "N40", "kind": "implementation", "files": []})
        self.assertIn("models.py", models)
        self.assertIn("parse crash", models)
        self.assertNotIn("api/m6.py", models)
        self.assertNotIn("start.sh", models)
        self.assertIn("api/m6.py", api)
        self.assertNotIn("start.sh", api)
        self.assertEqual("", engine._review_task_rework_note(
            review, {"id": "N41", "kind": "verification", "files": []}))


class CodeStepGuardRegressionTest(unittest.TestCase):
    """编码子步骤：空壳产物拦截、JSON 目标不被切碎、同任务文件不被写保护误伤。"""

    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="autflow-code-guard-")
        self.workspace = Workspace(os.path.join(self.root, "workspace")).ensure()

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def test_code_artifact_error_flags_stubs(self):
        import tool_agent
        self.assertIn("为空", tool_agent.code_artifact_error("src/a.py", ""))
        self.assertIn("语法错误",
                      tool_agent.code_artifact_error("src/a.py", "def broken(:\n"))
        self.assertTrue(tool_agent.code_artifact_error(
            "src/a.py", "def add(a, b):\n    pass\n"))
        self.assertTrue(tool_agent.code_artifact_error(
            "src/a.py", "def add(a, b):\n    raise NotImplementedError\n"))
        self.assertIsNone(tool_agent.code_artifact_error(
            "src/a.py", "def add(a, b):\n    return a + b\n"))
        self.assertIsNone(tool_agent.code_artifact_error("src/__init__.py", ""))

    def test_write_tool_rejects_stub_implementation(self):
        agent = ToolAgent(None, {"max_steps": 2}, self.workspace, run_tests=False)
        result = agent._exec_tool("write_file", {
            "path": "src/service.py",
            "content": "class Service:\n    pass\n"})
        self.assertFalse(result["ok"])
        self.assertIn("空壳产物", result["error"])
        self.assertFalse(os.path.exists(
            os.path.join(self.workspace.root, "src", "service.py")))

    def test_write_tool_strips_dsml_control_tags_before_writing(self):
        agent = ToolAgent(None, {"max_steps": 2}, self.workspace, run_tests=False)
        result = agent._exec_tool("write_file", {
            "path": "src/clean.py",
            "content": ("def value():\n    return 1\n</final>\n"
                        '<parameter name="x">\n')})
        self.assertTrue(result["ok"], result.get("error"))
        with open(os.path.join(self.workspace.root, "src", "clean.py"),
                  encoding="utf-8") as stream:
            written = stream.read()
        self.assertNotIn("</final>", written)
        self.assertNotIn("<parameter", written)
        self.assertIn("return 1", written)

    def test_generated_code_cleaner_strips_dsml_control_tags_per_line(self):
        import server
        text = ('def value():\n    return 1\n</final>\n'
                '<parameter name="x">\n    return 2\n')
        cleaned = server._strip_dsml_control_tags(text)
        self.assertNotIn("</final>", cleaned)
        self.assertNotIn("<parameter", cleaned)
        self.assertIn("return 1", cleaned)
        self.assertIn("return 2", cleaned)

    def test_missing_targets_treats_stub_as_missing(self):
        self.workspace.write("src/service.py", "class Service:\n    pass\n")
        agent = ToolAgent(None, {"max_steps": 2}, self.workspace, run_tests=False)
        self.assertEqual(agent._missing_targets(["src/service.py"]),
                         ["src/service.py"])
        self.workspace.write("src/service.py", "def add(a, b):\n    return a + b\n")
        self.assertEqual(agent._missing_targets(["src/service.py"]), [])

    def test_clauses_keep_json_examples_together(self):
        import server
        clauses = server._clauses(
            '输出 {"result": "ok", "count": 2}，并返回 200，正常退出')
        self.assertTrue(any('"result": "ok", "count": 2' in c for c in clauses))

    def test_coding_step_task_keeps_sibling_files(self):
        import server
        task = {"id": "T1", "files": ["src/a.py", "src/b.py"], "what": "实现模块"}
        step = {"title": "实现 A", "file": "src/a.py", "how": "写 A"}
        narrowed, step_file = server.ENGINE._coding_step_task(task, step, 0, 2)
        self.assertEqual(step_file, "src/a.py")
        self.assertEqual(narrowed["step_target"], "src/a.py")
        self.assertEqual(narrowed["files"], ["src/a.py", "src/b.py"])
        self.assertIn("src/b.py", narrowed["how"])

    def test_verify_step_artifacts_rejects_stub(self):
        import server
        self.workspace.write("src/service.py", "class Service:\n    pass\n")
        error = server.ENGINE._verify_step_artifacts(
            self.workspace, ["src/service.py"])
        self.assertIn("src/service.py", error)
        self.workspace.write("src/service.py", "def add(a, b):\n    return a + b\n")
        self.assertEqual(server.ENGINE._verify_step_artifacts(
            self.workspace, ["src/service.py"]), "")

    def test_static_gate_failure_feeds_reason_into_next_retry(self):
        import server
        self.workspace.write("src/m3/models.py", "def to_storage():\n    return 1\n")
        self.workspace.write(
            "src/m3/service.py",
            "from src.m3.models import missing_helper\n\n"
            "def query():\n    return missing_helper()\n")
        engine = server.Engine.__new__(server.Engine)
        engine.run = {"workspace": self.workspace.root, "elapsed": 1.0,
                      "status": "RUNNING", "nodes": {}}
        engine._agent_log = lambda *_args: None
        engine._emit = lambda *_args, **_kwargs: None
        calls = []
        engine._fail = lambda n, error, output=None: calls.append((n, error)) or "failed"
        node = {
            "id": "N15", "role": "coder", "kind": "implementation",
            "out_schema": "code-result-v1", "logs": [], "attempts": [{}],
            "retry_count": 0, "max_retries": 2, "rework_context": "",
        }
        result = server.AgentResult.success({
            "files": ["src/m3/models.py", "src/m3/service.py"], "loc": 4,
            "summary": "完成", "sha256": "x", "steps": 1,
        })
        outcome = engine._apply_agent_result(node, result)
        self.assertEqual(outcome, "failed")
        self.assertEqual(calls[0][1]["code"], "E-FORMAT")
        self.assertIn("missing_helper", node["rework_context"])


class PublicApiPreservationTest(unittest.TestCase):
    """返工重写源码时不得删除仍被其它模块引用的公开函数/类/常量。"""

    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="autflow-api-guard-")
        self.workspace = Workspace(os.path.join(self.root, "workspace")).ensure()

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def test_rejects_removing_symbol_referenced_by_sibling_module(self):
        self.workspace.write(
            "src/m3/models.py",
            "def create_booking(p):\n    return p\n\n"
            "class NotFoundError(Exception):\n    pass\n")
        self.workspace.write(
            "src/m3/service.py",
            "from src.m3.models import create_booking, NotFoundError\n\n"
            "def run(p):\n    return create_booking(p)\n")
        agent = ToolAgent(None, {"max_steps": 2}, self.workspace, run_tests=False)
        rejected = agent._exec_tool("write_file", {
            "path": "src/m3/models.py",
            "content": "def renamed(p):\n    return p\n",
        })
        self.assertFalse(rejected["ok"])
        self.assertIn("拒绝删除仍被引用的公开接口", rejected["error"])
        self.assertIn("create_booking", rejected["error"])
        self.assertIn("create_booking",
                      self.workspace.read("src/m3/models.py")["content"])

    def test_allows_rewrite_that_keeps_public_symbols(self):
        self.workspace.write("src/m3/models.py",
                             "def create_booking(p):\n    return p\n")
        self.workspace.write(
            "src/m3/service.py",
            "from src.m3.models import create_booking\n\n"
            "def run(p):\n    return create_booking(p)\n")
        agent = ToolAgent(None, {"max_steps": 2}, self.workspace, run_tests=False)
        accepted = agent._exec_tool("write_file", {
            "path": "src/m3/models.py",
            "content": "def create_booking(p):\n    return dict(p or {})\n",
        })
        self.assertTrue(accepted["ok"], accepted.get("error"))

    def test_ignores_symbols_only_referenced_in_hidden_staging(self):
        self.workspace.write(
            "src/m3/models.py",
            "def create_booking(p):\n    return p\n\n"
            "def old_symbol(p):\n    return p\n")
        self.workspace.write(
            "src/m3/service.py",
            "from src.m3.models import create_booking\n\n"
            "def run(p):\n    return create_booking(p)\n")
        self.workspace.write(
            ".autflow/test_staging/N12/attempt-1/src/api/m3.py",
            "from src.m3.models import old_symbol\n")
        agent = ToolAgent(None, {"max_steps": 2}, self.workspace, run_tests=False)
        accepted = agent._exec_tool("write_file", {
            "path": "src/m3/models.py",
            "content": "def create_booking(p):\n    return dict(p or {})\n",
        })
        self.assertTrue(accepted["ok"], accepted.get("error"))


class EditFileToolTest(unittest.TestCase):
    """edit_file：局部替换用于避免大文件整段重写被输出上限截断。"""

    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="autflow-edit-file-")
        self.workspace = Workspace(os.path.join(self.root, "workspace")).ensure()

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def test_edit_file_replaces_once_and_keeps_other_content(self):
        self.workspace.write(
            "src/service.py",
            "def add(a, b):\n    return a + b\n\n"
            "def sub(a, b):\n    return a - b\n")
        agent = ToolAgent(None, {"max_steps": 2}, self.workspace,
                          allowed_files=["src/service.py"], run_tests=False)
        result = agent._exec_tool("edit_file", {
            "path": "src/service.py",
            "old_text": "    return a + b\n",
            "new_text": "    return int(a) + int(b)\n",
        })
        self.assertTrue(result["ok"], result.get("error"))
        content = self.workspace.read("src/service.py")["content"]
        self.assertIn("return int(a) + int(b)", content)
        self.assertIn("def sub(a, b):", content)

    def test_edit_file_rejects_ambiguous_or_missing_old_text(self):
        self.workspace.write(
            "src/service.py",
            "def add(a, b):\n    return a + b\n\n"
            "def sub(a, b):\n    return a + b\n")
        agent = ToolAgent(None, {"max_steps": 2}, self.workspace, run_tests=False)
        ambiguous = agent._exec_tool("edit_file", {
            "path": "src/service.py",
            "old_text": "return a + b",
            "new_text": "return a - b",
        })
        self.assertFalse(ambiguous["ok"])
        self.assertIn("出现 2 次", ambiguous["error"])
        missing = agent._exec_tool("edit_file", {
            "path": "src/service.py",
            "old_text": "return a * b",
            "new_text": "return a - b",
        })
        self.assertFalse(missing["ok"])
        self.assertIn("未找到 old_text", missing["error"])
        self.assertEqual(
            self.workspace.read("src/service.py")["content"],
            "def add(a, b):\n    return a + b\n\n"
            "def sub(a, b):\n    return a + b\n")

    def test_edit_file_respects_allowed_files(self):
        self.workspace.write("src/other.py", "def x():\n    return 1\n")
        agent = ToolAgent(None, {"max_steps": 2}, self.workspace,
                          allowed_files=["src/service.py"], run_tests=False)
        rejected = agent._exec_tool("edit_file", {
            "path": "src/other.py",
            "old_text": "return 1",
            "new_text": "return 2",
        })
        self.assertFalse(rejected["ok"])
        self.assertIn("只能写入声明的目标文件", rejected["error"])
        self.assertIn("return 1",
                      self.workspace.read("src/other.py")["content"])

    def test_rework_first_turn_does_not_force_whole_file_write(self):
        self.workspace.write(
            "src/service.py", "def add(a, b):\n    return a + b\n")
        task = {"id": "T1", "files": ["src/service.py"], "title": "实现服务",
                "what": "提供加法", "how": ""}
        node = {"id": "N1", "name": "实现服务", "kind": "implementation",
                "out_schema": "code-result-v1"}
        seen = []

        class FakeClient:
            def __init__(self):
                self.replies = [
                    {"content": "", "tool_calls": [{
                        "id": "e1", "name": "edit_file",
                        "arguments": {
                            "path": "src/service.py",
                            "old_text": "return a + b",
                            "new_text": "return int(a) + int(b)",
                        }}]},
                    {"content": "", "tool_calls": [{
                        "id": "f1", "name": "finish",
                        "arguments": {"summary": "修正返回类型",
                                      "files": ["src/service.py"]}}]},
                ]

            def chat(self, messages, tools=None, timeout=60, ai_id=None,
                     tool_choice=None, max_tokens=None):
                seen.append(tool_choice)
                reply = self.replies.pop(0) if len(self.replies) > 1 else self.replies[0]
                return dict(reply, usage={"in": 1, "out": 1})

        result = ToolAgent(
            FakeClient(), {"max_steps": 4}, self.workspace, run_tests=False
        ).run(node, {"task": task, "attempt": 2,
                     "rework_context": "上一轮加法返回了字符串"})
        self.assertTrue(result["ok"], result.get("error"))
        self.assertIsNone(seen[0])
        self.assertIn("return int(a) + int(b)",
                      self.workspace.read("src/service.py")["content"])


class PrematureFinishRefusalTest(unittest.TestCase):
    """返工还没改目标文件就 finish 时，拒绝结果要回给模型继续工作。"""

    def test_finish_is_refused_until_a_target_changes(self):
        root = tempfile.mkdtemp(prefix="autflow-finish-")
        workspace = Workspace(os.path.join(root, "workspace")).ensure()
        try:
            workspace.write("src/a.py", "def add(a, b):\n    return a - b\n")
            seen_messages = []
            usage = {"in": 1, "out": 1}
            responses = [
                {"content": "", "usage": usage,
                 "tool_calls": [{"id": "f0", "name": "finish",
                                 "arguments": {"summary": "已修复", "files": []}}]},
                {"content": "", "usage": usage,
                 "tool_calls": [{"id": "w1", "name": "edit_file",
                                 "arguments": {"path": "src/a.py",
                                               "old_text": "return a - b",
                                               "new_text": "return a + b"}}]},
                {"content": "", "usage": usage,
                 "tool_calls": [{"id": "f1", "name": "finish",
                                 "arguments": {"summary": "已修复", "files": ["src/a.py"]}}]},
            ]

            class FakeClient:
                def chat(self, messages, tools=None, timeout=60, ai_id=None,
                         tool_choice=None, max_tokens=None, **kwargs):
                    seen_messages.append(list(messages))
                    return responses[len(seen_messages) - 1]

            node = {"id": "N1", "name": "实现", "kind": "implementation",
                    "out_schema": "code-result-v1"}
            task = {"id": "T1", "files": ["src/a.py"], "title": "修复加法",
                    "what": "修好", "how": ""}
            result = ToolAgent(
                FakeClient(), {"max_steps": 5}, workspace, run_tests=False
            ).run(node, {"task": task, "attempt": 2, "rework_context": "加法结果不对"})
            self.assertTrue(result["ok"], result.get("error"))
            self.assertEqual(len(seen_messages), 3)
            first_tool_result = seen_messages[1][-1]["content"]
            self.assertIn("尚未修改任何任务目标文件，不能调用 finish", first_tool_result)
            self.assertIn("return a + b", workspace.read("src/a.py")["content"])
        finally:
            shutil.rmtree(root, ignore_errors=True)


class ReadOnlyLoopGuardTest(unittest.TestCase):
    """连续只读不写不能在 14 步里空转；要强制写并保留可诊断摘要。"""

    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="autflow-readonly-")
        self.workspace = Workspace(os.path.join(self.root, "workspace")).ensure()
        self.workspace.write(
            "notes.py", "def hello():\n    return 'hi'\n")
        self.node = {
            "id": "N9", "name": "启动与首页实现", "kind": "implementation",
            "out_schema": "code-result-v1",
        }
        self.task = {
            "id": "T5", "files": ["notes.py"], "title": "启动与首页",
            "what": "补上首页路由", "how": "",
        }

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def test_read_only_loop_forces_edit_and_stops_early_with_trace(self):
        class FakeClient:
            def __init__(self):
                self.calls = 0
                self.tool_choices = []

            def chat(self, messages, tools=None, timeout=60, ai_id=None,
                     tool_choice=None, max_tokens=None):
                self.calls += 1
                self.tool_choices.append(tool_choice)
                return {
                    "content": "",
                    "tool_calls": [{
                        "id": "read-%d" % self.calls,
                        "name": "read_file",
                        "arguments": {"path": "notes.py"},
                    }],
                    "usage": {"in": 1, "out": 1},
                }

        client = FakeClient()
        result = ToolAgent(
            client, {"max_steps": 14, "model": "fake"},
            self.workspace, run_tests=False,
        ).run(self.node, {"task": self.task, "must_modify": True, "attempt": 1})

        self.assertFalse(result["ok"])
        self.assertEqual(result["error"]["code"], "E-NOWRITE")
        self.assertEqual(client.calls, 4)
        self.assertEqual(client.tool_choices[2], {
            "type": "function",
            "function": {"name": "edit_file"},
        })
        trace = result["output"]["tool_trace"]
        self.assertEqual(len(trace), 4)
        self.assertEqual(trace[0]["tool"], "read_file")
        self.assertEqual(trace[0]["arguments"], {"path": "notes.py"})
        self.assertIn("read_file", result["output"]["tool_trace_summary"])
        self.assertIn("没有修改任何任务目标文件", result["error"]["reason"])

    def test_forced_edit_breaks_read_loop_and_reaches_finish(self):
        class FakeClient:
            def __init__(self):
                self.calls = 0
                self.tool_choices = []

            def chat(self, messages, tools=None, timeout=60, ai_id=None,
                     tool_choice=None, max_tokens=None):
                self.calls += 1
                self.tool_choices.append(tool_choice)
                if self.calls <= 2:
                    tool = {
                        "id": "read-%d" % self.calls, "name": "read_file",
                        "arguments": {"path": "notes.py"},
                    }
                elif self.calls == 3:
                    tool = {
                        "id": "edit-1", "name": "edit_file",
                        "arguments": {
                            "path": "notes.py",
                            "old_text": "return 'hi'",
                            "new_text": "return 'hello'",
                        },
                    }
                else:
                    tool = {
                        "id": "finish-1", "name": "finish",
                        "arguments": {"summary": "补上首页路由",
                                      "files": ["notes.py"]},
                    }
                return {
                    "content": "",
                    "tool_calls": [tool],
                    "usage": {"in": 1, "out": 1},
                }

        client = FakeClient()
        result = ToolAgent(
            client, {"max_steps": 6, "model": "fake"},
            self.workspace, run_tests=False,
        ).run(self.node, {"task": self.task, "must_modify": True, "attempt": 1})

        self.assertTrue(result["ok"], result.get("error"))
        self.assertEqual(client.calls, 4)
        self.assertEqual(client.tool_choices[2], {
            "type": "function",
            "function": {"name": "edit_file"},
        })
        self.assertIn("return 'hello'",
                      self.workspace.read("notes.py")["content"])
        self.assertEqual(
            [item["tool"] for item in result["output"]["tool_trace"]],
            ["read_file", "read_file", "edit_file", "finish"])

    def test_no_write_prompt_skips_test_reading_and_fills_target_placeholder(self):
        agent = ToolAgent(
            None, {"max_steps": 2, "model": "fake"},
            self.workspace, run_tests=False,
        )
        prompt = agent._user_prompt(self.node, {
            "task": self.task,
            "rework_context": "当前子步骤没有写入或修改目标文件，不能报告完成",
            "rework": {"round": 2, "note": "目标文件是【填绝对路径】。"},
        })
        self.assertIn("目标文件是notes.py", prompt)
        self.assertIn("禁止再读取测试", prompt)
        self.assertNotIn("先检查失败用例", prompt)


class NowriteErrorClassificationTest(unittest.TestCase):
    def test_nowrite_is_retryable_agent_error(self):
        import server
        error = server.make_error("E-NOWRITE", "模型只读未写")
        self.assertEqual(error["category"], "agent")
        self.assertEqual(error["label"], "未产生有效写入")
        self.assertTrue(error["retryable"])


class ToolCallThinkingTest(unittest.TestCase):
    """工具编码阶段对思考型模型关闭思考，避免推理 token 挤占输出预算。"""

    def test_disables_thinking_when_client_supports_it(self):
        root = tempfile.mkdtemp(prefix="autflow-thinking-")
        workspace = Workspace(os.path.join(root, "workspace")).ensure()
        try:
            seen = []

            class FakeClient:
                def chat(self, messages, tools=None, timeout=60, ai_id=None,
                         tool_choice=None, max_tokens=None, thinking=None,
                         temperature=None):
                    seen.append(thinking)
                    if len(seen) == 1:
                        return {
                            "content": "",
                            "tool_calls": [{
                                "id": "w1", "name": "write_file",
                                "arguments": {
                                    "path": "src/a.py",
                                    "content": "def add(a, b):\n    return a + b\n",
                                }}],
                            "usage": {"in": 1, "out": 1},
                        }
                    return {
                        "content": "",
                        "tool_calls": [{
                            "id": "f1", "name": "finish",
                            "arguments": {"summary": "完成", "files": ["src/a.py"]}}],
                        "usage": {"in": 1, "out": 1},
                    }

            node = {"id": "N1", "name": "实现", "kind": "implementation",
                    "out_schema": "code-result-v1"}
            task = {"id": "T1", "files": ["src/a.py"], "title": "实现",
                    "what": "加", "how": ""}
            result = ToolAgent(
                FakeClient(), {"max_steps": 4}, workspace, run_tests=False
            ).run(node, {"task": task, "attempt": 1})
            self.assertTrue(result["ok"], result.get("error"))
            self.assertEqual(seen[0], False)
        finally:
            shutil.rmtree(root, ignore_errors=True)


class CapabilityNegationTest(unittest.TestCase):
    """被否定的能力词不能生成对应实现步骤（如“不需要登录”）。"""

    def test_negated_capability_is_not_matched(self):
        import server
        self.assertIsNone(server._cap_of("不需要登录", "本地启动与直接访问"))
        self.assertIsNone(server._cap_of("无需认证", "安全"))
        self.assertTrue(server._is_constraint_clause("不需要登录"))
        self.assertTrue(server._is_constraint_clause("无需登录"))
        self.assertIsNotNone(server._cap_of("支持登录", "账号"))

    def test_negated_login_does_not_create_login_step(self):
        import server
        module = {"id": "M1", "name": "任务管理",
                  "goal": "在本机执行启动命令后打开看板，不需要登录。",
                  "priority": "P0"}
        steps = server._impl_steps(
            module, "后端", ["打开看板"],
            has_data=False, has_api=False,
            profile={"project_type": "python_service"})
        symbols = [s for st in steps for s in (st.get("symbols") or [])]
        self.assertFalse(any("login()" in s for s in symbols))
        self.assertFalse(any(st.get("title") == "不需要登录" for st in steps))


class CommandChainTest(unittest.TestCase):
    """run_command 允许用 ; 串联多条白名单命令，逐条执行遇失败即停；其余连接符仍拒绝。"""

    def test_semicolon_chain_runs_all_and_stops_on_failure(self):
        root = tempfile.mkdtemp(prefix="autflow-chain-")
        ws = Workspace(os.path.join(root, "workspace")).ensure()
        try:
            py = '"%s"' % sys.executable
            res = ws.run('%s -c "print(\'first\')"; %s -c "print(\'second\')"'
                         % (py, py), timeout=30)
            self.assertTrue(res.get("ok"), res)
            self.assertEqual(res.get("chained"), 2)
            self.assertIn("first", res.get("output", ""))
            self.assertIn("second", res.get("output", ""))

            failed = ws.run('%s -c "raise SystemExit(3)"; %s -c "print(\'never\')"'
                            % (py, py), timeout=30)
            self.assertFalse(failed.get("ok"))
            self.assertEqual(failed.get("code"), 3)
            self.assertEqual(failed.get("chained"), 1)
            self.assertNotIn("never", failed.get("output", ""))
        finally:
            shutil.rmtree(root, ignore_errors=True)

    def test_quoted_semicolon_inside_single_command_is_allowed(self):
        root = tempfile.mkdtemp(prefix="autflow-chain-")
        ws = Workspace(os.path.join(root, "workspace")).ensure()
        try:
            py = '"%s"' % sys.executable
            res = ws.run('%s -c "x = 1; print(x + 1)"' % py, timeout=30)
            self.assertTrue(res.get("ok"), res)
            self.assertIn("2", res.get("output", ""))
        finally:
            shutil.rmtree(root, ignore_errors=True)

    def test_other_shell_connectors_are_still_rejected(self):
        root = tempfile.mkdtemp(prefix="autflow-chain-")
        ws = Workspace(os.path.join(root, "workspace")).ensure()
        try:
            with self.assertRaises(ValueError):
                ws.run('python -c "print(1)" && python -c "print(2)"', timeout=10)
        finally:
            shutil.rmtree(root, ignore_errors=True)


class SnapshotLargeWorkspaceTest(unittest.TestCase):
    """工作区文件超过 list() 的 400 条上限时，snapshot 仍须覆盖目标文件。"""

    def test_snapshot_not_truncated_at_400_files(self):
        root = tempfile.mkdtemp(prefix="autflow-snap-")
        ws = Workspace(os.path.join(root, "workspace")).ensure()
        try:
            ws.write("src/late.py", "def f():\n    return 1\n")
            for i in range(401):
                ws.write(".autflow/test_staging/pad/file_%04d.txt" % i, "x")
            snap = ws.snapshot()
            self.assertIn("src/late.py", snap)
            ws.write("src/late.py", "def f():\n    return 2\n")
            self.assertNotEqual(snap["src/late.py"]["sha256"],
                                ws.snapshot()["src/late.py"]["sha256"])
        finally:
            shutil.rmtree(root, ignore_errors=True)


class ReworkNoChangeAllowedTest(unittest.TestCase):
    """返工时真实跑通测试后，无需改文件也允许 finish。"""

    def test_rework_finish_allowed_after_passing_test_command(self):
        root = tempfile.mkdtemp(prefix="autflow-rework-")
        workspace = Workspace(os.path.join(root, "workspace")).ensure()
        try:
            workspace.write("src/a.py", "def add(a, b):\n    return a + b\n")
            workspace.write(
                "tests/test_a.py",
                "import unittest\nfrom src.a import add\n\n"
                "class A(unittest.TestCase):\n"
                "    def test_add(self):\n"
                "        self.assertEqual(add(1, 2), 3)\n")
            usage = {"in": 1, "out": 1}
            cmd = '"%s" -m unittest discover -s tests -q' % sys.executable
            responses = [
                {"content": "", "usage": usage,
                 "tool_calls": [{"id": "r1", "name": "run_command",
                                 "arguments": {"command": cmd}}]},
                {"content": "", "usage": usage,
                 "tool_calls": [{"id": "f1", "name": "finish",
                                 "arguments": {"summary": "测试全部通过，原实现已正确，无需修改",
                                               "files": []}}]},
            ]

            class FakeClient:
                def chat(self, messages, tools=None, timeout=60, ai_id=None,
                         tool_choice=None, max_tokens=None, **kwargs):
                    return responses.pop(0)

            node = {"id": "N1", "name": "实现", "kind": "implementation",
                    "out_schema": "code-result-v1"}
            task = {"id": "T1", "files": ["src/a.py"], "title": "修复加法",
                    "what": "修好", "how": ""}
            result = ToolAgent(
                FakeClient(), {"max_steps": 5}, workspace, run_tests=False
            ).run(node, {"task": task, "attempt": 2, "rework_context": "加法结果不对"})
            self.assertTrue(result["ok"], result.get("error"))
        finally:
            shutil.rmtree(root, ignore_errors=True)

    def test_rework_accepts_passing_test_even_if_model_hits_step_limit(self):
        root = tempfile.mkdtemp(prefix="autflow-rework-limit-")
        workspace = Workspace(os.path.join(root, "workspace")).ensure()
        try:
            workspace.write("src/a.py", "def add(a, b):\n    return a + b\n")
            workspace.write(
                "tests/test_a.py",
                "import unittest\nfrom src.a import add\n\n"
                "class A(unittest.TestCase):\n"
                "    def test_add(self):\n"
                "        self.assertEqual(add(1, 2), 3)\n")
            usage = {"in": 1, "out": 1}
            cmd = '"%s" -m unittest discover -s tests -q' % sys.executable

            class FakeClient:
                def __init__(self):
                    self.calls = 0

                def chat(self, messages, tools=None, timeout=60, ai_id=None,
                         tool_choice=None, max_tokens=None, **kwargs):
                    self.calls += 1
                    if self.calls == 1:
                        return {"content": "", "usage": usage,
                                "tool_calls": [{"id": "r1", "name": "run_command",
                                                "arguments": {"command": cmd}}]}
                    return {"content": "", "usage": usage,
                            "tool_calls": [{"id": "x%d" % self.calls, "name": "list_files",
                                            "arguments": {}}]}

            node = {"id": "N1", "name": "实现", "kind": "implementation",
                    "out_schema": "code-result-v1"}
            task = {"id": "T1", "files": ["src/a.py"], "title": "修复加法",
                    "what": "修好", "how": ""}
            result = ToolAgent(
                FakeClient(), {"max_steps": 3}, workspace, run_tests=False
            ).run(node, {"task": task, "attempt": 2, "rework_context": "加法结果不对"})
            self.assertTrue(result["ok"], result.get("error"))
            self.assertIn("返工复测通过", result["output"].get("summary", ""))
        finally:
            shutil.rmtree(root, ignore_errors=True)


class DesignPublicApiGateTest(unittest.TestCase):
    def test_missing_declared_export_is_reported(self):
        root = tempfile.mkdtemp(prefix="autflow-public-api-")
        try:
            os.makedirs(os.path.join(root, "docs"), exist_ok=True)
            os.makedirs(os.path.join(root, "src", "m1"), exist_ok=True)
            with open(os.path.join(root, "docs", "design-m1.md"), "w", encoding="utf-8") as stream:
                stream.write(
                    "# design\n\n```json\n"
                    '{"artifact": "design-v1", "public_api": '
                    '["src.m1.models.Booking", "src.m1.service.reservation_lock"]}\n'
                    "```\n")
            with open(os.path.join(root, "src", "m1", "models.py"), "w", encoding="utf-8") as stream:
                stream.write("class Booking:\n    pass\n")
            service = os.path.join(root, "src", "m1", "service.py")
            with open(service, "w", encoding="utf-8") as stream:
                stream.write("def create_reservation():\n    return {}\n")
            task = {"module_id": "M1", "module": "M1 预约"}
            problems = test_unit.design_public_api_problems(root, task)
            self.assertTrue(any("reservation_lock" in item for item in problems), problems)
            with open(service, "a", encoding="utf-8") as stream:
                stream.write("\nfrom contextlib import contextmanager\n"
                             "@contextmanager\ndef reservation_lock():\n    yield\n")
            self.assertEqual(test_unit.design_public_api_problems(root, task), [])
        finally:
            shutil.rmtree(root, ignore_errors=True)

    def test_public_api_gate_only_checks_current_task_files(self):
        root = tempfile.mkdtemp(prefix="autflow-public-api-scope-")
        try:
            os.makedirs(os.path.join(root, "docs"), exist_ok=True)
            os.makedirs(os.path.join(root, "src", "m1"), exist_ok=True)
            os.makedirs(os.path.join(root, "src", "api"), exist_ok=True)
            with open(os.path.join(root, "docs", "design-m1.md"), "w", encoding="utf-8") as stream:
                stream.write(
                    "# design\n\n```json\n"
                    '{"artifact": "design-v1", "public_api": '
                    '["src.m1.service.create", "src.api.m1.handle_request"]}\n'
                    "```\n")
            with open(os.path.join(root, "src", "m1", "service.py"), "w", encoding="utf-8") as stream:
                stream.write("def create():\n    return {}\n")
            module_task = {"module_id": "M1",
                           "allowed_write": ["src/m1/service.py"]}
            api_task = {"module_id": "M1",
                        "allowed_write": ["src/api/m1.py"]}
            self.assertEqual(
                test_unit.task_public_api_entries(root, module_task),
                ["src.m1.service.create"])
            self.assertEqual(test_unit.design_public_api_problems(root, module_task), [])
            problems = test_unit.design_public_api_problems(root, api_task)
            self.assertTrue(any("src.api.m1.handle_request" in item for item in problems), problems)
        finally:
            shutil.rmtree(root, ignore_errors=True)

    def test_public_api_prompt_keeps_full_signatures_and_bare_names(self):
        root = tempfile.mkdtemp(prefix="autflow-public-api-prompt-")
        try:
            os.makedirs(os.path.join(root, "docs"), exist_ok=True)
            with open(os.path.join(root, "docs", "design-m1.md"), "w", encoding="utf-8") as stream:
                stream.write(
                    "# design\n\n```json\n"
                    '{"artifact": "design-v1", "public_api": ['
                    '"src.m1.models.Student", '
                    '"src.m1.service.handle(method: str, path: str, now: datetime | None = None) -> tuple[int, dict]"]}\n'
                    "```\n")
            task = {"module_id": "M1", "allowed_write": ["src/m1/service.py", "src/m1/models.py"]}
            entries = test_unit.task_public_api_prompt_entries(root, task)
            self.assertIn("src.m1.models.Student", entries)
            self.assertIn(
                "src.m1.service.handle(method: str, path: str, now: datetime | None = None) -> tuple[int, dict]",
                entries)
            self.assertNotIn("src.m1.service.handle", entries)
        finally:
            shutil.rmtree(root, ignore_errors=True)

    def test_declared_signature_must_match_implementation(self):
        root = tempfile.mkdtemp(prefix="autflow-public-signature-")
        try:
            os.makedirs(os.path.join(root, "docs"), exist_ok=True)
            os.makedirs(os.path.join(root, "src", "m1"), exist_ok=True)
            with open(os.path.join(root, "docs", "design-m1.md"), "w", encoding="utf-8") as stream:
                stream.write(
                    "# design\n\n```json\n"
                    '{"artifact": "design-v1", "public_api": '
                    '["src.m1.service.handle(method: str, path: str) -> tuple[int, dict]"]}\n'
                    "```\n")
            service = os.path.join(root, "src", "m1", "service.py")
            with open(service, "w", encoding="utf-8") as stream:
                stream.write(
                    "def handle(method: str, path: str) -> tuple[int, dict]:\n"
                    "    return 200, {}\n")
            task = {"module_id": "M1", "allowed_write": ["src/m1/service.py"]}
            self.assertEqual(test_unit.design_public_api_problems(root, task), [])
            with open(service, "w", encoding="utf-8") as stream:
                stream.write(
                    "def handle(method: str, path: str) -> tuple[int, dict, dict]:\n"
                    "    return 200, {}, {}\n")
            problems = test_unit.design_public_api_problems(root, task)
            self.assertTrue(any("返回类型不一致" in item for item in problems), problems)
            with open(service, "w", encoding="utf-8") as stream:
                stream.write(
                    "def handle(method: str, path: str) -> tuple:\n"
                    "    return 200, {}\n")
            self.assertEqual(test_unit.design_public_api_problems(root, task), [])
            with open(service, "w", encoding="utf-8") as stream:
                stream.write(
                    "def handle(method: str, path: str) -> tuple[int, dict[str, Any]]:\n"
                    "    return 200, {}\n")
            self.assertEqual(test_unit.design_public_api_problems(root, task), [])
            with open(service, "w", encoding="utf-8") as stream:
                stream.write(
                    "def handle(method: str, path: str, required: str) -> tuple[int, dict]:\n"
                    "    return 200, {}\n")
            problems = test_unit.design_public_api_problems(root, task)
            self.assertTrue(any("实现额外要求参数 required" in item for item in problems), problems)
            with open(service, "w", encoding="utf-8") as stream:
                stream.write(
                    "def handle(method: str, path: str, optional: str = '') -> tuple[int, dict]:\n"
                    "    return 200, {}\n")
            self.assertEqual(test_unit.design_public_api_problems(root, task), [])
            with open(service, "w", encoding="utf-8") as stream:
                stream.write(
                    "def handle(method: str) -> tuple[int, dict]:\n"
                    "    return 200, {}\n")
            problems = test_unit.design_public_api_problems(root, task)
            self.assertTrue(any("缺少参数 path" in item for item in problems), problems)
        finally:
            shutil.rmtree(root, ignore_errors=True)

    def test_forward_reference_and_typing_aliases_match_design(self):
        root = tempfile.mkdtemp(prefix="autflow-public-alias-")
        try:
            os.makedirs(os.path.join(root, "docs"), exist_ok=True)
            os.makedirs(os.path.join(root, "src", "m1"), exist_ok=True)
            with open(os.path.join(root, "src", "m1", "__init__.py"), "w", encoding="utf-8") as stream:
                stream.write("")
            with open(os.path.join(root, "src", "m1", "models.py"), "w", encoding="utf-8") as stream:
                stream.write("class Booking:\n    pass\n")
            with open(os.path.join(root, "src", "m1", "service.py"), "w", encoding="utf-8") as stream:
                stream.write(
                    "from __future__ import annotations\n"
                    "from typing import Dict\n\n"
                    "def handle() -> 'Booking':\n"
                    "    return None\n\n"
                    "def summary() -> Dict[str, object]:\n"
                    "    return {}\n")
            with open(os.path.join(root, "docs", "design-m1.md"), "w", encoding="utf-8") as stream:
                stream.write(
                    "# design\n\n```json\n"
                    '{"artifact": "design-v1", "public_api": ['
                    '"src.m1.service.handle() -> src.m1.models.Booking", '
                    '"src.m1.service.summary() -> dict"]}\n'
                    "```\n")
            task = {"module_id": "M1", "allowed_write": ["src/m1/service.py"]}
            self.assertEqual(test_unit.design_public_api_problems(root, task), [])
        finally:
            shutil.rmtree(root, ignore_errors=True)

    def test_datetime_alias_matches_design_signature(self):
        root = tempfile.mkdtemp(prefix="autflow-public-datetime-")
        try:
            os.makedirs(os.path.join(root, "docs"), exist_ok=True)
            os.makedirs(os.path.join(root, "src", "m4"), exist_ok=True)
            with open(os.path.join(root, "src", "m4", "__init__.py"), "w", encoding="utf-8") as stream:
                stream.write("")
            with open(os.path.join(root, "src", "m4", "models.py"), "w", encoding="utf-8") as stream:
                stream.write(
                    "from datetime import datetime, timedelta\n\n"
                    "def resolve_now(now: datetime | str | None = None) -> datetime:\n"
                    "    return now if isinstance(now, datetime) else datetime.now()\n")
            with open(os.path.join(root, "docs", "design-m4.md"), "w", encoding="utf-8") as stream:
                stream.write(
                    "# design\n\n```json\n"
                    '{"artifact": "design-v1", "public_api": ['
                    '"src.m4.models.resolve_now(now: datetime | str | None = None) -> datetime"]}\n'
                    "```\n")
            task = {"module_id": "M4", "allowed_write": ["src/m4/models.py"]}
            self.assertEqual(test_unit.design_public_api_problems(root, task), [])
        finally:
            shutil.rmtree(root, ignore_errors=True)

    def test_short_model_return_matches_imported_model_alias(self):
        root = tempfile.mkdtemp(prefix="autflow-public-model-alias-")
        try:
            os.makedirs(os.path.join(root, "docs"), exist_ok=True)
            os.makedirs(os.path.join(root, "src", "m2"), exist_ok=True)
            with open(os.path.join(root, "src", "m2", "__init__.py"), "w", encoding="utf-8") as stream:
                stream.write("")
            with open(os.path.join(root, "src", "m2", "models.py"), "w", encoding="utf-8") as stream:
                stream.write("class ClassroomQuery:\n    pass\n")
            with open(os.path.join(root, "src", "m2", "service.py"), "w", encoding="utf-8") as stream:
                stream.write(
                    "from __future__ import annotations\n"
                    "from .models import ClassroomQuery\n\n"
                    "def parse_classroom_query(query: dict[str, str] | None) -> ClassroomQuery:\n"
                    "    return ClassroomQuery()\n")
            with open(os.path.join(root, "docs", "design-m2.md"), "w", encoding="utf-8") as stream:
                stream.write(
                    "# design\n\n```json\n"
                    '{"artifact": "design-v1", "public_api": ['
                    '"src.m2.models.ClassroomQuery", '
                    '"src.m2.service.parse_classroom_query(query: dict[str, str] | None) -> ClassroomQuery"]}\n'
                    "```\n")
            task = {"module_id": "M2", "allowed_write": ["src/m2/service.py"]}
            self.assertEqual(test_unit.design_public_api_problems(root, task), [])
        finally:
            shutil.rmtree(root, ignore_errors=True)

    def test_api_layer_cannot_call_undeclared_service_entry(self):
        root = tempfile.mkdtemp(prefix="autflow-public-api-call-")
        try:
            os.makedirs(os.path.join(root, "docs"), exist_ok=True)
            os.makedirs(os.path.join(root, "src", "m2"), exist_ok=True)
            os.makedirs(os.path.join(root, "src", "api"), exist_ok=True)
            with open(os.path.join(root, "src", "__init__.py"), "w", encoding="utf-8") as stream:
                stream.write("")
            with open(os.path.join(root, "src", "m2", "__init__.py"), "w", encoding="utf-8") as stream:
                stream.write("")
            with open(os.path.join(root, "src", "api", "__init__.py"), "w", encoding="utf-8") as stream:
                stream.write("")
            with open(os.path.join(root, "src", "m2", "service.py"), "w", encoding="utf-8") as stream:
                stream.write(
                    "def query_available_classrooms(date):\n    return []\n\n"
                    "def handle_classrooms_request(date):\n    return 200, []\n")
            with open(os.path.join(root, "src", "api", "m2.py"), "w", encoding="utf-8") as stream:
                stream.write(
                    "from src.m2 import service as m2_service\n\n"
                    "def handle_request(method, path):\n"
                    "    return 200, m2_service.handle_classrooms_request('2030-05-20')\n")
            with open(os.path.join(root, "docs", "design-m2.md"), "w", encoding="utf-8") as stream:
                stream.write(
                    "# design\n\n```json\n"
                    '{"artifact": "design-v1", "public_api": ['
                    '"src.m2.service.query_available_classrooms(date: str) -> list", '
                    '"src.api.m2.handle_request(method: str, path: str) -> tuple[int, dict]"]}\n'
                    "```\n")
            task = {"module_id": "M2", "allowed_write": ["src/api/m2.py"]}
            problems = test_unit.implementation_public_api_call_problems(root, task)
            self.assertTrue(any("handle_classrooms_request" in item for item in problems), problems)
            self.assertTrue(any("src/api/m2.py" in item for item in problems), problems)
            with open(os.path.join(root, "src", "api", "m2.py"), "w", encoding="utf-8") as stream:
                stream.write(
                    "from src.m2 import service as m2_service\n\n"
                    "def handle_request(method, path):\n"
                    "    return 200, m2_service.query_available_classrooms('2030-05-20')\n")
            self.assertEqual(
                test_unit.implementation_public_api_call_problems(root, task), [])
        finally:
            shutil.rmtree(root, ignore_errors=True)

    def test_api_layer_cannot_call_undefined_handler_name(self):
        root = tempfile.mkdtemp(prefix="autflow-undefined-handler-")
        try:
            os.makedirs(os.path.join(root, "docs"), exist_ok=True)
            os.makedirs(os.path.join(root, "src", "api"), exist_ok=True)
            with open(os.path.join(root, "src", "__init__.py"), "w", encoding="utf-8") as stream:
                stream.write("")
            with open(os.path.join(root, "src", "api", "__init__.py"), "w", encoding="utf-8") as stream:
                stream.write("")
            with open(os.path.join(root, "src", "api", "m1.py"), "w", encoding="utf-8") as stream:
                stream.write(
                    "def handle_request(method, path, body=None):\n"
                    "    return handle_session_request(body or {})\n")
            with open(os.path.join(root, "docs", "design-m1.md"), "w", encoding="utf-8") as stream:
                stream.write(
                    "# design\n\n```json\n"
                    '{"artifact": "design-v1", "public_api": ['
                    '"src.api.m1.handle_request(method: str, path: str, body: dict | None = None) -> dict"]}\n'
                    "```\n")
            task = {"module_id": "M1", "allowed_write": ["src/api/m1.py"]}
            problems = test_unit.implementation_public_api_call_problems(root, task)
            self.assertTrue(any("未定义函数 handle_session_request()" in item
                                for item in problems), problems)
        finally:
            shutil.rmtree(root, ignore_errors=True)

    def test_interface_manifest_is_injected_into_test_prompt(self):
        root = tempfile.mkdtemp(prefix="autflow-interface-manifest-")
        try:
            os.makedirs(os.path.join(root, "docs"), exist_ok=True)
            os.makedirs(os.path.join(root, ".autflow"), exist_ok=True)
            with open(os.path.join(root, ".autflow", "interface-manifest.json"),
                      "w", encoding="utf-8") as stream:
                json.dump({"version": 1, "modules": {
                    "m1": {"public_api": [
                        "src.m1.service.handle(method: str) -> tuple[int, dict]"]},
                }}, stream, ensure_ascii=False)
            task = {"module_id": "m1"}
            text = test_unit._design_interface_manifest(root, task)
            self.assertIn("src.m1.service.handle(method: str) -> tuple[int, dict]", text)
            entries = test_unit.declared_public_api_entries(root, task)
            self.assertIn("src.m1.service.handle", entries)
        finally:
            shutil.rmtree(root, ignore_errors=True)


class StartupSmokeTest(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="autflow-startup-smoke-")
        os.makedirs(os.path.join(self.root, "src"), exist_ok=True)
        with open(os.path.join(self.root, "src", "__init__.py"), "w", encoding="utf-8") as stream:
            stream.write("")
        with open(os.path.join(self.root, "src", "app.py"), "w", encoding="utf-8") as stream:
            stream.write("def create_app():\n    return {}\n")
        with open(os.path.join(self.root, "start.sh"), "w", encoding="utf-8") as stream:
            stream.write("#!/bin/sh\npython -m src.app\n")
        self.task = {"part": "integrate", "title": "应用装配与运行入口"}
        self.contract = {
            "global": {"runtime": {
                "entry": "src.app:create_app",
                "start_command": "./start.sh",
            }},
            "integration": {},
        }

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def test_valid_entry_and_start_script_pass(self):
        self.assertEqual(
            test_unit.startup_smoke_problems(self.root, self.task, self.contract), [])

    def test_missing_start_script_is_reported(self):
        os.remove(os.path.join(self.root, "start.sh"))
        problems = test_unit.startup_smoke_problems(self.root, self.task, self.contract)
        self.assertTrue(any("start.sh" in item for item in problems), problems)

    def test_broken_entry_import_is_reported(self):
        with open(os.path.join(self.root, "src", "app.py"), "w", encoding="utf-8") as stream:
            stream.write("raise RuntimeError('入口坏了')\n")
        problems = test_unit.startup_smoke_problems(self.root, self.task, self.contract)
        self.assertTrue(any("运行入口导入失败" in item for item in problems), problems)

    def test_smoke_uses_workspace_venv_python(self):
        with mock.patch.object(test_unit, "venv_python",
                               return_value="/fake/project/.venv/bin/python"), \
                mock.patch.object(test_unit.subprocess, "run") as run:
            run.return_value = subprocess.CompletedProcess([], 0, "", "")
            problems = test_unit.startup_smoke_problems(
                self.root, self.task, self.contract)
        self.assertEqual(problems, [])
        self.assertEqual(run.call_args[0][0][0], "/fake/project/.venv/bin/python")


class PythonInternalCallSignatureTest(unittest.TestCase):
    def test_same_module_helper_call_arity_mismatch_is_reported(self):
        source = (
            "def _get_one(student_id, reservation_id, data_dir, now):\n"
            "    return {}\n\n"
            "def _handle_get_one(reservation_id, student_id, data_dir, now):\n"
            "    return _get_one(reservation_id, data_dir, now)\n"
        )
        problems = test_unit.python_internal_call_problems("src/api/m4.py", source)
        self.assertEqual(len(problems), 1)
        self.assertIn("_get_one()", problems[0])
        self.assertIn("缺少必需参数", problems[0])

    def test_shadowed_helper_name_and_valid_call_are_allowed(self):
        source = (
            "def helper(a, b):\n"
            "    return a\n\n"
            "def shadowed(helper):\n"
            "    return helper(1)\n\n"
            "def ok(x):\n"
            "    return helper(x, 2)\n"
        )
        self.assertEqual(
            test_unit.python_internal_call_problems("src/api/demo.py", source), [])


class WindowsBashCompatTest(unittest.TestCase):
    @unittest.skipUnless(os.name == "nt", "Windows only")
    def test_windows_proc_env_prefers_git_bash_for_subprocess(self):
        env = test_unit._proc_env()
        bash = env.get("AUTFLOW_POSIX_BASH", "")
        if not bash:
            self.skipTest("no Git Bash installed on this machine")
        self.assertNotIn("system32", os.path.normcase(bash))
        code = (
            "import subprocess\n"
            "p = subprocess.run(['bash', '-c', 'echo BASH_OK'], "
            "capture_output=True, text=True)\n"
            "print(p.returncode)\nprint(p.stdout.strip())\nprint(p.stderr[:200])\n"
        )
        proc = subprocess.run(
            [sys.executable, "-c", code], env=env,
            capture_output=True, text=True, encoding="utf-8", errors="replace")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("BASH_OK", proc.stdout, proc.stderr)


class ServerTestDataIsolation(unittest.TestCase):
    def test_server_import_under_unittest_never_uses_real_data_dir(self):
        env = dict(os.environ)
        env.pop("AUTFLOW_DATA_DIR", None)
        mode = "import unittest\nimport server\nprint(server.DATA_DIR)"
        out = subprocess.check_output(
            [sys.executable, "-c", mode], cwd=ROOT, env=env, text=True).strip()
        self.assertIn("autflow-test-data-", out)
        self.assertNotEqual(
            os.path.abspath(out), os.path.join(ROOT, "data"),
            "测试导入 server 时不应落到真实 data 目录")


class IntegrationWorkspaceIsolationTest(unittest.TestCase):
    def test_copy_only_data_with_repo_pythonpath_is_reported(self):
        code = (
            "import os, shutil, subprocess, sys\n"
            "from pathlib import Path\n"
            "REPO_ROOT = Path(__file__).resolve().parent.parent\n"
            "def make(tmp_path):\n"
            "    shutil.copytree(REPO_ROOT / 'data', tmp_path / 'data')\n"
            "    env = dict(os.environ)\n"
            "    env['PYTHONPATH'] = str(REPO_ROOT) + os.pathsep + env.get('PYTHONPATH', '')\n"
            "    subprocess.Popen([sys.executable, '-m', 'src.app'], cwd=str(tmp_path), env=env)\n")
        problems = test_unit.python_test_file_structure_problems(
            code, "tests/test_integration.py")
        self.assertTrue(any("只复制了 data/" in item for item in problems), problems)

    def test_full_project_copy_is_allowed(self):
        code = (
            "import os, shutil, subprocess, sys\n"
            "from pathlib import Path\n"
            "REPO_ROOT = Path(__file__).resolve().parent.parent\n"
            "def make(tmp_path):\n"
            "    shutil.copytree(REPO_ROOT, tmp_path / 'workspace')\n"
            "    subprocess.Popen([sys.executable, '-m', 'src.app'], cwd=str(tmp_path))\n")
        problems = test_unit.python_test_file_structure_problems(
            code, "tests/test_integration.py")
        self.assertEqual(problems, [])

    def test_service_fixture_with_second_fixed_port_start_is_reported(self):
        code = (
            "def test_dup(service, tmp_path):\n"
            "    svc = _start_service(tmp_path, '2030-05-20 09:30:00')\n"
            "def test_other(service):\n"
            "    assert service\n")
        problems = test_unit.python_test_file_structure_problems(
            code, "tests/test_integration.py")
        self.assertTrue(any("service fixture" in item for item in problems), problems)

    def test_infrastructure_problem_is_only_returned_for_failed_test(self):
        code = (
            "def test_dup(service, tmp_path):\n"
            "    svc = _start_service(tmp_path, '2030-05-20 09:30:00')\n"
            "def test_ok():\n"
            "    assert True\n")
        with tempfile.TemporaryDirectory() as tmp:
            tests = os.path.join(tmp, "tests")
            os.makedirs(tests, exist_ok=True)
            with open(os.path.join(tests, "test_integration.py"), "w",
                      encoding="utf-8") as fh:
                fh.write(code)
            problems = test_unit.integration_test_infrastructure_problems(
                tmp, ["FAILED tests/test_integration.py::test_dup"])
            self.assertTrue(any("test_dup" in item for item in problems), problems)
            self.assertFalse(any("test_ok" in item for item in problems), problems)


if __name__ == "__main__":
    unittest.main(verbosity=2)
