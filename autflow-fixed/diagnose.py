# -*- coding: utf-8 -*-
"""运行级问题诊断与问题台账。

设计目标（适合 AutoFlow 的轻量落地）：
- 只读诊断，不修改工作区、不触发模型调用、不自动修复；
- 把分散在运行状态、节点诊断、测试报告、契约、交付清单里的异常
  汇总成可读的“问题卡片”，并给出下一步建议；
- 用 fingerprint 做问题台账，并借鉴“证据核销”思路：
  open → 修复中(fixed) → 已核销(closed)；
  修复失败仍存在记 unresolved，已核销又出现记 regressed。
  问题从诊断列表消失不等于已解决，必须拿到本次运行的客观证据
  （节点成功、新鲜通过的测试报告、有效且冻结的契约、运行成功等）才关单。
"""

import hashlib
import json
import os
import re
import threading
import time

import contract as contract_mod

LEDGER_VERSION = 2
LEDGER_REL = os.path.join(".autflow", "diagnosis.json")
_LEDGER_LOCK = threading.Lock()
ACTIVE_STATUSES = ("open", "unresolved", "regressed")
CLOSED_STATUSES = ("closed", "resolved")

SEVERITY_RANK = {"critical": 0, "warning": 1, "info": 2}
CATEGORY_LABELS = {
    "contract": "规范契约",
    "node": "节点阻塞",
    "retry": "重复失败",
    "test": "测试证据",
    "acceptance": "验收覆盖",
    "deliverable": "交付成果",
    "run": "运行状态",
}
NODE_STATUS_TITLES = {
    "FAILED": "执行失败",
    "WAITING_HUMAN": "等待人工处理",
    "WAITING_REVIEW": "等待人工审核",
    "CANCELLED": "已取消",
    "UNCERTAIN": "状态待确认",
    "BLOCKED": "被阻塞",
}
TASK_NODE_STATUSES = ("FAILED", "WAITING_HUMAN", "WAITING_REVIEW",
                      "CANCELLED", "UNCERTAIN", "BLOCKED")


def _now_iso(now=None):
    if now:
        return str(now)
    return time.strftime("%Y-%m-%dT%H:%M:%S%z")


def _clip(value, limit=300):
    text = re.sub(r"\s+", " ", str(value or "")).strip()
    if len(text) > limit:
        return text[:max(0, limit - 1)] + "…"
    return text


def _node_num(node_id):
    m = re.search(r"(\d+)", str(node_id or ""))
    return int(m.group(1)) if m else 0


def _node_label(node):
    nid = str(node.get("id") or "?")
    name = _clip(node.get("name") or node.get("title") or "", 32)
    return "%s（%s）" % (nid, name) if name else nid


def _node_diagnosis(node):
    diag = node.get("diagnosis")
    if isinstance(diag, dict) and diag:
        return diag
    attempts = node.get("attempts")
    if isinstance(attempts, list):
        for item in reversed(attempts):
            if isinstance(item, dict):
                found = item.get("diagnosis")
                if isinstance(found, dict) and found:
                    return found
    return {}


def _finding(category, severity, title, detail="", suggestion="", node_id="",
             evidence="", error_code="", **extra):
    item = {
        "category": category,
        "severity": severity,
        "title": str(title or ""),
        "detail": _clip(detail, 500),
        "suggestion": _clip(suggestion, 400),
        "node_id": str(node_id or ""),
        "evidence": _clip(evidence, 300),
        "error_code": str(error_code or ""),
    }
    item.update(extra)
    return item


def _fingerprint(finding):
    # 节点类问题按“节点 + 状态标题 + 错误码”归并；契约错误需要保留具体
    # 错误文本，否则多条不同的契约错误会被错误地合并成一条。
    key = "|".join([
        str(finding.get("category") or ""),
        str(finding.get("node_id") or ""),
        str(finding.get("title") or ""),
        str(finding.get("error_code") or ""),
    ])
    if finding.get("category") == "contract":
        key += "|" + str(finding.get("detail") or "")
    return hashlib.sha1(key.encode("utf-8")).hexdigest()[:16]


