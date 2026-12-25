# -*- coding: utf-8 -*-
"""集成验收测试门回归：测试命令必须选对解释器（工作区 .venv 的 pytest）。

背景：工作区 .venv 装了 pytest，但服务端解释器不一定装了 pytest；
旧逻辑用服务端解释器探测 pytest，失败后退回 unittest，导致 `import pytest`
的测试全部 ModuleNotFoundError，集成联调节点反复重试最终转人工。
"""
import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import tool_agent


class VenvPytestDetectionTest(unittest.TestCase):
    def make_ws(self):
        ws = tool_agent.Workspace(tempfile.mkdtemp(prefix="ws-gate-")).ensure()
        ws.write("tests/test_sample.py",
                 "import pytest\n\n\ndef test_ok():\n    assert 1 + 1 == 2\n")
        return ws

    def test_detect_prefers_workspace_venv_python(self):
        ws = self.make_ws()
        with mock.patch.object(tool_agent, "_workspace_venv_python",
                               return_value=sys.executable), \
                mock.patch.object(tool_agent, "_venv_has_pytest",
                                  return_value=True), \
                mock.patch.object(tool_agent, "has_pytest", return_value=False):
            cmd = tool_agent.detect_test_command(ws)
        self.assertIn("-m pytest -q", cmd)
        self.assertIn(os.path.basename(sys.executable), cmd)
        res = ws.run(cmd, timeout=120)
        parsed = tool_agent.parse_test_output(res["output"])
        self.assertTrue(res["ok"], res["output"][-500:])
        self.assertTrue(parsed["found"] and parsed["passed"] == 1, parsed)

    def test_falls_back_when_venv_has_no_pytest(self):
        ws = self.make_ws()
        with mock.patch.object(tool_agent, "_workspace_venv_python",
                               return_value=sys.executable), \
                mock.patch.object(tool_agent, "_venv_has_pytest",
                                  return_value=False), \
                mock.patch.object(tool_agent, "has_pytest", return_value=False):
            cmd = tool_agent.detect_test_command(ws)
        self.assertEqual(cmd, tool_agent.UNITTEST_CMD)


class SameTestCommandTest(unittest.TestCase):
    def test_pytest_commands_equivalent(self):
        self.assertTrue(tool_agent.same_test_command(
            "python -m pytest -q",
            '"C:\\path with space\\python.exe" -m pytest -q'))
        self.assertTrue(tool_agent.same_test_command(
            "pytest -q", "C:/venv/Scripts/python.exe -m pytest"))

    def test_pytest_explicit_targets_must_match(self):
        self.assertFalse(tool_agent.same_test_command(
            "python -m pytest tests/test_a.py -q",
            "C:/venv/Scripts/python.exe -m pytest -q"))
        self.assertTrue(tool_agent.same_test_command(
            "python -m pytest tests/test_a.py -q",
            "pytest tests/test_a.py"))

    def test_collect_only_is_not_real_test_run(self):
        self.assertFalse(tool_agent.same_test_command(
            "python -m pytest -q --collect-only",
            "python -m pytest -q"))
        self.assertFalse(tool_agent.same_test_command(
            "pytest --co tests/test_a.py",
            "python -m pytest tests/test_a.py -q"))

    def test_other_runners(self):
        self.assertTrue(tool_agent.same_test_command(
            "npm test", "npm test --silent"))
        self.assertFalse(tool_agent.same_test_command(
            "python -m unittest discover -s tests",
            "C:/venv/Scripts/python.exe -m pytest -q"))


if __name__ == "__main__":
    unittest.main()
