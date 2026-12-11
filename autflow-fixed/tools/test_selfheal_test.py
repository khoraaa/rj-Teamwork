"""自愈链路的单元测试：失败现场提取、禁违规写法、上一轮代码记忆、跨包 import 校验、独立重试计数。"""
import os
import shutil
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import server  # noqa: E402
import test_unit  # noqa: E402
import tool_agent  # noqa: E402

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")

PYTEST_OUTPUT = "\n".join([
    "tests/test_m1.py::test_a PASSED [ 10%]",
    "tests/test_m1.py::test_b PASSED [ 20%]",
    "tests/test_m1.py::test_c PASSED [ 30%]",
    "=================================== FAILURES ===================================",
    "__________________________ test_ac1_create_user __________________________",
    "",
    "    def test_ac1_create_user():",
    ">       create_user.__wrapped__({'email': 'x'})",
    "E       AttributeError: 'function' object has no attribute '__wrapped__'",
    "",
    "tests/test_m1.py:239: AttributeError",
    "=========================== short test summary info ============================",
    "FAILED tests/test_m1.py::test_ac1_create_user - AttributeError: 'function' object has no attribute '__wrapped__'",
    "1 failed, 3 passed in 0.12s",
])


class FailureContextTest(unittest.TestCase):
    def test_extracts_exception_not_passed(self):
        text = test_unit.failure_context(PYTEST_OUTPUT)
        self.assertIn("AttributeError", text)
        self.assertIn("tests/test_m1.py:239", text)
        self.assertNotIn("PASSED [ 10%]", text)
        self.assertLess(len(text.splitlines()), 40)

    def test_signature(self):
        sig = test_unit.error_signature(PYTEST_OUTPUT, "兜底")
        self.assertEqual(sig, "AttributeError: 'function' object has no attribute '__wrapped__'")

    def test_empty_output_falls_back(self):
        self.assertEqual(test_unit.failure_context(""), "")
        self.assertEqual(test_unit.error_signature("", "兜底"), "兜底")


class RepairPromptTest(unittest.TestCase):
    def setUp(self):
        workspace = type("WorkspaceStub", (), {"list": lambda *_args, **_kwargs: []})()
        self.agent = tool_agent.ToolAgent(None, {}, workspace)

    def test_test_failure_prompt_requires_diagnosis_fix_and_verification(self):
        prompt = self.agent._user_prompt(
            {"id": "N6", "name": "实现用户创建", "kind": "implementation"},
            {
                "task": {
                    "title": "实现用户创建",
                    "what": "实现用户创建接口",
                    "files": ["src/users.py"],
                    "acceptance": ["无效邮箱返回 400"],
                },
                "rework_context": (
                    "FAILED_ASSERTION: test_create_user_invalid_email\n"
                    "AssertionError: expected 400, got 200"
                ),
            },
        )
        self.assertIn("自主诊断与修复要求", prompt)
        self.assertIn("形成简短、具体的修复方案", prompt)
        self.assertIn("运行失败用例及相关回归测试", prompt)
        self.assertIn("根因、修复、验证结果", prompt)
        self.assertIn("expected 400, got 200", prompt)

    def test_review_return_prompt_requires_diagnosis_and_blocker_escalation(self):
        prompt = self.agent._user_prompt(
            {"id": "N6", "name": "实现用户创建", "kind": "implementation"},
            {
                "task": {"title": "实现用户创建"},
                "rework": {"note": "修复并发创建时的重复用户问题", "round": 1},
            },
        )
        self.assertIn("修复并发创建时的重复用户问题", prompt)
        self.assertIn("自主诊断与修复要求", prompt)
        self.assertIn("blocked=true", prompt)

    def test_blocked_finish_returns_agent_failure(self):
        class WorkspaceStub:
            root = "."

            @staticmethod
            def list(*_args, **_kwargs):
                return []

            @staticmethod
            def snapshot():
                return {}

        class ClientStub:
            @staticmethod
            def chat(*_args, **_kwargs):
                return {
                    "usage": {"in": 0, "out": 0},
                    "content": "",
                    "tool_calls": [{
                        "id": "finish-1",
                        "name": "finish",
                        "arguments": {
                            "summary": "根因无法确认",
                            "notes": "缺少复现信息",
                            "blocked": True,
                        },
                    }],
                }

        agent = tool_agent.ToolAgent(ClientStub(), {}, WorkspaceStub())
        result = agent.run({"id": "N6", "kind": "implementation"}, {"task": {}})
        self.assertFalse(result["ok"])
        self.assertEqual(result["error"]["code"], "E-AGENT")
        self.assertIn("缺少复现信息", result["error"]["reason"])
        self.assertEqual(result["output"]["notes"], "缺少复现信息")