def _attempt_of(node):
    attempts = (node or {}).get("attempts")
    if isinstance(attempts, list):
        return len(attempts)
    try:
        return int(attempts or 0)
    except (TypeError, ValueError):
        return 0


def _report_failed(report):
    totals = (report or {}).get("totals") or (report or {}).get("summary") or {}
    try:
        return int(totals.get("failed") or 0) + int(totals.get("collect_errors") or 0)
    except (TypeError, ValueError):
        return 1


def _verify_closure(finding, run_id, run_obj, node_map, contract_obj,
                    contract_errors, deliverable, run_findings):
    """判断一个已经从诊断列表消失的问题能否凭客观证据核销。

    返回 (是否核销, 证据/未核销原因)。
    """
    category = str(finding.get("category") or "")
    node_id = str(finding.get("node_id") or "")
    if node_id:
        node = node_map.get(node_id) or {}
        status = str(node.get("status") or "")
        if status != "SUCCESS":
            return False, "节点 %s 当前状态为 %s，尚未成功" % (node_id, status or "缺失")
        needs_report = (category in ("test", "acceptance")
                        or node.get("kind") == "verification"
                        or bool(node.get("test_files")))
        uncovered = node.get("uncovered_acceptance")
        if isinstance(uncovered, list) and uncovered:
            return False, "节点 %s 已成功，但仍有 %d 条验收未覆盖" % (
                node_id, len(uncovered))
        report = node.get("test_report")
        if isinstance(report, dict) and report:
            fresh = contract_mod.fresh_report(report, run_id, node_id, _attempt_of(node))
            if fresh and _report_failed(report) > 0:
                return False, "节点 %s 的当前测试报告仍有失败" % node_id
            if needs_report and not fresh:
                return False, "节点 %s 的测试报告不属于当前运行/尝试" % node_id
            if needs_report:
                return True, "节点 %s 已成功，当前测试报告通过" % node_id
        elif needs_report:
            return False, "节点 %s 已成功，但缺少当前测试报告作为客观证据" % node_id
        return True, "节点 %s 已成功且无阻塞" % node_id
    if category == "contract":
        if not isinstance(contract_obj, dict):
            return False, "契约仍缺失或格式非法"
        errors = (contract_errors if isinstance(contract_errors, list)
                  else contract_mod.validate_contract(contract_obj))
        if errors:
            return False, "契约仍有 %d 条校验错误" % len(errors)
        if str(contract_obj.get("status") or "") != "frozen":
            return False, "契约尚未冻结"
        return True, "契约文件存在、校验通过且已冻结"
    if category == "run":
        status = str((run_obj or {}).get("status") or "")
        title = str(finding.get("title") or "")
        fp = finding.get("fingerprint")
        if fp and any(_fingerprint(item) == fp for item in (run_findings or [])):
            return False, "运行状态问题仍然存在"
        if title == "运行显示成功但仍有未完成节点" and status != "SUCCESS":
            return False, "运行已不是成功状态，不能用状态变化代替修复"
        return True, "运行状态与节点状态检查通过"
    if category in ("deliverable", "acceptance"):
        status = str((run_obj or {}).get("status") or "")
        if status != "SUCCESS":
            return False, "运行尚未成功，交付缺口无法核验"
        if not isinstance(deliverable, dict):
            return False, "交付清单尚未生成"
        fp = finding.get("fingerprint")
        if fp and any(_fingerprint(item) == fp
                      for item in _deliverable_findings(deliverable, run_obj)):
            return False, "交付缺口仍然存在"
        return True, "运行成功且交付检查未再检出该缺口"
    return False, "没有可用于核验的客观证据"


