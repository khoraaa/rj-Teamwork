# -*- coding: utf-8 -*-
"""AutoFlow 的统一失败路由表。

这里只做一件事：根据已经收集到的失败证据，给出唯一的下一步动作。
server.py、测试执行器和前端诊断都应当读取同一份路由结果，而不是各自
再拼一遍“该重试测试 / 回退实现 / 转人工”的条件。

路由是纯函数，不导入 server，也不修改节点或磁盘，便于单测和回放。
"""

from __future__ import annotations

from typing import Any, Dict, Iterable


HUMAN_GATE = {"format": "pass", "compile": "skip", "review": "fail",
              "human": "pending"}


def same_signature_count(history: Iterable[Dict[str, Any]], signature: str,
                         limit: int = 3) -> int:
    """与当前实现保持一致：只看最近 limit 条失败记录里相同签名的数量。"""
    if not signature:
        return 0
    window = list(history or [])[-max(1, int(limit or 3)):]
    return sum(1 for item in window
               if isinstance(item, dict)
               and str(item.get("signature") or "") == str(signature))


def decide_agent_failure(
    *,
    retryable: bool = True,
    retry_count: int = 0,
    max_retries: int = 2,
) -> Dict[str, Any]:
    """Agent/平台类失败的统一路由：自动重试或转人工。"""
    current = int(retry_count or 0)
    if not retryable:
        return {"action": "human", "reason": "non_retryable",
                "retry_count": current, "gate": None}
    next_count = current + 1
    if next_count <= int(max_retries if max_retries is not None else 2):
        return {"action": "retry", "reason": "retry",
                "retry_count": next_count, "gate": None}
    return {"action": "human", "reason": "retry_limit",
            "retry_count": next_count, "gate": None}


