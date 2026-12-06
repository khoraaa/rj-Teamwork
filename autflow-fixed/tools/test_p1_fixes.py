# -*- coding: utf-8 -*-
"""P1 修复回归：请求体中文编码 + run 级状态重算。"""
import io
import json
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import server


class BodyDecodeTest(unittest.TestCase):
    def body_of(self, raw, ctype="application/json"):
        handler = object.__new__(server.Handler)
        handler.headers = {"Content-Length": str(len(raw)), "Content-Type": ctype}
        handler.rfile = io.BytesIO(raw)
        return handler._body()

    def test_utf8_comment_survives(self):
        value = {"node_ids": ["N1"], "action": "approve", "by": "运维", "comment": "放行验证归类"}
        raw = json.dumps(value, ensure_ascii=False).encode("utf-8")
        self.assertEqual(self.body_of(raw)["comment"], value["comment"])

    def test_gbk_body_falls_back(self):
        value = {"node_ids": ["N1"], "comment": "中文意见"}
        raw = json.dumps(value, ensure_ascii=False).encode("gbk")
        self.assertEqual(self.body_of(raw)["comment"], value["comment"])

    def test_declared_charset_wins(self):
        value = {"comment": "charset"}
        raw = json.dumps(value, ensure_ascii=False).encode("gbk")
        out = self.body_of(raw, "application/json; charset=gbk")
        self.assertEqual(out["comment"], "charset")

    def test_garbage_returns_empty(self):
        self.assertEqual(self.body_of(b"\xff\xfe\x00bad"), {})


class RunStatusSyncTest(unittest.TestCase):
    def engine_with(self, *statuses):
        engine = object.__new__(server.Engine)
        engine.run = {"status": "WAITING_HUMAN",
                      "nodes": {"N%d" % i: {"id": "N%d" % i, "status": s}
                                for i, s in enumerate(statuses)}}
        engine.run["nodes"]["N0"] = {"id": "N0", "status": statuses[0]}
        engine._ensure_loop = lambda: None
        return engine

    def test_review_wins_over_human(self):
        engine = self.engine_with("WAITING_REVIEW", "WAITING_HUMAN")
        engine._sync_run_status()
        self.assertEqual(engine.run["status"], "WAITING_REVIEW")

    def test_human_when_no_review(self):
        engine = self.engine_with("BLOCKED", "WAITING_HUMAN")
        engine._sync_run_status()
        self.assertEqual(engine.run["status"], "WAITING_HUMAN")

    def test_back_to_running_when_waiting_cleared(self):
        engine = self.engine_with("SUCCESS", "RUNNING")
        engine._sync_run_status()
        self.assertEqual(engine.run["status"], "RUNNING")


if __name__ == "__main__":
    unittest.main(verbosity=2)