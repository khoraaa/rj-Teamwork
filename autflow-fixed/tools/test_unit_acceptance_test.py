#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""阶段 3 测试单元验收：人工门、环境阻断、错误分级、回退熔断和报告门。"""

import io
import json
import os
import shutil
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
                                "content": "def test_login_errors():\n    assert True\n",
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
        # 纯断言失败、不涉及 src 符号：归属不明，先按测试缺陷重写（同签名第二次会升级为一次实现回退）。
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
        with mock.patch.object(test_unit, "_run_process") as run:
            result = test_unit.execute_test_unit(
                self.workspace, stage, node, task, timeout=10)
        self.assertEqual(result["error"]["code"], "FAILED_ENV")
        self.assertIn("package_that_does_not_exist_98765",
                      result["error"]["reason"])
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
            self.write_reply("tests/test_service.py", "def test_login():\n    assert True\n"),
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
                        "def test_login():\n    assert True\n")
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
                                    "content": "def test_login():\n    assert True\n",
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
                                "content": "def test_login():\n    assert True\n",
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

    def test_retry_reports_required_files_written_by_previous_attempt(self):
        self.workspace.write("src/service.py", "def login():\n    return True\n")
        self.workspace.write("tests/test_service.py", "def test_login():\n    assert True\n")

        result = self.run_agent([self.finish_reply()])

        self.assertTrue(result["ok"], result.get("error"))
        self.assertEqual(result["output"]["files"], [
            "src/service.py", "tests/test_service.py",
        ])
        self.assertNotEqual(result["output"]["sha256"], "e3b0c44298fc1c14")

    def test_concurrent_unrelated_change_is_not_reported_as_task_output(self):
        self.workspace.write("src/service.py", "def login():\n    return True\n")
        self.workspace.write("tests/test_service.py", "def test_login():\n    assert True\n")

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
        self.workspace.write("tests/test_service.py", "def test_login():\n    assert True\n")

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
                                      "content": "class Task:\n    pass\n"},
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
        test["test_gen_retries"] = 3
        test["rollback_count"] = 5
        test["failure_owner_history"] = [
            {"owner": "test", "signature": "old failure"}
        ]
        server.ENGINE.run["status"] = "WAITING_HUMAN"
        with mock.patch.object(server.ENGINE, "_ensure_loop"), \
                mock.patch.object(server.ENGINE, "persist"):
            with server.ENGINE.lock:
                ok, reason = server.ENGINE.retry_node("T1")
        self.assertTrue(ok, reason)
        self.assertEqual(test["test_gen_retries"], 0)
        self.assertEqual(test["rollback_count"], 0)
        self.assertEqual(test["failure_owner_history"], [])
        self.assertEqual(test["test_phase"], "generate")
        self.assertEqual(test["status"], "READY")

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
        result = server.DesignAgent(client).run(
            {"id": "N3", "name": "架构设计", "out_schema": "design-v1"},
            {"task": {}, "spec": {}},
        )
        self.assertTrue(result.ok, result.error)
        self.assertEqual(client.budgets[:2], [8192, 16384])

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


if __name__ == "__main__":
    unittest.main(verbosity=2)