def _fix_actions(finding, node, run_obj):
    """给问题卡片附上可执行动作（沿用现有 retry_node 接口，不自动执行）。"""
    if not isinstance(node, dict):
        return []
    if str((run_obj or {}).get("status") or "") in ("SUCCESS", "FAILED", "CANCELLED"):
        return []
    if str(node.get("status") or "") not in ("FAILED", "WAITING_HUMAN"):
        return []
    category = str(finding.get("category") or "")
    node_id = str(finding.get("node_id") or "")
    if not node_id or category not in ("node", "retry", "test", "acceptance"):
        return []
    evidence = _clip(
        finding.get("evidence") or node.get("message")
        or finding.get("detail") or "请按诊断建议修复后重新执行。", 400)
    actions = [{
        "type": "retry",
        "label": "带证据重试",
        "node_id": node_id,
        "feedback": evidence,
        "rollback": False,
    }]
    if node.get("rollback_to"):
        actions.append({
            "type": "rollback",
            "label": "回退到编码",
            "node_id": node_id,
            "feedback": "回到编码环节重试。" + evidence,
            "rollback": True,
        })
    return actions


def _workspace_exists(workspace):
    return bool(workspace and os.path.isdir(workspace))


def _contract_path(workspace):
    return os.path.join(workspace, ".autflow", "contract.json")


def _has_task_nodes(nodes):
    for node in nodes:
        if isinstance(node, dict) and node.get("task_id"):
            return True
    return False


def _contract_findings(contract_obj, contract_errors, nodes, workspace, run_obj):
    findings = []
    path = _contract_path(workspace) if workspace else ""
    exists = bool(path and os.path.isfile(path))
    if isinstance(contract_errors, list):
        errors = [str(x) for x in contract_errors if str(x).strip()]
        for error in errors[:10]:
            findings.append(_finding(
                "contract", "critical", "契约校验失败", error,
                "修复契约字段并重新冻结；新运行在启动前必须通过契约校验。",
                evidence=os.path.relpath(path, workspace) if exists else ""))
        if len(errors) > 10:
            findings.append(_finding(
                "contract", "critical", "契约还有更多校验错误",
                "共有 %d 条校验错误，这里只展示前 10 条。" % len(errors),
                "按规范契约.md 的字段与引用规则逐项修复。"))
        return findings
    if contract_obj is None:
        if _workspace_exists(workspace) and _has_task_nodes(nodes):
            findings.append(_finding(
                "contract", "warning", "缺少项目契约",
                "该运行没有 .autflow/contract.json，无法校验任务写入范围、"
                "导入边界、测试层级与验收归属。",
                "重新生成并启动新运行以生成冻结契约；旧运行结果只适合作为参考。"))
        return findings
    if not isinstance(contract_obj, dict):
        findings.append(_finding(
            "contract", "critical", "契约格式非法", "契约根节点必须是 JSON 对象。",
            "重新生成契约文件。"))
        return findings
    status = str(contract_obj.get("status") or "")
    if status in ("draft", "validated"):
        findings.append(_finding(
            "contract", "warning", "契约尚未冻结",
            "当前契约状态为 %s；项目任务应在 frozen 契约下运行。" % status,
            "在启动前完成契约校验并冻结契约。"))
    errors = contract_mod.validate_contract(contract_obj)
    for error in errors[:10]:
        findings.append(_finding(
            "contract", "critical", "契约校验失败", str(error),
            "修复契约字段并重新冻结。",
            evidence=os.path.relpath(path, workspace) if exists else ""))
    if len(errors) > 10:
        findings.append(_finding(
            "contract", "critical", "契约还有更多校验错误",
            "共有 %d 条校验错误，这里只展示前 10 条。" % len(errors),
            "按规范契约.md 的字段与引用规则逐项修复。"))
    return findings


def _node_suggestion(node, diag, severity):
    status = str(node.get("status") or "")
    if status == "FAILED":
        advice = _clip(diag.get("advice") or "", 400)
        return advice or "查看节点详情与日志，按诊断证据修复后重试。"
    if status == "WAITING_HUMAN":
        return "查看节点详情中的人工处理原因；若属于实现/测试契约问题，"
        "优先修复后回退重试；确认无法自动修复时再跳过或人工处理。"
    if status == "WAITING_REVIEW":
        return "在节点详情或运行产物中查看评审/测试证据，并完成人工审核决定。"
    if status == "CANCELLED":
        return "本次运行已取消；需要时重新启动运行。"
    if status == "UNCERTAIN":
        return "服务可能中断后进入待核对状态；检查节点产物后继续或重新运行。"
    if status == "BLOCKED":
        return "先处理导致阻塞的上游节点或人工事项。"
    return "查看节点详情中的证据与日志。"