class ViolationTest(unittest.TestCase):
    def test_wrapped_rejected(self):
        bad = ("def test_a():\n    import src.m1.service as s\n"
               "    s.create_user.__wrapped__({'a': 1})\n    assert True\n")
        self.assertIn("违规", test_unit._test_file_problem(bad))

    def test_clean_test_accepted(self):
        good = ("from src.m1.service import create_user\n\n"
                "def test_a():\n    assert create_user({'a': 1}) is not None\n")
        self.assertEqual(test_unit._test_file_problem(good), "")


class ImportGuardTest(unittest.TestCase):
    def setUp(self):
        self.ws = tempfile.mkdtemp(prefix="import-guard-")
        os.makedirs(os.path.join(self.ws, "src", "m1"), exist_ok=True)
        for rel in ("src/__init__.py", "src/m1/__init__.py"):
            with open(os.path.join(self.ws, rel), "w", encoding="utf-8") as f:
                f.write("")
        with open(os.path.join(self.ws, "src", "m1", "service.py"), "w", encoding="utf-8") as f:
            f.write("def create_user(payload):\n    return {'id': 1}\n")

    def tearDown(self):
        shutil.rmtree(self.ws, ignore_errors=True)

    def test_real_module_ok(self):
        code = "from src.m1.service import create_user\n"
        self.assertEqual(test_unit.validate_local_imports(code, self.ws), [])

    def test_fabricated_module_rejected(self):
        code = "from src.services.user_service import UserService\n"
        self.assertEqual(test_unit.validate_local_imports(code, self.ws),
                         ["src.services.user_service"])

    def test_stdlib_not_flagged(self):
        code = "import json\nimport os\nimport pytest\nimport requests\n"
        self.assertEqual(test_unit.validate_local_imports(code, self.ws), [])

    def test_strict_false_skips_missing_parent(self):
        code = "from src.services.user_service import UserService\n"
        self.assertEqual(test_unit.validate_local_imports(code, self.ws, strict=False), [])


class PreviousCodeTest(unittest.TestCase):
    def setUp(self):
        self.ws = tempfile.mkdtemp(prefix="prev-code-")
        self.agent = test_unit.TestGenAgent(None, {}, self.ws)

    def tearDown(self):
        shutil.rmtree(self.ws, ignore_errors=True)

    def test_reads_previous_attempt(self):
        stage = test_unit.stage_dir(self.ws, "N7", 1)
        os.makedirs(os.path.join(stage, "tests"), exist_ok=True)
        with open(os.path.join(stage, "tests", "test_m1.py"), "w", encoding="utf-8") as f:
            f.write("def test_old():\n    assert True\n")
        text = self.agent._previous_test_code({"id": "N7"}, 2)
        self.assertIn("test_old", text)

    def test_first_attempt_has_no_previous(self):
        self.assertEqual(self.agent._previous_test_code({"id": "N7"}, 1), "")


class RetryCounterTest(unittest.TestCase):
    def setUp(self):
        self.engine = server.Engine()
        self.node = {
            "id": "N7", "kind": "verification", "role": "tester",
            "status": "RUNNING", "logs": [], "attempts": [{"result": "running"}],
            "deps": ["N6"], "output": {"output_tail": PYTEST_OUTPUT}, "elapsed": 0,
            "test_phase": "run", "test_stage": "", "test_review": {},
        }
        impl = {"id": "N6", "kind": "implementation", "status": "SUCCESS",
                "logs": [], "deps": []}
        self.engine.run = {
            "run_id": "RUN-TEST", "status": "RUNNING", "elapsed": 1.0,
            "nodes": {"N7": self.node, "N6": impl}, "events": [], "workflow": {},
        }

    def _fail(self, code="FAILED_TEST", reason="测试代码错误"):
        return server.AgentResult.failure(
            server.make_error(code, reason),
            output={"output": PYTEST_OUTPUT, "output_tail": PYTEST_OUTPUT})

    def test_test_error_uses_separate_counter(self):
        for expected in (1, 2):
            self.engine._handle_test_failure(self.node, self._fail())
            self.assertEqual(self.node["test_gen_retries"], expected)
            self.assertFalse(self.node.get("rollback_count"))
            self.assertEqual(self.node["status"], "PENDING")
        self.engine._handle_test_failure(self.node, self._fail())
        self.assertEqual(self.node["status"], "WAITING_HUMAN")
        self.assertIn("AttributeError", self.node["message"])
        self.assertFalse(self.node.get("rollback_count"))
        self.assertEqual(len(self.node["test_gen_history"]), 3)

    def test_assertion_failure_rolls_back(self):
        self.engine._handle_test_failure(
            self.node, self._fail("FAILED_ASSERTION", "断言失败"))
        self.assertEqual(self.node["rollback_count"], 1)
        self.assertFalse(self.node.get("test_gen_retries"))
        self.assertEqual(self.engine.run["nodes"]["N6"]["status"], "READY")


