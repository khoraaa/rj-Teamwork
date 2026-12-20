#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""测试任务的验收范围、人工跳过与交付汇总回归测试。

覆盖：跨模块 AC 串号、派生测试文件匹配、manual 跳过不算自动通过、
assemble_stage 按任务文件范围汇总、交付清单的 manual_pending 汇总。
"""

import os
import shutil
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import server
import test_unit


def task_with(*criteria, **extra):
    task = {
        "id": "T-TEST",
        "module": "m7",
        "acceptance": list(criteria),
        "acceptance_sources": ["SPEC/M7/acceptance/%d" % (i + 1)
                               for i in range(len(criteria))],
        "files": ["tests/test_m7.py"],
    }
    task.update(extra)
    return task


class TestUnitScope(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="autflow-scope-")
        self.workspace = os.path.join(self.root, "workspace")
        os.makedirs(os.path.join(self.workspace, "src"), exist_ok=True)
        with open(os.path.join(self.workspace, "src", "service.py"), "w",
                  encoding="utf-8") as stream:
            stream.write("def add(a, b):\n    return a + b\n")

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def stage(self, codes, task=None, node_id="T1", files=None):
        task = task or task_with("页面无横向滚动")
        node = {"id": node_id, "task_id": task["id"]}
        stage = test_unit.stage_dir(self.workspace, node_id, 1)
        os.makedirs(stage, exist_ok=True)
        rels = files or ["tests/test_m7.py"]
        for rel, code in zip(rels, codes):
            target = os.path.join(stage, *rel.split("/"))
            os.makedirs(os.path.dirname(target), exist_ok=True)
            with open(target, "w", encoding="utf-8") as stream:
                stream.write(code)
        test_unit._write_manifest(stage, rels, task, node)
        return stage, node, task

    # ---------------- 文件范围 ----------------
    def test_file_scope_matching_variants(self):
        task = task_with("x", files=["tests/test_m7.py"])
        self.assertTrue(test_unit._file_matches_task_files(
            "tests/test_m7_ac1.py", task))
        self.assertTrue(test_unit._file_matches_task_files(
            "tests/test_m7.py", task))
        self.assertFalse(test_unit._file_matches_task_files(
            "tests/test_m2_ac1.py", task))
        self.assertFalse(test_unit._file_matches_task_files(
            "tests/test_m70_ac1.py", task))
        mjs = task_with("x", files=["tests/m7.test.mjs"])
        self.assertTrue(test_unit._file_matches_task_files(
            "tests/m7.ac1.test.mjs", mjs))
        self.assertFalse(test_unit._file_matches_task_files(
            "tests/m2.ac1.test.mjs", mjs))
        # 没有声明文件的任务保持旧行为：全部接受。
        self.assertTrue(test_unit._file_matches_task_files(
            "tests/anything.py", task_with("x", files=[])))

    def test_cross_module_acceptance_is_not_credited(self):
        task = task_with("页面无横向滚动", files=["tests/test_m7_ac1.py"])
        cases = [
            # 别的模块的 AC-1，不应被算作本任务 AC-1 的覆盖。
            {"acceptance_id": "AC-1", "acceptance_ids": ["AC-1"],
             "case_id": "test_ac1_other", "file": "tests/test_m2_ac1.py",
             "status": "passed"},
            {"acceptance_id": "AC-1", "acceptance_ids": ["AC-1"],
             "case_id": "test_ac1_viewport", "file": "tests/test_m7_ac1.py",
             "status": "skipped",
             "detail": "AC-1 需要 Chrome DevTools 375x667 视口的浏览器端渲染验证"},
        ]
        report = test_unit.build_report(task, cases)
        self.assertEqual(report["coverage"][0]["status"], "manual")
        self.assertEqual(report["uncovered_acceptance"], [])
        self.assertEqual(len(report["manual_pending"]), 1)
        self.assertEqual(report["manual_pending"][0]["case_id"],
                         "test_ac1_viewport")
        # 仅剩别的模块的通过用例时，本任务仍算未覆盖。
        only_other = [
            {"acceptance_id": "AC-1", "acceptance_ids": ["AC-1"],
             "case_id": "test_ac1_other", "file": "tests/test_m2_ac1.py",
             "status": "passed"},
        ]
        report = test_unit.build_report(task, only_other)
        self.assertEqual(report["coverage"][0]["status"], "uncovered")
        self.assertEqual(report["uncovered_acceptance"], ["AC-1"])

    def test_backend_module_may_use_app_factory(self):
        os.makedirs(os.path.join(self.workspace, "tests"), exist_ok=True)
        test_path = os.path.join(self.workspace, "tests", "test_m2.py")
        with open(test_path, "w", encoding="utf-8") as stream:
            stream.write(
                "from src.app import create_app\n"
                "def test_ac1_records():\n"
                "    assert create_app\n")
        problems = test_unit.test_module_scope_problems(
            self.workspace, ["tests/test_m2.py"], "M2",
            ["src/m2/service.py", "src/m2/models.py", "src/api/m2.py"])
        self.assertEqual(problems, [])

    def test_module_tests_cannot_depend_on_app_assembly(self):
        os.makedirs(os.path.join(self.workspace, "tests"), exist_ok=True)
        test_path = os.path.join(self.workspace, "tests", "test_m6.py")
        with open(test_path, "w", encoding="utf-8") as stream:
            stream.write(
                "def test_ac2_root_page():\n"
                "    launcher = 'from src.app import create_app'\n"
                "    assert launcher\n")
        problems = test_unit.test_module_scope_problems(
            self.workspace, ["tests/test_m6.py"], "M6",
            ["src/m6/view.js", "src/m6/style.css"])
        self.assertTrue(any("应用装配" in item for item in problems), problems)
        allowed = test_unit.test_module_scope_problems(
            self.workspace, ["tests/test_m6.py"], "M6",
            ["app/server.py", "static/index.html"])
        self.assertEqual(allowed, [])

    def test_manual_skip_is_manual_status_not_uncovered(self):
        task = task_with("页面无横向滚动")
        cases = [
            {"acceptance_id": "AC-1", "acceptance_ids": ["AC-1"],
             "case_id": "test_ac1_case", "file": "tests/test_m7.py",
             "status": "skipped",
             "detail": "AC-1 需要 Chrome DevTools 375x667 视口的浏览器端渲染验证"},
        ]
        report = test_unit.build_report(task, cases)
        self.assertEqual(report["coverage"][0]["status"], "manual")
        self.assertTrue(report["coverage"][0].get("manual_pending"))
        self.assertEqual(report["uncovered_acceptance"], [])
        # 非 manual 的跳过仍然只是“未覆盖”。
        plain_skip = [
            {"acceptance_id": "AC-1", "acceptance_ids": ["AC-1"],
             "case_id": "test_ac1_plain", "file": "tests/test_m7.py",
             "status": "skipped"},
        ]
        report = test_unit.build_report(task, plain_skip)
        self.assertEqual(report["coverage"][0]["status"], "uncovered")
        self.assertEqual(report["manual_pending"], [])

    def test_node_all_manual_skip_passes_as_manual_pending(self):
        task = task_with(
            "页面在 375px 视口无横向滚动",
            files=["tests/skip.test.mjs"],
            test_runner="node",
            test_command="node --test tests/skip.test.mjs",
        )
        code = (
            "import test from 'node:test';\n"
            "test.skip('AC-1 页面在 375px 视口无横向滚动（需要浏览器视口验证）',"
            " () => {});\n"
        )
        stage, node, task = self.stage(
            [code], task=task, files=["tests/skip.test.mjs"])
        result = test_unit.execute_test_unit(
            self.workspace, stage, node, task, timeout=30)
        self.assertTrue(result["ok"], result.get("error"))
        self.assertEqual(result["output"]["passed"], 0)
        self.assertEqual(result["report"]["coverage"][0]["status"], "manual")
        self.assertEqual(result["report"]["uncovered_acceptance"], [])
        self.assertEqual(len(result["output"]["manual_pending"]), 1)
        self.assertIn("等待人工验证", result["output"]["summary"])

    def test_node_all_plain_skip_still_fails_coverage(self):
        task = task_with(
            "两数相加",
            files=["tests/skip.test.mjs"],
            test_runner="node",
            test_command="node --test tests/skip.test.mjs",
        )
        code = (
            "import test from 'node:test';\n"
            "test.skip('AC-1 两数相加', () => {});\n"
        )
        stage, node, task = self.stage(
            [code], task=task, files=["tests/skip.test.mjs"])
        result = test_unit.execute_test_unit(
            self.workspace, stage, node, task, timeout=30)
        self.assertFalse(result["ok"])
        self.assertEqual(result["status"], "FAILED_COVERAGE")

    def test_assemble_stage_scopes_to_task_files(self):
        task = task_with("页面无横向滚动", files=["tests/test_m7.py"])
        code_m7 = (
            "def test_ac1_viewport():\n"
            "    width = len('viewport')\n"
            "    assert width == 8\n"
        )
        code_m2 = (
            "def test_ac1_something():\n"
            "    count = len('other')\n"
            "    assert count == 5\n"
        )
        stage, node, task = self.stage(
            [code_m7, code_m2], task=task,
            files=["tests/test_m7_ac1.py", "tests/test_m2_ac1.py"])
        result = test_unit.assemble_stage(
            self.workspace, stage, task, node)
        self.assertEqual(result["output"]["test_files"],
                         ["tests/test_m7_ac1.py"])
        self.assertEqual(result["output"]["total"], 1)

    # ---------------- 交付清单 ----------------
    def test_deliverable_tests_surfaces_manual_pending(self):
        node = {
            "id": "N9", "name": "移动端适配测试", "kind": "verification",
            "acceptance": ["页面在 375px 视口无横向滚动"],
            "test_report": {
                "summary": {"passed": 0, "failed": 0, "skipped": 1,
                            "collect_errors": 0},
                "cases": [
                    {"id": "test_ac1_case", "acceptance_id": "AC-1",
                     "status": "skipped",
                     "detail": "AC-1 需要 Chrome DevTools 375x667 视口的浏览器端渲染验证"},
                ],
                "coverage": [{"acceptance_id": "AC-1", "status": "manual",
                              "case_id": "test_ac1_case"}],
                "manual_pending": [
                    {"acceptance_id": "AC-1", "case_id": "test_ac1_case",
                     "file": "tests/test_m7_ac1.py",
                     "detail": "AC-1 需要 Chrome DevTools 375x667 视口的浏览器端渲染验证"},
                ],
            },
        }
        tests, acceptance, totals, manual_pending = \
            server._deliverable_tests([node])
        self.assertEqual(totals["manual_pending"], 1)
        self.assertEqual(len(manual_pending), 1)
        self.assertEqual(manual_pending[0]["node_id"], "N9")
        self.assertEqual(tests[0]["manual_pending"][0]["case_id"],
                         "test_ac1_case")
        self.assertTrue(tests[0]["cases"][0]["manual"])
        self.assertEqual(acceptance[0]["status"], "manual")

    def test_deliverable_tests_old_report_fallback(self):
        node = {
            "id": "N9", "name": "移动端适配测试", "kind": "verification",
            "acceptance": ["页面在 375px 视口无横向滚动"],
            "test_report": {
                "summary": {"passed": 0, "failed": 0, "skipped": 1,
                            "collect_errors": 0},
                "cases": [
                    {"id": "test_ac1_case", "acceptance_id": "AC-1",
                     "status": "skipped",
                     "detail": "需要浏览器验证"},
                ],
                "coverage": [{"acceptance_id": "AC-1", "status": "manual",
                              "case_id": "test_ac1_case"}],
            },
        }
        _tests, acceptance, totals, manual_pending = \
            server._deliverable_tests([node])
        self.assertEqual(totals["manual_pending"], 1)
        self.assertEqual(manual_pending[0]["acceptance_id"], "AC-1")
        self.assertEqual(acceptance[0]["status"], "manual")

    def test_scope_rework_does_not_require_rewritten_tests(self):
        self.assertFalse(test_unit._test_generation_requires_change(
            7, [], "同一失败签名连续出现 3 次（test import outside module scope）"))
        self.assertFalse(test_unit._test_generation_requires_change(
            2, [], "测试导入了本模块之外的实现文件"))
        self.assertTrue(test_unit._test_generation_requires_change(
            2, [], "tests/test_m2.py: AssertionError: assert 500 == 200"))


if __name__ == "__main__":
    unittest.main()