def _node_findings(run_id, node):
    findings = []
    if not isinstance(node, dict):
        return findings
    nid = str(node.get("id") or "")
    status = str(node.get("status") or "")
    label = _node_label(node)
    msg = _clip(node.get("message") or "", 500)
    diag = _node_diagnosis(node)
    if status in TASK_NODE_STATUSES:
        severity = "warning" if status in ("WAITING_HUMAN", "WAITING_REVIEW") else "critical"
        title = "节点 %s %s" % (label, NODE_STATUS_TITLES.get(status, status))
        detail = _clip(diag.get("cause") or diag.get("title") or msg or "", 500)
        evidence = _clip(diag.get("evidence") or msg or "", 300)
        error_code = str(node.get("error_code") or diag.get("error_code") or
                         diag.get("class") or "")
        findings.append(_finding(
            "node", severity, title, detail, _node_suggestion(node, diag, severity),
            node_id=nid, evidence=evidence, error_code=error_code))
    retry_unchanged = int(node.get("retry_unchanged") or 0)
    rollback_count = int(node.get("rollback_count") or 0)
    if retry_unchanged >= 2 and status not in ("SUCCESS", "PENDING", "RUNNING", "SKIPPED"):
        findings.append(_finding(
            "retry", "critical", "节点 %s 重复失败且未变化" % label,
            "已连续 %d 轮检测到相同失败签名，继续原样重试很可能无效。" % retry_unchanged,
            "先修改实现或测试契约，再重试；必要时换模型或转人工处理。",
            node_id=nid, evidence=msg, error_code="RETRY_UNCHANGED"))
    elif rollback_count >= 2 and status not in ("SUCCESS", "PENDING", "RUNNING", "SKIPPED"):
        findings.append(_finding(
            "retry", "warning", "节点 %s 已多次回退" % label,
            "该节点已回退 %d 次，说明同一处失败反复出现。" % rollback_count,
            "检查回退目标是否真正修改了失败证据对应的文件，而不是只重跑。",
            node_id=nid, evidence=msg, error_code="ROLLBACK_REPEAT"))
    report = node.get("test_report")
    if isinstance(report, dict) and report:
        attempt = _attempt_of(node)
        if not contract_mod.fresh_report(report, run_id, nid, attempt):
            findings.append(_finding(
                "test", "warning", "节点 %s 的测试报告缺少本次运行的出处" % label,
                "测试报告没有记录当前运行 %s / 节点 %s / 第 %s 次尝试，"
                "或记录不匹配，不能作为通过依据。" % (run_id or "?", nid or "?", attempt or "?"),
                "重新运行该节点的测试，生成当前尝试的新报告；旧运行未记录出处时请以最新结果为准。",
                node_id=nid,
                evidence="report.run_id=%s report.node_id=%s report.attempt=%s" % (
                    report.get("run_id"), report.get("node_id"), report.get("attempt")),
                error_code="STALE_REPORT"))
        else:
            totals = report.get("totals") or report.get("summary") or {}
            failed = int(totals.get("failed") or 0) + int(totals.get("collect_errors") or 0)
            if failed > 0:
                cases = report.get("cases") or report.get("tests") or []
                bad = []
                if isinstance(cases, list):
                    for case in cases:
                        if not isinstance(case, dict):
                            continue
                        if str(case.get("status") or "").lower() in (
                                "failed", "error", "collect_error"):
                            bad.append(str(case.get("id") or case.get("case_id") or
                                           case.get("name") or "?"))
                findings.append(_finding(
                    "test", "critical", "节点 %s 的测试未通过" % label,
                    "报告中有 %d 项失败/收集错误。" % failed,
                    "查看节点详情或测试报告中的失败用例；修复实现或测试后重试。",
                    node_id=nid, evidence=", ".join(bad[:5]), error_code="TEST_FAILED"))
    uncovered = node.get("uncovered_acceptance")
    if isinstance(uncovered, list) and uncovered:
        findings.append(_finding(
            "acceptance", "warning", "节点 %s 有验收条款未覆盖" % label,
            "未覆盖：%s" % "、".join(str(x) for x in uncovered[:10]),
            "在契约允许的测试文件中补充断言，让每个验收条款都有对应用例。",
            node_id=nid, evidence="", error_code="UNCOVERED_ACCEPTANCE"))
    if _workspace_exists(node.get("_workspace")):
        # 该字段只由 build_diagnosis 注入，用于检查测试文件是否仍在工作区。
        test_files = node.get("test_files")
        if isinstance(test_files, list):
            missing = []
            for rel in test_files:
                if _file_exists(node.get("_workspace"), str(rel)):
                    continue
                missing.append(str(rel))
            if missing:
                findings.append(_finding(
                    "test", "warning", "节点 %s 的测试文件不在工作区" % label,
                    "缺失：%s" % "、".join(missing[:8]),
                    "确认测试文件已生成并仍在工作区；必要时重新运行测试节点。",
                    node_id=nid, error_code="MISSING_TEST_FILE"))
    return findings


