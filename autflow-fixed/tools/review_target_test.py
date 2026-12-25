#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""评审意见的文件所有者决定退回目标，而不是按落盘文件最多的节点猜。"""

import os
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import server


class StubEngine:
    _default_return_target = server.Engine._default_return_target
    _scope_review_context = staticmethod(server.Engine._scope_review_context)
    _retry_evidence = server.Engine._retry_evidence

    def __init__(self, nodes, tasks):
        self.run = {"nodes": nodes}
        self.tasks = tasks

    def _is_code_review_node(self, node):
        return True

    def _task_of(self, node):
        return self.tasks.get(node.get("id"), {})


def node(node_id, files):
    return {"id": node_id, "files": [{"path": path} for path in files]}


class ReviewTargetTest(unittest.TestCase):
    def setUp(self):
        self.nodes = {
            "N7": node("N7", ["docs/design-m1.md"]),
            "N9": node("N9", ["src/m1/service.py", "src/m1/models.py"]),
            "N10": node("N10", ["src/api/m1.py"]),
            "N12": {"id": "N12", "deps": ["N11"]},
        }
        self.tasks = {
            "N7": {"files": ["docs/design-m1.md"]},
            "N9": {"files": ["src/m1/service.py", "src/m1/models.py"]},
            "N10": {"files": ["src/api/m1.py"]},
        }

    def target(self, findings):
        engine = StubEngine(self.nodes, self.tasks)
        review = {"id": "N12", "ai_report": {
            "reviewed": {"nodes": ["N7", "N9", "N10"]},
            "findings": findings,
        }}
        return engine._default_return_target(review)

    def test_critical_finding_returns_to_api_owner(self):
        self.assertEqual("N10", self.target([
            {"file": "src/api/m1.py", "severity": "critical"},
            {"file": "docs/design-m1.md", "severity": "high"},
            {"file": "src/m1/service.py", "severity": "high"},
        ]))

    def test_tie_prefers_earliest_reviewed_owner(self):
        self.assertEqual("N7", self.target([
            {"file": "docs/design-m1.md", "severity": "high"},
            {"file": "src/m1/service.py", "severity": "high"},
        ]))

    def test_no_owner_finding_falls_back_to_largest_implementer(self):
        self.assertEqual("N9", self.target([]))

    def test_retry_evidence_drops_out_of_scope_review_files(self):
        engine = StubEngine(self.nodes, self.tasks)
        node = {
            "id": "N9",
            "message": "重试失败，涉及 src/api/m1.py 的问题未解决",
            "rework_context": (
                "[阻断] src/api/m1.py 第 16 行 session_id 必须改为 sid\n"
                "[严重] docs/design-m1.md 需要更新\n"
                "[严重] src/m1/service.py 第 169 行需要复用 api 处理逻辑\n"
            ),
            "logs": ["✗ 执行器 未通过：src/api/m1.py 不在本任务允许写入的路径内"],
        }
        evidence = engine._retry_evidence(node, "只处理本任务文件")
        self.assertIn("src/m1/service.py", evidence)
        self.assertNotIn("src/api/m1.py", evidence)
        self.assertNotIn("docs/design-m1.md", evidence)


if __name__ == "__main__":
    unittest.main()
