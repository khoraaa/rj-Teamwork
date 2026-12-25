# -*- coding: utf-8 -*-
"""统一失败路由表的纯函数回归。"""
import os
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import failure_policy  # noqa: E402


def decide(**overrides):
    data = {
        "error_code": "FAILED_ASSERTION",
        "category": "IMPLEMENTATION_ERROR",
        "owner": "implementation",
        "owner_uncertain": False,
        "frozen_locked": False,
        "frozen_repairable": False,
        "entrypoint_repair": False,
        "diag_class": "ASSERTION_MISMATCH",
        "diag_title": "断言失败",
        "signature": "AssertionError: expected 200",
        "history": [],
        "same_limit": 3,
        "test_retries": 0,
        "test_limit": 2,
        "rollbacks": 0,
        "rollback_limit": 2,
        "rollback_target": "N1",
        "frozen_repairs": 0,
    }
    data.update(overrides)
    return failure_policy.decide_test_failure(**data)


class FailurePolicyTest(unittest.TestCase):
    def test_agent_non_retryable_goes_human_without_counting(self):
        result = failure_policy.decide_agent_failure(
            retryable=False, retry_count=1, max_retries=2)
        self.assertEqual(result["action"], "human")
        self.assertEqual(result["reason"], "non_retryable")
        self.assertEqual(result["retry_count"], 1)

    def test_agent_retry_and_limit(self):
        retry = failure_policy.decide_agent_failure(
            retryable=True, retry_count=1, max_retries=2)
        self.assertEqual(retry["action"], "retry")
        self.assertEqual(retry["retry_count"], 2)
        limit = failure_policy.decide_agent_failure(
            retryable=True, retry_count=2, max_retries=2)
        self.assertEqual(limit["action"], "human")
        self.assertEqual(limit["reason"], "retry_limit")
        self.assertEqual(limit["retry_count"], 3)

    def test_task_conflict_goes_human(self):
        result = decide(category="TASK_CONFLICT", error_code="FAILED_TEST")
        self.assertEqual(result["action"], "human")
        self.assertEqual(result["reason"], "task_conflict")

    def test_environment_holds_without_auto_rollback(self):
        result = decide(error_code="FAILED_ENV", owner="test",
                        category="ENVIRONMENT_ERROR")
        self.assertEqual(result["action"], "human")
        self.assertEqual(result["reason"], "environment")

    def test_owner_uncertain_goes_human_and_restores_frozen_phase(self):
        result = decide(owner="test", owner_uncertain=True,
                        frozen_locked=True)
        self.assertEqual(result["action"], "human")
        self.assertEqual(result["reason"], "owner_uncertain")
        self.assertTrue(result["restore_approved"])

    def test_frozen_assertion_with_test_owner_goes_human(self):
        result = decide(owner="test", frozen_locked=True,
                        frozen_repairable=False, error_code="FAILED_TEST")
        self.assertEqual(result["action"], "human")
        self.assertEqual(result["reason"], "frozen_unattributable")
        self.assertEqual(result["owner"], "test")

    def test_frozen_assertion_with_implementation_owner_still_rolls_back(self):
        result = decide(owner="implementation", frozen_locked=True,
                        error_code="FAILED_ASSERTION")
        self.assertEqual(result["action"], "implementation_rollback")
        self.assertEqual(result["owner"], "implementation")
        self.assertEqual(result["rollbacks"], 1)

    def test_frozen_test_error_goes_human(self):
        result = decide(owner="test", frozen_locked=True,
                        frozen_repairable=False, error_code="FAILED_TEST",
                        diag_class="TEST_CODE_ERROR")
        self.assertEqual(result["action"], "human")
        self.assertEqual(result["reason"], "frozen_unattributable")

    def test_frozen_entrypoint_mismatch_goes_human_without_rewrite(self):
        result = decide(owner="test", frozen_locked=True,
                        entrypoint_repair=True, frozen_repairs=0,
                        error_code="FAILED_IMPORT",
                        diag_class="TEST_CODE_ERROR")
        self.assertEqual(result["action"], "human")
        self.assertEqual(result["reason"], "frozen_unattributable")
        self.assertTrue(result["restore_approved"])
        self.assertNotIn("frozen_repairs", result)

    def test_frozen_repairable_flag_cannot_bypass_readonly(self):
        result = decide(owner="test", frozen_locked=True,
                        frozen_repairable=True,
                        entrypoint_repair=True,
                        error_code="FAILED_IMPORT",
                        diag_class="TEST_CODE_ERROR")
        self.assertEqual(result["action"], "human")
        self.assertEqual(result["reason"], "frozen_unattributable")

    def test_same_signature_opens_circuit(self):
        history = [{"signature": "same"}, {"signature": "same"},
                   {"signature": "same"}]
        result = decide(signature="same", history=history, owner="implementation")
        self.assertEqual(result["action"], "human")
        self.assertEqual(result["reason"], "same_signature")
        self.assertEqual(result["same_count"], 3)
        self.assertTrue(result["circuit"])

    def test_test_rewrite_limit_records_next_count(self):
        result = decide(owner="test", error_code="FAILED_TEST",
                        test_retries=2, diag_title="测试代码错误")
        self.assertEqual(result["action"], "human")
        self.assertEqual(result["reason"], "test_limit")
        self.assertEqual(result["test_retries"], 3)

    def test_implementation_rollback_limit_records_next_count(self):
        first = decide(rollbacks=0)
        self.assertEqual(first["action"], "implementation_rollback")
        self.assertEqual(first["rollbacks"], 1)
        last = decide(rollbacks=2)
        self.assertEqual(last["action"], "human")
        self.assertEqual(last["reason"], "rollback_limit")
        self.assertEqual(last["rollbacks"], 3)

    def test_test_timeout_with_test_owner_rewrites_test(self):
        result = decide(error_code="FAILED_TIMEOUT", owner="test",
                        category="TEST_ERROR")
        self.assertEqual(result["action"], "test_rewrite")
        self.assertEqual(result["test_retries"], 1)

    def test_no_rollback_target_goes_human(self):
        result = decide(rollback_target="")
        self.assertEqual(result["action"], "human")
        self.assertEqual(result["reason"], "no_rollback_target")


if __name__ == "__main__":
    unittest.main(verbosity=2)