def _file_exists(workspace, rel):
    if not _workspace_exists(workspace):
        return False
    rel = str(rel or "").replace("\\", "/").strip().lstrip("/")
    if not rel:
        return False
    root = os.path.realpath(workspace)
    full = os.path.realpath(os.path.join(root, *rel.split("/")))
    return (full == root or full.startswith(root + os.sep)) and os.path.isfile(full)


def _deliverable_findings(deliverable, run_obj):
    if not isinstance(deliverable, dict):
        return []
    status = str((run_obj or {}).get("status") or deliverable.get("status") or "")
    if status != "SUCCESS":
        return []
    findings = []
    if not deliverable.get("ready"):
        findings.append(_finding(
            "deliverable", "warning", "运行成功但交付成果尚未就绪",
            deliverable.get("not_ready_reason") or "成果交付检查未通过。",
            "根据节点测试/验收缺口修复后重新运行，确保成果可试用。",
            error_code="DELIVERABLE_NOT_READY"))
    acceptance = deliverable.get("acceptance")
    if isinstance(acceptance, list):
        missing = [item for item in acceptance
                   if isinstance(item, dict) and str(item.get("status") or "") == "missing"]
        if missing:
            labels = []
            for item in missing[:8]:
                labels.append("%s %s/%s" % (
                    str(item.get("node_id") or ""), str(item.get("id") or ""),
                    _clip(item.get("text") or "", 80)))
            findings.append(_finding(
                "acceptance", "warning", "交付成果有验收条款没有测试用例",
                "共 %d 条未覆盖：%s" % (len(missing), "；".join(labels)),
                "为缺失的验收条款补充测试用例，然后重新运行验收。",
                error_code="DELIVERABLE_ACCEPTANCE_MISSING"))
    manual = deliverable.get("manual_pending")
    if isinstance(manual, list) and manual:
        samples = []
        for item in manual[:3]:
            if isinstance(item, dict):
                samples.append("%s/%s" % (str(item.get("acceptance_id") or "?"),
                                          str(item.get("file") or "")))
            else:
                samples.append(str(item))
        findings.append(_finding(
            "acceptance", "info", "有 %d 条验收条款需要人工验证" % len(manual),
            "例如：%s" % "、".join(samples),
            "按交付物清单逐条人工验证并记录结果。",
            error_code="MANUAL_PENDING"))
    files = deliverable.get("files")
    if isinstance(files, list):
        empty = []
        for item in files:
            if not isinstance(item, dict) or int(item.get("size") or 0) != 0:
                continue
            rel = str(item.get("path") or "")
            # Python 包的 __init__.py、占位用的 .gitkeep/py.typed 允许为空。
            if os.path.basename(rel.replace("\\", "/")) in (
                    "__init__.py", ".gitkeep", "py.typed"):
                continue
            empty.append(rel)
        if empty:
            findings.append(_finding(
                "deliverable", "warning", "交付文件中有空文件",
                "空文件：%s" % "、".join(empty[:8]),
                "检查这些文件是否本应包含实现/测试内容，补全后重新运行。",
                error_code="EMPTY_DELIVERABLE_FILE"))
    entry = any(deliverable.get(k) for k in
                ("entry", "web_entry", "python_entry", "node_entry"))
    if int(deliverable.get("file_count") or 0) > 0 and not entry:
        findings.append(_finding(
            "deliverable", "info", "未识别到可运行入口",
            "交付清单有 %d 个文件，但没有识别到 web/python/node 入口。" %
            int(deliverable.get("file_count") or 0),
            "确认项目是否应有启动入口；如需运行，请补齐入口文件与运行命令。",
            error_code="NO_DELIVERABLE_ENTRY"))
    return findings