def decide_test_failure(
    *,
    error_code: str,
    category: str,
    owner: str,
    owner_uncertain: bool,
    frozen_locked: bool,
    frozen_repairable: bool,
    entrypoint_repair: bool,
    diag_class: str,
    diag_title: str,
    signature: str,
    history: Iterable[Dict[str, Any]],
    same_limit: int = 3,
    test_retries: int = 0,
    test_limit: int = 2,
    rollbacks: int = 0,
    rollback_limit: int = 2,
    rollback_target: str = "",
    frozen_repairs: int = 0,
) -> Dict[str, Any]:
    """返回唯一的失败处理动作。

    action 的取值：
      * human                   转人工，不再自动修复
      * test_rewrite            只重写测试
      * implementation_rollback 回退到实现节点并定向重写
    reason 是机器可读的原因码，message 是给日志/界面的说明。
    """
    code = str(error_code or "").upper()
    owner = str(owner or "")
    category = str(category or "")
    signature = str(signature or "")
    same_limit = max(1, int(same_limit or 3))
    same_count = same_signature_count(history, signature, same_limit)

    def human(reason: str, message: str, *, circuit: bool = False,
              restore_approved: bool = False) -> Dict[str, Any]:
        return {
            "action": "human",
            "reason": reason,
            "message": message,
            "owner": owner,
            "gate": dict(HUMAN_GATE),
            "circuit": circuit,
            "restore_approved": restore_approved,
            "same_count": same_count,
            "signature": signature,
            "category": category,
        }

    # 1. 任务边界本身冲突：自动修复只会制造二次冲突。
    if category == "TASK_CONFLICT" or code == "TASK_CONFLICT":
        return human(
            "task_conflict",
            "契约判定任务冲突（%s），需要调整任务边界或验收归属，已转人工"
            % signature,
        )

    # 2. 环境/报告缺失没有安全的实现回退目标。
    if code in ("FAILED_ENV", "FAILED_REPORT_MISSING"):
        return human("environment", "", restore_approved=False)

    # 3. 证据不足时不能猜归属。
    if owner_uncertain:
        return human(
            "owner_uncertain",
            "测试失败但无法可靠判定归属（%s），已转人工确认" % signature,
            restore_approved=bool(frozen_locked),
        )

    # 4. 冻结测试的入口假设错了：只允许测试生成器按真实接口重写。
    if (frozen_locked and entrypoint_repair and owner == "test"
            and code in ("FAILED_TEST", "FAILED_IMPORT")):
        next_repairs = int(frozen_repairs or 0) + 1
        if next_repairs > 2:
            result = human(
                "entrypoint_limit",
                "冻结测试入口修复已达上限（%s），已转人工" % signature,
                circuit=True,
                restore_approved=True,
            )
            result["frozen_repairs"] = next_repairs
            return result
        return {
            "action": "test_rewrite",
            "reason": "entrypoint",
            "message": "",
            "owner": "test",
            "gate": {},
            "circuit": False,
            "restore_approved": False,
            "same_count": same_count,
            "signature": signature,
            "category": category,
            "test_retries": 0,
            "frozen_repairs": next_repairs,
            "frozen_repair": True,
        }

    # 5. 同签名反复出现：没有新证据的自动重试只会放大成本。
    if same_count >= same_limit:
        return human(
            "same_signature",
            "同一失败签名连续出现 %d 次（%s），已熔断转人工"
            % (same_count, signature),
            circuit=True,
            restore_approved=bool(frozen_locked),
        )

    # 6. 冻结测试的断言不通过，是“实现没满足验收”的典型证据。
    if (frozen_locked and not frozen_repairable
            and code in ("FAILED_TEST", "FAILED_ASSERTION", "FAILED_COVERAGE")
            and diag_class == "ASSERTION_MISMATCH"):
        owner = "implementation"

    # 7. 冻结测试明确归因给测试、但测试不可重写：转人工。
    if frozen_locked and not frozen_repairable and owner != "implementation":
        return human(
            "frozen_unattributable",
            "冻结测试失败但无法归因到实现（%s），测试不可自动重写，已转人工"
            % signature,
            restore_approved=True,
        )

    # 8. 只重写测试的分支。
    test_route = (
        owner == "test"
        or (code in ("FAILED_TEST", "FAILED_COVERAGE")
            and owner != "implementation")
        or (code == "FAILED_TIMEOUT" and owner == "test")
    )
    if test_route:
        next_retries = int(test_retries or 0) + 1
        if next_retries > int(test_limit if test_limit is not None else 2):
            result = human(
                "test_limit",
                "连续 %d 次测试代码出错（%s：%s），已转人工"
                % (next_retries, diag_title or "测试代码错误", signature),
                circuit=True,
                restore_approved=bool(frozen_locked),
            )
            result["test_retries"] = next_retries
            return result
        return {
            "action": "test_rewrite",
            "reason": "test",
            "message": "",
            "owner": "test",
            "gate": {},
            "circuit": False,
            "restore_approved": False,
            "same_count": same_count,
            "signature": signature,
            "category": category,
            "test_retries": next_retries,
            "frozen_repair": bool(frozen_repairable),
        }

    # 9. 实现回退分支。
    next_rollbacks = int(rollbacks or 0) + 1
    if next_rollbacks > int(rollback_limit if rollback_limit is not None else 2):
        result = human(
            "rollback_limit",
            "连续回退 %d 次（%s），已触发熔断"
            % (next_rollbacks, signature),
            circuit=True,
            restore_approved=False,
        )
        result["rollbacks"] = next_rollbacks
        return result
    if not rollback_target:
        return human("no_rollback_target",
                     "断言失败但找不到可回退的实现节点",
                     restore_approved=False)
    return {
        "action": "implementation_rollback",
        "reason": "implementation",
        "message": "",
        "owner": "implementation",
        "gate": {},
        "circuit": False,
        "restore_approved": False,
        "same_count": same_count,
        "signature": signature,
        "category": category,
        "rollbacks": next_rollbacks,
    }
