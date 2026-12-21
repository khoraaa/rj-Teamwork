# -*- coding: utf-8 -*-
"""服务器接入回归：统一失败路由写入节点，成功后清掉失败现场。"""
import os
import sys
import tempfile
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
if not os.environ.get("AUTFLOW_DATA_DIR"):
    os.environ["AUTFLOW_DATA_DIR"] = tempfile.mkdtemp(prefix="autflow_route_")

import server  # noqa: E402


class FailureRouteTest(unittest.TestCase):
    def test_test_failure_records_one_route(self):
        engine = server.Engine()
        node = {
            "id": "N7", "kind": "verification", "role": "tester",
            "status": "RUNNING", "logs": [], "attempts": [{"result": "running"}],
            "deps": ["N6"], "test_phase": "run",
        }
        impl = {"id": "N6", "kind": "implementation", "status": "SUCCESS",
                "logs": [], "deps": [], "attempts": []}
        engine.run = {
            "run_id": "RUN-ROUTE", "status": "RUNNING", "elapsed": 1.0,
            "nodes": {"N7": node, "N6": impl}, "events": [], "edges": [],
            "tasks": [{"id": "T2", "kind": "verification",
                       "files": ["tests/test_notes.py"]}],
        }
        result = server.AgentResult.failure(
            server.make_error("FAILED_ASSERTION", "expected 200"),
            output={"output_tail": "AssertionError: expected 200",
                    "test_report": {
                        "failure_owner": "implementation",
                        "failure_signature": "AssertionError: expected 200",
                    }})
        engine._handle_test_failure(node, result)
        self.assertEqual(node["status"], "PENDING")
        self.assertEqual(node["failure_route"]["action"],
                         "implementation_rollback")
        self.assertEqual(node["failure_route"]["reason"], "implementation")
        self.assertEqual(node["rollback_count"], 1)
        self.assertEqual(impl["status"], "READY")

    def test_success_clears_failure_state_but_keeps_audit_history(self):
        engine = server.Engine()
        node = {
            "id": "N7", "kind": "verification", "role": "tester",
            "status": "RUNNING", "logs": [], "attempts": [],
            "duration": 0.0, "message": "",
            "rework_context": "old failure", "test_feedback": "old",
            "test_gen_retries": 2, "rollback_count": 3,
            "failure_owner_history": [{"owner": "test", "signature": "x"}],
            "diagnosis": {"title": "old"}, "failure_route": {"action": "human"},
            "rework": {"note": "old", "round": 2},
            "rework_history": [{"count": 1}],
            "rollback_history": [{"count": 1}],
        }
        with mock.patch.object(engine, "_materialize", lambda n: None), \
                mock.patch.object(engine, "_record_code_candidate", lambda n: None), \
                mock.patch.object(engine, "_review_required", lambda n: False):
            engine._succeed(node, "测试通过")
        self.assertEqual(node["status"], "SUCCESS")
        self.assertEqual(node["failure_owner_history"], [])
        self.assertEqual(node["failure_route"], {})
        self.assertEqual(node["diagnosis"], {})
        self.assertEqual(node["test_gen_retries"], 0)
        self.assertEqual(node["rollback_count"], 0)
        self.assertEqual(node["rework"], {})
        self.assertEqual(node["rework_context"], "")
        self.assertEqual(node["rework_history"], [{"count": 1}])
        self.assertEqual(node["rollback_history"], [{"count": 1}])


if __name__ == "__main__":
    unittest.main(verbosity=2)