def _run_findings(run_obj, nodes):
    findings = []
    if not isinstance(run_obj, dict):
        return findings
    status = str(run_obj.get("status") or "")
    by_status = {}
    for node in nodes:
        if isinstance(node, dict):
            by_status.setdefault(str(node.get("status") or ""), []).append(
                str(node.get("id") or "?"))
    if status == "WAITING_HUMAN" and not by_status.get("WAITING_HUMAN"):
        findings.append(_finding(
            "run", "warning", "运行状态与节点状态不一致",
            "运行状态为 WAITING_HUMAN，但没有节点处于 WAITING_HUMAN。",
            "刷新页面或查看最新快照；若仍不一致，检查 run_state 与调度状态。",
            error_code="RUN_STATUS_MISMATCH"))
    if status == "WAITING_REVIEW" and not by_status.get("WAITING_REVIEW"):
        findings.append(_finding(
            "run", "warning", "运行状态与节点状态不一致",
            "运行状态为 WAITING_REVIEW，但没有节点处于 WAITING_REVIEW。",
            "刷新页面或查看最新快照；若仍不一致，检查 run_state 与调度状态。",
            error_code="RUN_STATUS_MISMATCH"))
    if status == "FAILED" and not by_status.get("FAILED"):
        findings.append(_finding(
            "run", "warning", "运行状态与节点状态不一致",
            "运行状态为 FAILED，但没有节点处于 FAILED。",
            "查看运行日志与节点快照，确认失败是被上层取消还是状态未同步。",
            error_code="RUN_STATUS_MISMATCH"))
    if status == "SUCCESS":
        blocked = []
        for name in ("FAILED", "BLOCKED", "UNCERTAIN", "CANCELLED",
                     "WAITING_HUMAN", "WAITING_REVIEW"):
            blocked.extend(by_status.get(name, []))
        if blocked:
            findings.append(_finding(
                "run", "warning", "运行显示成功但仍有未完成节点",
                "节点：%s" % "、".join(blocked[:12]),
                "核对节点状态与运行汇总，必要时重新运行或回滚对应节点。",
                error_code="SUCCESS_WITH_UNFINISHED_NODES"))
    return findings


