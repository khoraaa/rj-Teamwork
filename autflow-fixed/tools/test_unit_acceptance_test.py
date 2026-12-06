#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""阶段 3 测试单元验收：人工门、环境阻断、错误分级、回退熔断和报告门。"""

import json
import os
import shutil
import sys
import tempfile
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import test_unit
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
        self.assertEqual(
            result["report"]["selected_tests"],
            ["tests/test_demo.py::test_ac1_add"],
        )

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

    def test_third_consecutive_rollback_opens_circuit(self):
        _impl, test = self.make_nodes()
        test["rollback_count"] = 2
        with server.ENGINE.lock:
            server.ENGINE._handle_test_failure(
                test, self.failure("FAILED_ASSERTION", "测试代码错误"))
        self.assertEqual(test["rollback_count"], 3)
        self.assertEqual(test["status"], "WAITING_HUMAN")
        self.assertEqual(server.ENGINE.run["status"], "WAITING_HUMAN")

    def test_manual_retry_resets_test_generation_budget(self):
        _impl, test = self.make_nodes()
        test["status"] = "WAITING_HUMAN"
        test["test_gen_retries"] = 3
        server.ENGINE.run["status"] = "WAITING_HUMAN"
        with mock.patch.object(server.ENGINE, "_ensure_loop"), \
                mock.patch.object(server.ENGINE, "persist"):
            with server.ENGINE.lock:
                ok, reason = server.ENGINE.retry_node("T1")
        self.assertTrue(ok, reason)
        self.assertEqual(test["test_gen_retries"], 0)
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