class OwnerTest(unittest.TestCase):
    def _workspace(self):
        root = tempfile.mkdtemp(prefix="owner-")
        self.addCleanup(shutil.rmtree, root, True)
        os.makedirs(os.path.join(root, "src", "m2"))
        with open(os.path.join(root, "src", "m2", "models.py"), "w",
                  encoding="utf-8") as f:
            f.write("class Item:\n    pass\n\ndef validate_item(item):\n"
                    "    return True\n")
        return root

    def test_attribute_error_on_src_symbol_is_implementation(self):
        self.assertEqual(
            test_unit.failure_owner(
                "AttributeError: 'Item' object has no attribute 'created_at'",
                self._workspace()),
            "implementation")

    def test_assertion_on_src_symbol_is_implementation(self):
        self.assertEqual(
            test_unit.failure_owner(
                "AssertionError: assert True is Item(item_id='1')", self._workspace()),
            "implementation")

    def test_unknown_symbol_stays_test(self):
        self.assertEqual(
            test_unit.failure_owner(
                "AttributeError: 'Fake' object has no attribute 'x'", self._workspace()),
            "")


class JunitUtf8Test(unittest.TestCase):
    def test_chinese_detail_is_readable(self):
        root = tempfile.mkdtemp(prefix="junit-")
        self.addCleanup(shutil.rmtree, root, True)
        path = os.path.join(root, "junit.xml")
        with open(path, "wb") as f:
            f.write((
                '<?xml version="1.0" encoding="UTF-8"?><testsuites><testsuite>'
                '<testcase classname="tests.test_m2" name="test_a" file="tests/test_m2.py">'
                '<failure message="AssertionError: 订单消息为空">'
                'E AssertionError: 订单消息为空</failure></testcase>'
                '</testsuite></testsuites>').encode("utf-8"))
        cases = test_unit._xml_cases(path)
        self.assertEqual(len(cases), 1)
        self.assertIn("订单消息为空", cases[0]["detail"])


class RepeatedTestFailureTest(unittest.TestCase):
    def setUp(self):
        self.engine = server.Engine()
        self.node = {
            "id": "N7", "kind": "verification", "role": "tester",
            "status": "RUNNING", "logs": [], "attempts": [{"result": "running"}],
            "deps": ["N6"], "elapsed": 0, "test_phase": "run",
            "test_gen_retries": 1,
            "failure_owner_history": [{
                "owner": "test", "error_code": "FAILED_TEST",
                "signature": "AttributeError: 'Item' object has no attribute 'created_at'",
                "at": 0.5,
            }],
        }
        impl = {"id": "N6", "kind": "implementation", "status": "SUCCESS",
                "logs": [], "deps": []}
        self.engine.run = {
            "run_id": "RUN-TEST", "status": "RUNNING", "elapsed": 1.0,
            "nodes": {"N7": self.node, "N6": impl}, "events": [], "workflow": {},
        }

    def test_same_test_signature_stays_with_test_generator(self):
        report = {
            "failure_owner": "test",
            "failure_signature": "AttributeError: 'Item' object has no attribute 'created_at'",
        }
        result = server.AgentResult.failure(
            server.make_error("FAILED_TEST", "AttributeError: 'Item' object has no attribute 'created_at'"),
            output={"output": "E AttributeError: 'Item' object has no attribute 'created_at'",
                    "test_report": report})
        self.engine._handle_test_failure(self.node, result)
        self.assertEqual(self.node["test_gen_retries"], 2)
        self.assertFalse(self.node.get("rollback_count"))
        self.assertEqual(self.node["status"], "PENDING")
        self.assertEqual(self.node["test_phase"], "generate")
        self.assertEqual(self.engine.run["nodes"]["N6"]["status"], "SUCCESS")
        self.assertIn("created_at", self.node["test_gen_history"][-1]["signature"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