def build_diagnosis(run_obj, nodes, workspace="", contract_obj=None,
                    contract_errors=None, deliverable=None, now=None, persist=True):
    """汇总一次运行的问题，并合并到工作区问题台账。

    nodes 可以是节点列表或 {node_id: node} 字典。
    返回 JSON 可序列化结构；不修改传入对象。
    """
    run_obj = run_obj if isinstance(run_obj, dict) else {}
    if isinstance(nodes, dict):
        nodes = [n for n in nodes.values() if isinstance(n, dict)]
    elif isinstance(nodes, list):
        nodes = [n for n in nodes if isinstance(n, dict)]
    else:
        nodes = []
    run_id = str(run_obj.get("run_id") or "")
    if not run_id and workspace:
        run_id = os.path.basename(os.path.normpath(workspace))
    workspace = str(workspace or "")
    path = _contract_path(workspace) if workspace else ""
    if contract_obj is None and isinstance(contract_errors, type(None)):
        if path and os.path.isfile(path):
            try:
                with open(path, encoding="utf-8") as fh:
                    contract_obj = json.load(fh)
            except Exception as exc:
                contract_errors = ["契约文件无法解析：%s" % exc]
    if isinstance(contract_obj, dict) and contract_errors is None:
        contract_errors = contract_mod.validate_contract(contract_obj)
    findings = []
    findings.extend(_contract_findings(contract_obj, contract_errors,
                                       nodes, workspace, run_obj))
    for node in nodes:
        # 用浅拷贝注入工作区，避免调用方对象被诊断函数改动。
        item = dict(node)
        item["_workspace"] = workspace
        findings.extend(_node_findings(run_id, item))
    findings.extend(_run_findings(run_obj, nodes))
    findings.extend(_deliverable_findings(deliverable, run_obj))
    # 去重（同一 fingerprint 只保留一条）。
    current = {}
    for finding in findings:
        fp = _fingerprint(finding)
        finding["fingerprint"] = fp
        finding["id"] = fp[:12]
        current[fp] = finding
    now_iso = _now_iso(now)
    ledger_path = (os.path.join(os.path.dirname(path), "diagnosis.json")
                   if path else "")
    old_ledger = load_ledger(workspace) if workspace else {"findings": {}}
    old_items = old_ledger.get("findings") if isinstance(old_ledger, dict) else {}
    old_items = old_items if isinstance(old_items, dict) else {}
    node_map = {str(node.get("id") or ""): node for node in nodes if node.get("id")}
    run_findings = _run_findings(run_obj, nodes)
    for finding in current.values():
        finding["fix_actions"] = _fix_actions(
            finding, node_map.get(str(finding.get("node_id") or "")), run_obj)
    merged = {}
    for fp, finding in current.items():
        previous = old_items.get(fp) if isinstance(old_items.get(fp), dict) else None
        if previous:
            item = dict(previous)
            item.update(finding)
            item["first_seen"] = previous.get("first_seen") or now_iso
            occurrences = int(previous.get("occurrences") or 1)
            prev_status = str(previous.get("status") or "open")
            if prev_status in CLOSED_STATUSES:
                occurrences += 1
                item["status"] = "regressed"
                item["reopened"] = True
                item["regressed_at"] = now_iso
                item["regressions"] = int(previous.get("regressions") or 0) + 1
                item.pop("closed_at", None)
                item.pop("resolved_at", None)
            elif prev_status == "fixed":
                occurrences += 1
                item["status"] = "unresolved"
                item["reopened"] = True
                item["unresolved_at"] = now_iso
            else:
                item["status"] = prev_status if prev_status in ACTIVE_STATUSES else "open"
                item["reopened"] = False
            item["occurrences"] = occurrences
        else:
            item = dict(finding)
            item["first_seen"] = now_iso
            item["occurrences"] = 1
            item["reopened"] = False
            item["status"] = "open"
        item["last_seen"] = now_iso
        item.pop("closed_evidence", None)
        item.pop("pending_reason", None)
        merged[fp] = item
    for fp, previous in old_items.items():
        if not isinstance(previous, dict) or fp in current:
            continue
        item = dict(previous)
        prev_status = str(item.get("status") or "open")
        item["last_checked_at"] = now_iso
        if prev_status in CLOSED_STATUSES:
            item["status"] = "closed"
            item["closed_at"] = item.get("closed_at") or item.get("resolved_at") or now_iso
            item["resolved_at"] = item.get("resolved_at") or item["closed_at"]
            merged[fp] = item
            continue
        ok, reason = _verify_closure(
            item, run_id, run_obj, node_map, contract_obj, contract_errors,
            deliverable, run_findings)
        if ok:
            item["status"] = "closed"
            item["closed_at"] = now_iso
            item["resolved_at"] = now_iso
            item["closed_evidence"] = reason
            item["pending_reason"] = ""
        else:
            item["status"] = "fixed"
            item["pending_reason"] = reason
            if prev_status != "fixed" or not item.get("fixed_at"):
                item["fixed_at"] = now_iso
        merged[fp] = item
    # 已核销项只保留最近 50 条，避免台账无限增长；未关闭项全部保留。
    resolved = [(fp, item) for fp, item in merged.items()
                if item.get("status") in CLOSED_STATUSES]
    resolved.sort(key=lambda pair: str(pair[1].get("closed_at")
                                       or pair[1].get("resolved_at") or ""),
                  reverse=True)
    for fp, _ in resolved[50:]:
        merged.pop(fp, None)
    ledger = {
        "version": LEDGER_VERSION,
        "run_id": run_id,
        "updated_at": now_iso,
        "findings": merged,
    }
    if persist and workspace:
        try:
            with _LEDGER_LOCK:
                _write_json_atomic(ledger_path, ledger)
        except Exception:
            # 台账写失败不能影响诊断接口本身。
            pass
    active_items = [dict(item) for item in merged.values()
                    if item.get("status") in ACTIVE_STATUSES]
    active_items.sort(key=lambda item: (
        SEVERITY_RANK.get(item.get("severity"), 9),
        _node_num(item.get("node_id")),
        str(item.get("category") or ""),
        str(item.get("title") or ""),
    ))
    fixed_items = [dict(item) for item in merged.values()
                   if item.get("status") == "fixed"]
    for item in fixed_items:
        item.pop("fix_actions", None)
    fixed_items.sort(key=lambda item: (
        SEVERITY_RANK.get(item.get("severity"), 9),
        _node_num(item.get("node_id")),
        str(item.get("title") or ""),
    ))
    resolved_items = [dict(item) for item in merged.values()
                      if item.get("status") in CLOSED_STATUSES]
    resolved_items.sort(key=lambda item: str(item.get("closed_at")
                                             or item.get("resolved_at") or ""),
                        reverse=True)
    counts = {"critical": 0, "warning": 0, "info": 0}
    for item in active_items:
        counts[item.get("severity", "info")] = counts.get(item.get("severity", "info"), 0) + 1
    fixed_counts = {"critical": 0, "warning": 0, "info": 0}
    for item in fixed_items:
        fixed_counts[item.get("severity", "info")] = fixed_counts.get(
            item.get("severity", "info"), 0) + 1
    status = "blocked" if counts["critical"] else (
        "attention" if (counts["warning"] or fixed_counts["critical"]
                        or fixed_counts["warning"]) else "healthy")
    return {
        "ok": True,
        "run_id": run_id,
        "generated_at": now_iso,
        "status": status,
        "summary": {
            "total": len(active_items) + len(fixed_items),
            "open": len(active_items),
            "fixed": len(fixed_items),
            "unresolved": sum(1 for item in active_items
                              if item.get("status") == "unresolved"),
            "regressed": sum(1 for item in active_items
                             if item.get("status") == "regressed"),
            "critical": counts["critical"],
            "warning": counts["warning"],
            "info": counts["info"],
            "pending_critical": fixed_counts["critical"],
            "pending_warning": fixed_counts["warning"],
            "resolved": len(resolved_items),
        },
        "findings": active_items,
        "fixed": fixed_items,
        "resolved": [dict(item) for item in resolved_items[:20]],
        "ledger_version": LEDGER_VERSION,
        "ledger_path": LEDGER_REL,
    }


def load_ledger(workspace):
    if not _workspace_exists(workspace):
        return {"version": LEDGER_VERSION, "findings": {}}
    path = os.path.join(workspace, LEDGER_REL)
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
        if isinstance(data, dict) and isinstance(data.get("findings"), dict):
            return data
    except (OSError, ValueError):
        pass
    return {"version": LEDGER_VERSION, "findings": {}}


def _write_json_atomic(path, data):
    root = os.path.dirname(path)
    if root:
        os.makedirs(root, exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh, ensure_ascii=False, indent=2)
    os.replace(tmp, path)
