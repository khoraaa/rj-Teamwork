#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
AutoFlow · 多智能体 Workflow 编排平台 —— 原型后端

仅依赖 Python 标准库（3.9+）。实现：
  - 工作流定义与 DAG 校验（环检测、悬空依赖、重复边、deps/edges 一致性）
  - 确定性调度引擎（状态机、并发领取、条件分支、汇聚、重试、人工审批）
  - 质量门（格式门 / 编译门 / 评审门 / 人工门）
  - 事件流与快照（SSE 推送 + 全量快照兜底）

启动:  python server.py [--port 8010]
"""

import argparse
import concurrent.futures
import contract as contract_mod
import failure_policy
import builtins
import hashlib
import ast
import difflib
import io
import json
import os
import queue
import re
import shlex
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import urllib.error
import urllib.request
import uuid
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, unquote, urlparse

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
STATIC_DIR = os.path.join(BASE_DIR, "static")
# 数据目录可用环境变量覆盖，便于测试与多实例隔离；默认仍是项目内 data/
# 安全兜底：测试进程若忘记设置 AUTFLOW_DATA_DIR，绝不能读写真实 data/run_state.json。
_RUNNING_UNDER_TESTS = (
    "unittest" in sys.modules
    or "pytest" in sys.modules
    or bool(os.environ.get("PYTEST_CURRENT_TEST"))
)
if not os.environ.get("AUTFLOW_DATA_DIR") and _RUNNING_UNDER_TESTS:
    DATA_DIR = tempfile.mkdtemp(prefix="autflow-test-data-")
    os.environ["AUTFLOW_DATA_DIR"] = DATA_DIR
else:
    DATA_DIR = os.environ.get("AUTFLOW_DATA_DIR") or os.path.join(BASE_DIR, "data")
STORE_PATH = os.path.join(DATA_DIR, "workflows.json")
RUN_STATE_PATH = os.path.join(DATA_DIR, "run_state.json")
SPEC_PATH = os.path.join(DATA_DIR, "specs.json")
SETTINGS_PATH = os.path.join(DATA_DIR, "settings.json")
# 每次运行一个隔离工作区：模型在这里真的写代码、真的跑测试
WORKSPACES_DIR = os.path.join(DATA_DIR, "workspaces")
# 「查看代码」的按需生成缓存：模拟运行没有落盘文件时生成一次存这里，之后只读不调模型
PREVIEW_CACHE_DIR = os.path.join(DATA_DIR, "preview_cache")
# 默认只跑模拟工作流。真实代码写盘/命令执行必须通过环境变量显式启用。
LOCAL_CODE_EXECUTION_ENABLED = os.environ.get("AUTFLOW_ENABLE_LOCAL_CODE_EXECUTION") == "1"
# 规范契约模式：strict=完整门禁；soft=生成并记录，但不阻断执行；off=不生成。
# 默认 strict：契约是唯一事实源，任务/写入/启动/测试门禁全部生效；
# 仅调试时可显式设置 AUTOFLOW_CONTRACT_MODE=soft 或 off。
CONTRACT_MODE = (os.environ.get("AUTFLOW_CONTRACT_MODE") or "strict").strip().lower()
if CONTRACT_MODE not in ("strict", "soft", "off"):
    CONTRACT_MODE = "strict"
# 同一个审核节点连续退回达到这个次数就结束本次运行，避免"退回→重跑→再退回"无限循环
MAX_APPROVAL_RETURNS = 3
# 成果展示：后台运行的“在线试用”服务进程（run_id -> 进程、地址、日志）
_SERVICES = {}
_SERVICES_LOCK = threading.Lock()


def _python_entry_module(entry):
    """包内 Python 入口的模块名；顶层脚本返回空串。"""
    rel = str(entry or "").replace("\\", "/").strip().lstrip("./")
    parts = rel.split("/")
    if len(parts) < 2:
        return ""
    if parts[-1] not in ("app.py", "main.py", "server.py", "cli.py", "run.py", "__init__.py"):
        return ""
    parent = ".".join(p for p in parts[:-1] if p)
    if not parent:
        return ""
    if parts[-1] == "__init__.py":
        return parent
    return parent + "." + parts[-1][:-3]


def _python_entry_command(entry, python_exe=None):
    """Python 入口命令：包内应用统一按模块启动，兼容 src/app.py 等装配入口。"""
    python_exe = python_exe or sys.executable
    module = _python_entry_module(entry)
    if module:
        return [python_exe, "-m", module], ""
    return [python_exe, str(entry)], ""


def _deliverable_service_cmd(entry, python_exe=None):
    """把交付入口映射成后台启动命令；返回 (cmd, error)。"""
    ext = os.path.splitext(entry)[1].lower()
    if ext == ".py":
        return _python_entry_command(entry, python_exe)
    if ext in (".js", ".mjs", ".cjs"):
        node = shutil.which("node")
        if not node:
            return None, "未找到 Node.js（node），无法启动该程序"
        return [node, entry], ""
    return None, "不支持的入口：%s（支持 .py / .js / .mjs / .cjs）" % entry

sys.path.insert(0, BASE_DIR)
import llm_client                                    # noqa: E402  模型接入与密钥管理
import spec_import                                   # noqa: E402  设计规格文档解析
import symbols as symbol_index                       # noqa: E402  通用符号切分
import tool_agent                                    # noqa: E402  带工具的真实执行器
import test_unit                                     # noqa: E402  测试生成/执行/报告
import multi_agent                                   # noqa: E402  多智能体规划讨论
import review_agent                                  # noqa: E402  AI 代码评审（可行性与质量）
import diagnose as run_diagnose                     # noqa: E402  运行级问题诊断与台账

SETTINGS = llm_client.SettingsStore(SETTINGS_PATH)
LLM = llm_client.LLMClient(SETTINGS)
PLANNER = multi_agent.PlanManager(LLM, SETTINGS)

# --------------------------------------------------------------------------
# 种子工作流定义（首次启动写入仓库，作为 v1 发布版本）
# --------------------------------------------------------------------------
WORKFLOW = {
    "workflow_id": "wf_login_001",
    "name": "登录功能开发工作流",
    "version": "v1",
    "description": "需求 → 设计 → 并行实现/扫描 → 质量门判定 → 分支 → 汇聚 → 人工审批 → 交付",
    "requirement": "为系统实现用户名密码登录：支持记住登录态、失败重试锁定、登录日志审计",
    "concurrency_limit": 3,
    "nodes": [
        {"id": "N1", "type": "start", "name": "需求输入", "role": "system", "deps": []},
        {"id": "N2", "type": "agent", "name": "接口与数据模型设计", "role": "architect",
         "deps": ["N1"], "out_schema": "design-v1", "max_retries": 2, "timeout": 300},
        {"id": "N3", "type": "agent", "name": "登录接口实现", "role": "coder",
         "deps": ["N2"], "out_schema": "code-result-v1", "max_retries": 3, "timeout": 600},
        {"id": "N4", "type": "agent", "name": "安全基线扫描", "role": "qa",
         "deps": ["N2"], "out_schema": "scan-v1", "max_retries": 2, "timeout": 300},
        {"id": "N5", "type": "condition", "name": "质量门判定", "role": "qa",
         "deps": ["N3", "N4"], "expression": "qa_score >= 60", "max_retries": 0},
        {"id": "N6", "type": "agent", "name": "回归测试", "role": "qa",
         "deps": ["N5"], "branch": "true", "out_schema": "test-v1", "max_retries": 2},
        {"id": "N7", "type": "agent", "name": "按评审意见重构", "role": "coder",
         "deps": ["N5"], "branch": "false", "out_schema": "code-result-v1", "max_retries": 2},
        {"id": "N8", "type": "agent", "name": "合并验证", "role": "qa",
         "deps": ["N6", "N7"], "join": "any", "out_schema": "verify-v1", "max_retries": 2},
        {"id": "N9", "type": "approval", "name": "上线审批", "role": "human",
         "deps": ["N8"], "risk": "high"},
        {"id": "N10", "type": "end", "name": "交付完成", "role": "system", "deps": ["N9"]},
    ],
    "edges": [
        {"source": "N1", "target": "N2"},
        {"source": "N2", "target": "N3"},
        {"source": "N2", "target": "N4"},
        {"source": "N3", "target": "N5"},
        {"source": "N4", "target": "N5"},
        {"source": "N5", "target": "N6", "label": "true"},
        {"source": "N5", "target": "N7", "label": "false"},
        {"source": "N6", "target": "N8"},
        {"source": "N7", "target": "N8"},
        {"source": "N8", "target": "N9"},
        {"source": "N9", "target": "N10"},
    ],
}

ROLE_META = {
    "system":    {"label": "系统",     "color": "#64748b", "base_sec": 0.6},
    "pm":        {"label": "产品经理", "color": "#8b5cf6", "base_sec": 1.2},
    "architect": {"label": "架构师",   "color": "#0ea5e9", "base_sec": 1.8},
    "coder":     {"label": "开发者",   "color": "#2563eb", "base_sec": 2.6},
    "tester":    {"label": "测试工程师", "color": "#14b8a6", "base_sec": 1.6},
    "reviewer":  {"label": "代码评审", "color": "#a855f7", "base_sec": 1.2},
    "qa":        {"label": "质量工程师", "color": "#f59e0b", "base_sec": 1.4},
    "human":     {"label": "人工审批", "color": "#d97706", "base_sec": 0.0},
}

TERMINAL = {"SUCCESS", "FAILED", "SKIPPED", "CANCELLED"}
# 会让下游无法继续推进的上游状态（含重启恢复期的“待核对”）
BLOCKING = {"FAILED", "WAITING_HUMAN", "WAITING_REVIEW", "CANCELLED", "UNCERTAIN"}
# 方案 B（评审解耦）：上游已经“定局”的状态。评审节点在这些状态下仍可运行，
# 只给静态结论并把 runtime_verified 标成 false，交人工拍板，不再被阻断。
REVIEW_SETTLED = {"SUCCESS", "SKIPPED", "FAILED", "WAITING_HUMAN",
                  "CANCELLED", "UNCERTAIN"}

NODE_FIELDS = ("id", "type", "name", "role", "deps", "status", "retry_count", "attempts",
               "gate", "output", "logs", "duration", "message", "expression", "branch",
               "duration_base", "phase_started_at",
               "join", "max_retries", "out_schema", "started_at", "finished_at", "branch_taken",
               "return_to", "return_count", "approval_history", "review_items", "rework",
               # 测试失败受控回退：只保存目标与运行轮次，不在 DAG 中增加反向边
               "rollback_to", "max_rollbacks", "rollback_count", "rollback_history",
               "rollback_budget_floor",
               # 任务清单字段（由规格分解而来）：进快照后前端右栏才能显示验收条款与规格出处
               "task_id", "module", "spec_ref", "priority", "estimate", "acceptance",
               "acceptance_sources", "kind", "spec_revision", "spec_hash",
               # 任务分组（part）与这个节点指定的 AI（ai 为空表示按分组/默认走）
               "part", "part_label", "ai",
               # 逐功能人工审核：实现节点跑完后先停在这里，等人看证据再放行
               "review_required", "review_status", "review_history", "review_risk",
               "artifact_hash", "review_comment",
               # 这个节点落盘的文件清单（路径/行数/哈希/是否存在），审核与查看都看它
               "files",
               # 逐子步骤生成的状态：每步的文件、行区间、当前片段与人工反馈历史
               "steps_state", "steps_plan", "step_resume", "step_fail_step",
               # AI 评审报告：评审节点跑完留下的结论，人工据此通过或退回
               "ai_report",
               # 阶段 3 测试单元：生成/审查/执行、回退熔断与结构化报告
               "test_phase", "test_review", "test_stage", "test_files", "test_report",
               "test_report_path", "test_timeout",
               "test_review_required", "test_command", "test_feedback",
               "uncovered_acceptance", "rework_context", "rework_history",
               # 方案 A：生成后自测结论（不通过不发人工，直接走重写/回退）
               "selftest",
               # 失败归类：问题类型/直接原因/证据/建议，前端可直接展示
               "diagnosis",
               # 统一失败路由：本轮动作、原因码、归属与证据，成功时清空
               "failure_route",
               # 方案 B：评审降级——上游未全部成功时仍给静态结论，人工仍要拍板
               "degraded_review", "runtime_verified",
               # 项目契约确认门：快照/SSE/归档也要保留，否则前端识别不出契约审核节点
               "contract_gate", "contract_version", "contract_hash", "contract_summary")


# 任务分组：比"阶段"更细的一层，画布上同组节点用同色底框圈起来
PARTS = [
    {"id": "skeleton", "label": "工程骨架", "color": "#64748b"},
    {"id": "data", "label": "数据模型", "color": "#0ea5e9"},
    {"id": "api", "label": "接口实现", "color": "#8b5cf6"},
    {"id": "feature", "label": "功能实现", "color": "#22c55e"},
    {"id": "test", "label": "测试验证", "color": "#f59e0b"},
    {"id": "review", "label": "代码评审", "color": "#ef4444"},
    {"id": "integrate", "label": "集成验收", "color": "#14b8a6"},
    {"id": "delivery", "label": "交付", "color": "#a855f7"},
]
PART_BY_ID = {p["id"]: p for p in PARTS}
# 模板自带的流程节点没有 task 记录，按名字/角色归入分组
PART_NAME_HINTS = (
    ("需求输入", "skeleton"), ("需求分析", "skeleton"), ("架构", "skeleton"),
    ("质量门", "test"), ("回归测试", "test"), ("修复", "feature"),
    ("合并验证", "integrate"), ("安全", "review"), ("合规评审", "review"),
    ("任务确认", "skeleton"), ("交付审核", "delivery"),
    ("上线审批", "delivery"), ("交付", "delivery"),
)
PART_ROLE_HINTS = {"pm": "skeleton", "architect": "skeleton", "tester": "test",
                   "reviewer": "review", "ops": "delivery", "human": "delivery",
                   "system": "skeleton", "coder": "feature"}
KIND_PART = {"foundation": "skeleton", "design": "skeleton",
             "implementation": "feature", "verification": "test",
             "review": "review", "integration": "integrate",
             "delivery": "delivery"}


def part_of_task(task):
    """任务属于哪个分组：先看显式 part，再按标题细化，最后按 kind 回落。"""
    raw = (task.get("part") or "").strip()
    if raw in PART_BY_ID:
        return raw
    title = (task.get("title") or "") + " " + (task.get("what") or "")
    if "数据模型" in title or "迁移" in title:
        return "data"
    if "接口" in title:
        return "api"
    return KIND_PART.get(task.get("kind") or "", "feature")


def part_label(part_id):
    return PART_BY_ID.get(part_id, {}).get("label") or "其他"


def annotate_parts(nodes):
    """给没有分组的节点补上 part（任务节点在 plan_from_tasks 里已带）。"""
    for n in nodes:
        if n.get("part"):
            continue
        name = n.get("name") or ""
        pid = ""
        for kw, cand in PART_NAME_HINTS:
            if kw in name:
                pid = cand
                break
        n["part"] = pid or PART_ROLE_HINTS.get(n.get("role") or "", "feature")
        n["part_label"] = part_label(n["part"])


# 内置演示流程是手写常量，没有 task 记录：进内存时补一次分组
annotate_parts(WORKFLOW["nodes"])


# --------------------------------------------------------------------------
# DAG 校验
# --------------------------------------------------------------------------
def validate_workflow(wf):
    """返回 (ok, errors[], warnings[], stats)。错误定位到具体节点或边。"""
    errors, warnings = [], []
    nodes = {n["id"]: n for n in wf.get("nodes", [])}
    edges = wf.get("edges", [])

    if not nodes:
        errors.append({"code": "E-EMPTY", "msg": "工作流没有任何节点"})
        return False, errors, warnings, {}

    seen = set()
    for e in edges:
        s, t = e.get("source"), e.get("target")
        if s not in nodes:
            errors.append({"code": "E-EDGE", "msg": "边 %s→%s 的源节点不存在" % (s, t)})
        if t not in nodes:
            errors.append({"code": "E-EDGE", "msg": "边 %s→%s 的目标节点不存在" % (s, t)})
        if (s, t) in seen:
            errors.append({"code": "E-DUP-EDGE", "msg": "重复的边 %s→%s" % (s, t)})
        seen.add((s, t))

    for nid, n in nodes.items():
        deps = list(n.get("deps", []))
        for d in deps:
            if d not in nodes:
                errors.append({"code": "E-DANGLING", "msg": "节点 %s 依赖了不存在的节点 %s" % (nid, d)})
            elif (d, nid) not in seen:
                errors.append({"code": "E-INCONSISTENT",
                               "msg": "节点 %s 声明依赖 %s，但缺少对应边 %s→%s" % (nid, d, d, nid)})
        for e in edges:
            if e.get("target") == nid and e.get("source") not in deps:
                errors.append({"code": "E-INCONSISTENT",
                               "msg": "存在边 %s→%s，但 %s 的 deps 未声明该依赖"
                                      % (e.get("source"), nid, nid)})

    indeg = {nid: 0 for nid in nodes}
    adj = {nid: [] for nid in nodes}
    for e in edges:
        s, t = e.get("source"), e.get("target")
        if s in nodes and t in nodes:
            adj[s].append(t)
            indeg[t] += 1

    # rollback_to 是运行时受控回退目标，不是图上的反向边。目标必须已经位于
    # 当前测试节点上游，否则回退会绕过依赖或把无关分支重置。
    for nid, n in nodes.items():
        target = n.get("rollback_to")
        if not target:
            continue
        if target not in nodes:
            errors.append({"code": "E-ROLLBACK",
                           "msg": "节点 %s 的回退目标 %s 不存在" % (nid, target)})
            continue
        seen_from_target, stack = set(), [target]
        while stack:
            cur = stack.pop()
            if cur in seen_from_target:
                continue
            seen_from_target.add(cur)
            stack.extend(adj.get(cur, []))
        if nid not in seen_from_target:
            errors.append({"code": "E-ROLLBACK",
                           "msg": "节点 %s 的回退目标 %s 不是其上游节点" % (nid, target)})
        try:
            max_rollbacks = int(n.get("max_rollbacks", 2))
        except (TypeError, ValueError):
            max_rollbacks = -1
        if max_rollbacks < 0 or max_rollbacks > 20:
            errors.append({"code": "E-ROLLBACK",
                           "msg": "节点 %s 的 max_rollbacks 必须在 0 到 20 之间" % nid})

    q = queue.Queue()
    for nid, d in indeg.items():
        if d == 0:
            q.put(nid)
    order = []
    while not q.empty():
        cur = q.get()
        order.append(cur)
        for nxt in adj[cur]:
            indeg[nxt] -= 1
            if indeg[nxt] == 0:
                q.put(nxt)
    if len(order) != len(nodes):
        cyc = [nid for nid, d in indeg.items() if d > 0]
        errors.append({"code": "E-CYCLE",
                       "msg": "检测到环依赖：" + " → ".join(cyc) + " → …", "nodes": cyc})

    if order:
        reachable = set()
        stack = [n for n in nodes if not nodes[n].get("deps")]
        while stack:
            cur = stack.pop()
            if cur in reachable:
                continue
            reachable.add(cur)
            stack.extend(adj[cur])
        orphan = [n for n in nodes if n not in reachable]
        if orphan:
            warnings.append({"code": "W-ORPHAN", "msg": "不可达节点：" + "、".join(orphan)})

    for nid, n in nodes.items():
        if n.get("type") == "condition":
            labels = {e.get("label") for e in edges if e.get("source") == nid}
            if not {"true", "false"} <= labels:
                errors.append({"code": "E-BRANCH",
                               "msg": "条件节点 %s 的出边必须分别标注 true / false" % nid})
        if n.get("type") == "approval" and n.get("return_to"):
            target = str(n["return_to"]).strip()
            if target not in nodes:
                errors.append({"code": "E-APPROVAL-RETURN",
                               "msg": "审批节点 %s 的 return_to 指向不存在的节点 %s"
                                      % (nid, target)})
            elif target == nid:
                errors.append({"code": "E-APPROVAL-RETURN",
                               "msg": "审批节点 %s 不能退回自身" % nid})
            else:
                ancestors, stack = set(), list(n.get("deps") or [])
                while stack:
                    cur = stack.pop()
                    if cur in ancestors or cur not in nodes:
                        continue
                    ancestors.add(cur)
                    stack.extend(nodes[cur].get("deps") or [])
                if target not in ancestors:
                    errors.append({"code": "E-APPROVAL-RETURN",
                                   "msg": "审批节点 %s 只能退回到它的上游节点，%s 不在上游"
                                          % (nid, target)})

    errors.extend(_validate_task_graph(wf, nodes))
    stats = {"nodes": len(nodes), "edges": len(edges),
             "tasks": len(wf.get("tasks") or []),
             "critical_path": _critical_path(nodes, adj, order)}
    return len(errors) == 0, errors, warnings, stats


def _validate_task_graph(wf, nodes):
    """任务清单与 DAG 任务节点必须一一对应，避免编辑后引用悬空。"""
    tasks = wf.get("tasks")
    if tasks is None:
        return []
    if not isinstance(tasks, list):
        return [{"code": "E-TASK", "msg": "tasks 必须是数组"}]
    errors = []
    task_ids = set()
    for task in tasks:
        tid = task.get("id") if isinstance(task, dict) else None
        if not tid:
            errors.append({"code": "E-TASK", "msg": "任务缺少 id"})
            continue
        if tid in task_ids:
            errors.append({"code": "E-TASK-DUP", "msg": "任务 ID 重复：%s" % tid})
        task_ids.add(tid)
        criteria = task.get("acceptance") or []
        sources = task.get("acceptance_sources")
        if sources is not None and len(sources) != len(criteria):
            errors.append({
                "code": "E-TASK-SOURCE",
                "msg": "任务 %s 的验收标准与规格出处数量不一致" % tid,
            })
        if task.get("out_schema") and not isinstance(task.get("out_schema"), str):
            errors.append({"code": "E-TASK-SCHEMA", "msg": "任务 %s 的 out_schema 不合法" % tid})

    node_of_task = {}
    for nid, node in nodes.items():
        tid = node.get("task_id")
        if not tid:
            continue
        if tid not in task_ids:
            errors.append({"code": "E-TASK-ORPHAN",
                           "msg": "节点 %s 引用了不存在的任务 %s" % (nid, tid)})
        if tid in node_of_task:
            errors.append({"code": "E-TASK-NODE-DUP",
                           "msg": "任务 %s 对应多个节点：%s、%s"
                                  % (tid, node_of_task[tid], nid)})
        node_of_task[tid] = nid

    for task in tasks:
        if not isinstance(task, dict) or not task.get("id"):
            continue
        tid = task["id"]
        if tid not in node_of_task:
            errors.append({"code": "E-TASK-NODE",
                           "msg": "任务 %s 没有对应的 DAG 节点" % tid})
        for dep in task.get("depends_on") or []:
            if dep not in task_ids:
                errors.append({"code": "E-TASK-DEP",
                               "msg": "任务 %s 依赖了不存在的任务 %s" % (tid, dep)})
    return errors


def _critical_path(nodes, adj, order):
    if not order:
        return []
    dist = {nid: 0 for nid in nodes}
    prev = {}
    for cur in order:
        for nxt in adj[cur]:
            if dist[cur] + 1 > dist[nxt]:
                dist[nxt] = dist[cur] + 1
                prev[nxt] = cur
    end = max(dist, key=lambda k: dist[k])
    path = [end]
    while path[-1] in prev:
        path.append(prev[path[-1]])
    return list(reversed(path))


# --------------------------------------------------------------------------
# 需求 → DAG 草稿生成器（模板驱动）
#
# 能力域词典、风险词和流程骨架都放在 templates/*.json，生成器只负责"解释执行"
# 模板：同一个函数换模板就换一整套 SE 流程，不需要改代码。原型阶段不接大模型，
# 确定性生成保证同样的需求每次得到同样的图、且一定能通过 validate_workflow。
# 接 LLM 时只需替换本函数的返回（同样返回 definition + trace），下游的
# 编辑/校验/发布/运行都不用改。
# --------------------------------------------------------------------------
TEMPLATES_DIR = os.path.join(BASE_DIR, "templates")
_TEMPLATE_NAME_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
# 阶段种类 → 节点 type；未列出的按 agent 处理
_KIND_TYPES = {"start": "start", "agent": "agent", "fanout": "agent",
               "risk_agent": "agent", "branch": "agent", "join": "agent",
               "condition": "condition", "approval": "approval", "end": "end"}
# 允许从模板阶段声明直接透传到节点的字段
_NODE_PASSTHROUGH = ("out_schema", "expression", "join", "timeout", "review_items",
                     "rollback_to", "max_rollbacks")


class TemplateError(Exception):
    """模板缺失、损坏或声明非法。"""


def template_names():
    try:
        files = os.listdir(TEMPLATES_DIR)
    except OSError:
        return []
    return sorted(f[:-5] for f in files if f.endswith(".json") and not f.startswith("."))


def load_template(name="default"):
    name = (name or "default").strip() or "default"
    if not _TEMPLATE_NAME_RE.match(name):
        raise TemplateError("模板名不合法：%s" % name)
    path = os.path.join(TEMPLATES_DIR, name + ".json")
    if not os.path.isfile(path):
        raise TemplateError("找不到模板 %s（可用：%s）"
                            % (name, "、".join(template_names()) or "无"))
    try:
        with open(path, "r", encoding="utf-8") as f:
            tpl = json.load(f)
    except Exception as exc:
        raise TemplateError("模板 %s 解析失败：%s" % (name, exc))
    if not isinstance(tpl, dict):
        raise TemplateError("模板 %s 结构非法：顶层必须是对象" % name)
    if not isinstance(tpl.get("pipeline"), list) or not tpl["pipeline"]:
        raise TemplateError("模板 %s 缺少 pipeline 阶段列表" % name)
    for step in tpl["pipeline"]:
        if not isinstance(step, dict) or step.get("kind") not in _KIND_TYPES:
            raise TemplateError("模板 %s 存在非法阶段：%r" % (name, step))
        if not step.get("name") and step.get("kind") != "fanout":
            raise TemplateError("模板 %s 的阶段缺少 name：%r" % (name, step))
    tpl["id"] = tpl.get("id") or name
    tpl["name"] = tpl.get("name") or name
    tpl["domains"] = tpl.get("domains") or []
    tpl["risk_words"] = tpl.get("risk_words") or []
    return tpl


def list_templates():
    """返回可用模板的摘要，供前端/接口展示可切换的流程形态。"""
    out = []
    for name in template_names():
        try:
            tpl = load_template(name)
        except TemplateError as exc:
            out.append({"id": name, "name": name, "error": str(exc), "stages": 0})
            continue
        out.append({"id": tpl["id"], "name": tpl["name"],
                    "description": tpl.get("description", ""),
                    "stages": len(tpl["pipeline"]),
                    "domains": len(tpl["domains"]),
                    "concurrency_limit": tpl.get("concurrency_limit", 3)})
    return out


def _match_domains(tpl, text):
    matched = []
    for d in tpl["domains"]:
        words = [w for w in (d.get("keywords") or []) if w]
        if any(w in text for w in words):
            matched.append(d)
    return matched


def _walk_pipeline(tpl, text, trace, segment, risk=False):
    """按模板 pipeline 逐阶段建图，返回 (nodes, edges, index, info)。

    fanout 阶段是唯一可插拔的一段：由 segment 决定这一段放哪些节点、返回新的
    前沿节点。领域骨架（关键词命中）和任务清单（spec 分解）走同一套解释器，
    所以换模板就换流程形状，换规格就换任务内容。
    """
    nodes, edges, index = [], [], {}

    def link(src, dst, label=None):
        for e in edges:
            if e["source"] == src and e["target"] == dst:
                return
        edge = {"source": src, "target": dst}
        if label:
            edge["label"] = label
        edges.append(edge)
        index[dst]["deps"].append(src)

    def add(step, label, role, deps):
        kind = step["kind"]
        node = {"id": "N%d" % (len(nodes) + 1), "type": _KIND_TYPES[kind],
                "role": role, "name": label, "deps": [],
                "max_retries": step.get("max_retries", 2)}
        for key in _NODE_PASSTHROUGH:
            if key in step:
                node[key] = step[key]
        if kind == "start":
            node["description"] = text
        nodes.append(node)
        index[node["id"]] = node
        for src in deps:
            link(src, node["id"])
        if kind == "approval":
            target = step.get("return_to")
            if target == "@previous":
                target = deps[0] if deps else ""
            if target:
                node["return_to"] = target
        return node["id"]

    heads, branch_ids, branch_map, cond = [], [], {}, None
    fanout_line = None

    for step in tpl["pipeline"]:
        kind = step["kind"]
        if kind == "start":
            heads = [add(step, step["name"], step.get("role", "system"), [])]
        elif kind == "fanout":
            heads, fanout_line = segment(step, heads, add, link, index)
        elif kind == "condition":
            heads = [add(step, step["name"], step.get("role", "qa"), heads)]
            cond = heads[0]
        elif kind == "branch":
            if cond is None:
                raise TemplateError("模板 %s 的 branch 阶段前必须先有 condition" % tpl["id"])
            new_id = add(step, step["name"], step.get("role", "qa"), [])
            link(cond, new_id, step.get("label"))
            branch_ids.append(new_id)
            branch_map[step.get("label") or "else"] = index[new_id]["name"]
        elif kind == "join":
            deps = branch_ids or heads
            new_id = add(step, step["name"], step.get("role", "qa"), [])
            for src in deps:
                link(src, new_id)
            if len(deps) > 1:
                index[new_id]["join"] = step.get("join", "any")
            heads, branch_ids = [new_id], []
        elif kind == "risk_agent":
            if not risk:
                continue
            heads = [add(step, step["name"], step.get("role", "qa"), heads)]
        else:  # agent / approval / end
            heads = [add(step, step["name"], step.get("role", "agent"), heads)]

    return nodes, edges, index, {"cond": cond, "branch_map": branch_map,
                                 "fanout_line": fanout_line}


def generate_workflow(requirement, name=None, template="default"):
    """按模板把一句需求展开成可执行的 DAG 草稿，并返回生成依据。"""
    text = (requirement or "").strip()
    tpl = load_template(template)
    trace = []

    matched = _match_domains(tpl, text)
    risk = [w for w in tpl["risk_words"] if w and w in text]
    trace.append("解析需求：文本 %d 字，识别能力域 %d 个%s"
                 % (len(text), len(matched),
                    "（" + "、".join(d["label"] for d in matched) + "）" if matched
                    else "（未命中词典，走通用骨架）"))
    # 风险词是否有落点，取决于是这个模板里配了 risk_agent 阶段
    has_risk_stage = any(s["kind"] == "risk_agent" for s in tpl["pipeline"])
    if risk:
        trace.append("风险识别：命中 " + "、".join(risk)
                     + ("，追加安全评审与交付审核" if has_risk_stage
                        else "（本模板无安全评审阶段，仅记录风险）"))
    else:
        trace.append("风险识别：未命中高风险词"
                     + ("，仍保留交付审核节点" if has_risk_stage else ""))
    trace.append("套用模板「%s」：%d 个阶段，%d 个能力域，并发上限 %s"
                 % (tpl["name"], len(tpl["pipeline"]), len(tpl["domains"]),
                    tpl.get("concurrency_limit", 3)))

    def segment(step, heads, add, link, index):
        items = matched[:max(1, int(step.get("max") or 3))]
        if not items:
            items = [step.get("fallback") or {"name": "核心功能实现", "role": "coder"}]
        made = []
        for item in items:
            label = item.get("name") or (item.get("label", "功能") + step.get("suffix", ""))
            made.append(add(step, label, item.get("role") or step.get("role", "coder"), heads))
        return made, ("并行实现：" + "、".join(index[i]["name"] for i in made)
                      + "（同一层，受并发上限约束）")

    nodes, edges, index, info = _walk_pipeline(tpl, text, trace, segment, risk=bool(risk))
    # 模板节点也要有分组，否则画布上只剩任务节点有色框
    annotate_parts(nodes)
    fanout_line = info["fanout_line"]
    cond, branch_map = info["cond"], info["branch_map"]

    if fanout_line:
        trace.append(fanout_line)
    if cond is not None and branch_map:
        trace.append("质量门：%s → %s"
                     % (index[cond].get("expression", "条件"),
                        "，".join("%s 走 %s" % (k, v) for k, v in branch_map.items())))
    trace.append("收尾：" + " → ".join(n["name"] for n in nodes[-3:]))
    trace.append("共生成 %d 个节点 / %d 条边" % (len(nodes), len(edges)))

    title = (name or "").strip()
    if not title:
        flat = " ".join(text.split())
        title = (flat[:16] + "…") if len(flat) > 16 else (flat or "未命名需求")
        title = title + " · 工作流"
    definition = {
        "workflow_id": "",
        "name": title,
        "version": "v0+草稿",
        "description": text or "由需求生成的工作流草稿",
        "requirement": text,
        "concurrency_limit": tpl.get("concurrency_limit", 3),
        "template": tpl["id"],
        "nodes": nodes,
        "edges": edges,
    }
    return definition, {"trace": trace, "matched": [d["label"] for d in matched],
                        "risk": risk, "nodes": len(nodes), "edges": len(edges),
                        "template": tpl["id"]}


TASK_ROLE_TO_AGENT = {
    "架构师": "architect", "前端": "coder", "后端": "coder",
    "测试": "tester", "评审": "reviewer", "运维": "coder",
}


def _insert_contract_confirmation_gate(definition):
    """在冻结契约后插入人工确认门，确保下游全部等待确认。

    契约在规划时生成并冻结；PRD/验收/设计/测试/编码不得在人工确认前启动。
    确认门放在 start 之后，所有原本从 start 出发的依赖改由确认门承担，
    其余节点保持原有依赖关系。返回确认门节点 id，无法插入时返回空串。
    """
    nodes = definition.get("nodes") or []
    edges = definition.get("edges") or []
    contract = definition.get("project_contract")
    if not contract:
        return ""
    start = next((n for n in nodes if n.get("type") == "start"), None)
    if not start:
        return ""
    if any(n.get("contract_gate") for n in nodes):
        return next(n["id"] for n in nodes if n.get("contract_gate"))
    start_id = start["id"]
    used = {n.get("id") for n in nodes}
    seq = len(nodes) + 1
    while ("N%d" % seq) in used:
        seq += 1
    gate_id = "N%d" % seq
    gate = {
        "id": gate_id,
        "type": "approval",
        "role": "human",
        "name": "项目契约确认",
        "deps": [start_id],
        "max_retries": 0,
        "part": "review",
        "part_label": part_label("review"),
        "contract_gate": True,
        "contract_version": contract.get("contract_version"),
        "contract_hash": definition.get("contract_hash") or "",
        "review_items": [
            "冻结契约的路由、方法、成功/错误状态码是否与规格一致",
            "DTO 模型字段（exact/required）与数据库表列是否完整",
            "下游 PRD、验收、设计、测试、编码只能引用该契约，不得自造路由/字段",
            "契约确认后如规格变化，必须重新规划生成新契约并重新确认",
        ],
        "contract_summary": contract_mod.prompt_summary(contract, 3000),
    }
    nodes.append(gate)
    for n in nodes:
        if n is gate:
            continue
        deps = n.get("deps") or []
        if start_id in deps:
            n["deps"] = [gate_id if d == start_id else d for d in deps]
    for e in edges:
        if e.get("source") == start_id:
            e["source"] = gate_id
    edges.append({"source": start_id, "target": gate_id})
    definition["nodes"] = nodes
    definition["edges"] = edges
    return gate_id


def contract_gate_payload(node_id, run_id=""):
    """返回契约确认节点的完整项目契约（只读）。

    节点上的 contract_summary 只是 3000 字摘要；完整契约保存在运行定义
    project_contract 中，旧运行还可回退到工作区 .autflow/contract.json。
    """
    node_id = (node_id or "").strip()
    if not node_id:
        return {"ok": False, "message": "缺少节点编号"}, 400
    live = ENGINE.run if isinstance(ENGINE.run, dict) else {}
    if run_id:
        run_obj = live if live.get("run_id") == run_id else (ARCHIVE.get(run_id) or {})
        if not run_obj:
            return {"ok": False, "message": "运行记录不存在"}, 404
    else:
        run_obj = live
    nodes = run_obj.get("nodes") or {}
    if isinstance(nodes, dict):
        node = nodes.get(node_id)
    else:
        node = next((n for n in nodes if isinstance(n, dict)
                     and n.get("id") == node_id), None)
    definition = run_obj.get("definition") if isinstance(run_obj, dict) else None
    if not isinstance(definition, dict):
        definition = {}
    if not node:
        wf = definition or (ENGINE.wf if isinstance(ENGINE.wf, dict) else {})
        node = next((n for n in (wf.get("nodes") or []) if isinstance(n, dict)
                     and n.get("id") == node_id), None)
        if node and not definition:
            definition = wf
    if not node:
        return {"ok": False, "message": "节点不存在"}, 404
    is_gate = bool(node.get("contract_gate") or
                   (node.get("type") == "approval"
                    and node.get("name") == "项目契约确认"))
    if not is_gate:
        return {"ok": False, "message": "该节点不是项目契约确认节点"}, 400
    contract = definition.get("project_contract")
    effective_run_id = run_id or live.get("run_id") or ""
    if not contract and effective_run_id:
        ws = live.get("workspace") if live.get("run_id") == effective_run_id else ""
        if not ws and _valid_run_id(effective_run_id):
            ws = os.path.join(WORKSPACES_DIR, effective_run_id)
        if ws and os.path.isdir(ws):
            try:
                contract = contract_mod.load_contract(ws)
            except Exception:
                contract = None
    if not isinstance(contract, dict) or not contract:
        return {"ok": False, "message": "该运行没有保存项目契约"}, 404
    return {
        "ok": True,
        "node_id": node_id,
        "run_id": effective_run_id,
        "contract_version": node.get("contract_version")
        or contract.get("contract_version"),
        "contract_hash": node.get("contract_hash")
        or definition.get("contract_hash") or contract.get("contract_hash") or "",
        "contract": contract,
    }, 200


def plan_from_tasks(spec, tasks, template="default"):
    """任务清单 → 可执行 DAG（编排入口）。

    模板负责前后两段流程：起始 / PM / 架构，以及质量门、合并、审批、收尾；
    fanout 那一段换成由 tasks[].depends_on 决定的真实任务子图。规格里有多少
    模块、模块之间怎么依赖，画出来就是什么样——同一模板下不同规格得到不同结构。
    """
    tpl = load_template(template)
    review_step = next((step for step in tpl["pipeline"]
                        if step.get("placement") == "after_design_tasks"), None)
    test_review_step = next((step for step in tpl["pipeline"]
                             if step.get("placement") == "after_verification_tasks"), None)
    walk_template = dict(tpl)
    if review_step or test_review_step:
        walk_template["pipeline"] = [step for step in tpl["pipeline"]
                                     if step is not review_step and step is not test_review_step]
    text = (spec.get("summary") or spec.get("body") or spec.get("name") or "").strip()
    haystack = " ".join([text, spec.get("body") or ""])
    risk = [w for w in tpl["risk_words"] if w and w in haystack]
    trace = ["读取规格「%s」：%d 个模块 / %d 条约束 → %d 条任务"
             % (spec.get("name") or spec.get("id"),
                len(spec.get("modules") or []),
                len(spec.get("constraints") or []), len(tasks))]

    node_of = {}
    reviewed_design_tasks = set()
    reviewed_verification_tasks = set()

    def _task_ancestors(task_by_id, ids):
        """在**任务图**上收集祖先（不含 ids 本身）：用来判断去掉哪条边才不会成环。"""
        seen, stack = set(), [i for i in ids if i in task_by_id]
        while stack:
            cur = stack.pop()
            for dep in (task_by_id.get(cur, {}).get("depends_on") or []):
                if dep not in seen:
                    seen.add(dep)
                    stack.append(dep)
        return seen

    def segment(step, heads, add, link, index):
        for t in tasks:
            role = TASK_ROLE_TO_AGENT.get(t.get("role") or "", "coder")
            nid = add(step, "%s %s" % (t["id"], t["title"]), role, [])
            node = index[nid]
            node["task_id"] = t["id"]
            node["module"] = t.get("module")
            node["spec_ref"] = t.get("spec_ref")
            node["priority"] = t.get("priority")
            node["estimate"] = t.get("estimate")
            node["acceptance"] = list(t.get("acceptance") or [])
            node["acceptance_sources"] = list(t.get("acceptance_sources") or [])
            node["kind"] = t.get("kind")
            node["part"] = part_of_task(t)
            node["part_label"] = part_label(node["part"])
            node["ai"] = (t.get("ai") or "").strip()
            node["spec_revision"] = t.get("spec_revision")
            node["spec_hash"] = t.get("spec_hash")
            node["out_schema"] = t.get("out_schema") or step.get("out_schema")
            for key in ("test_review_required", "test_timeout", "max_rollbacks",
                        "test_command"):
                if key in t:
                    node[key] = t[key]
            node_of[t["id"]] = nid

        design_tasks = [t for t in tasks if t.get("phase") == "设计"]
        other_tasks = [t for t in tasks if t.get("phase") != "设计"]
        for t in design_tasks:
            deps = [node_of[d] for d in (t.get("depends_on") or []) if d in node_of]
            for src in (deps or heads):
                link(src, node_of[t["id"]])

        review_id = None
        if review_step:
            design_deps = [node_of[t["id"]] for t in design_tasks] or list(heads)
            design_node = next((node_id for node_id in heads
                                if index[node_id].get("role") == "architect"), "")
            gate_step = dict(review_step)
            if design_node:
                gate_step["return_to"] = design_node
            review_id = add(gate_step, gate_step["name"], "human", design_deps)
            reviewed_design_tasks.update(t["id"] for t in design_tasks)
            index[review_id]["part"] = "review"
            index[review_id]["part_label"] = part_label("review")

        # 技术方案评审是"所有编码任务的前置"。但模块划分表里的依赖列可能把某个实现
        # 任务排在设计任务之前——这时它已经是评审的上游，再让它反向等待评审就成环了。
        # 在**任务图**上先算出设计任务的全部上游，这些任务不再连 review 边，并记账。
        task_by = {t["id"]: t for t in tasks}
        review_blocked = _task_ancestors(task_by, [t["id"] for t in design_tasks])
        already_before = []
        # 只把技术方案评审连到每条执行链的入口。测试、代码评审、集成和交付
        # 已经通过任务依赖间接等待该审核，再重复直连只会制造大量跨阶段长边，
        # 不会增加任何调度约束。这里做一次任务图的传递约简，执行语义保持不变。
        post_review_ids = {t["id"] for t in other_tasks
                           if t["id"] not in review_blocked}
        direct_review_targets = []
        for t in other_tasks:
            deps = [node_of[d] for d in (t.get("depends_on") or []) if d in node_of]
            for src in (deps or heads):
                link(src, node_of[t["id"]])
            if not review_id:
                continue
            if t["id"] in review_blocked:
                already_before.append(t["id"])
                continue
            ancestors = _task_ancestors(task_by, [t["id"]])
            if ancestors & post_review_ids:
                continue
            link(review_id, node_of[t["id"]])
            direct_review_targets.append(t["id"])
        if already_before:
            trace.append("%d 条任务本身是技术评审的前置（模块依赖），不再反向等待评审：%s"
                         % (len(already_before), "、".join(already_before[:6])))
        if review_id:
            trace.append("技术方案评审仅连接 %d 条任务链入口，省略下游重复依赖边"
                         % len(direct_review_targets))

        task_by_id = task_by
        verification_tasks = [t for t in tasks if t.get("kind") == "verification"]
        review_tasks = [t for t in tasks if t.get("kind") == "review"]
        test_review_id = None
        if test_review_step:
            verification_deps = [node_of[t["id"]] for t in verification_tasks] or list(heads)
            gate_step = dict(test_review_step)
            if verification_tasks:
                gate_step["return_to"] = node_of[verification_tasks[0]["id"]]
            test_review_id = add(gate_step, gate_step["name"], "human", verification_deps)
            index[test_review_id]["part"] = "review"
            index[test_review_id]["part_label"] = part_label("review")
            # 功能评审只等各自功能的验证节点，不再等“测试结果审核”汇总门：
            # 某个功能的测试一过，它的代码评审就能开，不会被别的功能卡住。
            # 汇总门只挡集成阶段（集成前所有测试结果必须已人工审核）。
            for t in tasks:
                if t.get("kind") == "integration":
                    link(test_review_id, node_of[t["id"]])
            reviewed_verification_tasks.update(t["id"] for t in verification_tasks)

        for t in tasks:
            # 冻结测试的生成任务只负责写测试、不执行测试；失败走生成修订或转人工，
            # 不应被当成“测试代码失败”回退到前置骨架/编码任务。
            # 集成联调节点直接依赖装配任务时，也要回落装配实现，而不是转人工。
            if t.get("kind") not in ("verification", "integration") or t.get("testgen_only"):
                continue
            # 第一阶段只支持“一个测试任务对应一个直接编码任务”。多上游场景不猜，
            # 留给工作流定义显式配置 rollback_to。
            candidates = [d for d in (t.get("depends_on") or [])
                          if d in node_of
                          and task_by_id.get(d, {}).get("kind") in ("implementation", "foundation")
                          and index[node_of[d]].get("role") == "coder"]
            if len(candidates) == 1:
                node = index[node_of[t["id"]]]
                node["rollback_to"] = node_of[candidates[0]]
                raw = t.get("max_rollbacks")
                # max_rollbacks 是实际允许的回退修复次数；达到上限后的
                # 下一次失败才转人工，见 _handle_test_failure。
                node["max_rollbacks"] = 3 if raw in (None, "") else max(0, int(raw))
        depended = set()
        for t in tasks:
            depended.update(t.get("depends_on") or [])
        depended.update(reviewed_design_tasks)
        depended.update(reviewed_verification_tasks)
        sinks = [node_of[t["id"]] for t in tasks if t["id"] not in depended]
        trace.append("依赖连边：%d 条任务、%d 条依赖关系，%d 条任务汇入下游流程"
                     % (len(tasks),
                        sum(len(t.get("depends_on") or []) for t in tasks), len(sinks)))
        return sinks, ("任务并行：%d 条任务中 %d 条无前置依赖，可同时开工"
                       % (len(tasks),
                          len([t for t in tasks if not t.get("depends_on")])))

    nodes, edges, index, info = _walk_pipeline(
        walk_template, text, trace, segment, risk=bool(risk))
    annotate_parts(nodes)
    if info["fanout_line"]:
        trace.append(info["fanout_line"])
    gate = info["cond"]
    if gate is not None and info["branch_map"]:
        trace.append("质量门：%s → %s"
                     % (index[gate].get("expression", "条件"),
                        "，".join("%s 走 %s" % (k, v) for k, v in info["branch_map"].items())))
    if risk:
        trace.append("风险识别：命中 " + "、".join(risk) + "，追加安全评审")

    title = spec.get("name") or "未命名规格"
    definition = {
        "workflow_id": "",
        "name": title + " · 任务编排",
        "version": "v0+草稿",
        "description": text or "由设计规格编排的工作流草稿",
        "requirement": text,
        "spec_id": spec.get("id"),
        "spec_revision": int(spec.get("revision") or 1),
        "spec_hash": spec.get("content_hash") or _spec_hash(spec),
        "spec_snapshot": _clone(spec),
        "tasks": tasks,
        "concurrency_limit": tpl.get("concurrency_limit", 3),
        "template": tpl["id"],
        "nodes": nodes,
        "edges": edges,
    }
    # 规划阶段就生成并冻结项目契约，后续设计与验收只能基于这份契约。
    contract_errors = []
    try:
        project_contract = contract_mod.generate_contract(definition, freeze=True)
        contract_errors = contract_mod.validate_contract(project_contract, definition)
        if not contract_errors:
            definition["project_contract"] = project_contract
            definition["contract_hash"] = project_contract.get("contract_hash") or \
                contract_mod.contract_fingerprint(project_contract)
    except Exception as exc:
        # 契约失败必须把错误带给调用方；调用方（规划/预览/启动）据此阻断保存。
        contract_errors = ["契约生成失败：%s" % str(exc)[:300]]
    if definition.get("project_contract"):
        gate_id = _insert_contract_confirmation_gate(definition)
        if gate_id:
            trace.append("契约确认门：项目契约已冻结，人工确认前下游不启动")
    else:
        trace.append("契约校验未通过：%d 个问题，草稿不得保存或启动"
                     % len(contract_errors))
    tail_nodes = [n for n in nodes if not n.get("contract_gate")]
    trace.append("收尾：" + " → ".join(n["name"] for n in tail_nodes[-3:]))
    trace.append("共编排 %d 个节点 / %d 条边" % (len(nodes), len(edges)))
    return definition, {"trace": trace, "risk": risk, "tasks": len(tasks),
                        "nodes": len(nodes), "edges": len(edges), "template": tpl["id"],
                        "contract_errors": contract_errors}


# --------------------------------------------------------------------------
# 运行归档：历史查看
# --------------------------------------------------------------------------
class RunArchive:
    """保存已结束的运行快照，供历史回看（保留最近 15 次）。"""

    LIMIT = 15

    def __init__(self, path):
        self.lock = threading.RLock()
        self.path = path
        self.runs = []
        self._load()

    def _load(self):
        try:
            with open(self.path, encoding="utf-8") as f:
                self.runs = json.load(f)
        except Exception:
            self.runs = []

    def _flush(self):
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(self.runs, f, ensure_ascii=False)
        os.replace(tmp, self.path)

    def add(self, snap):
        with self.lock:
            run = snap.get("run", {})
            item = {
                "run_id": run.get("run_id"),
                "workflow_id": run.get("workflow_id"),
                "workflow_name": run.get("workflow_name"),
                "workflow_version": run.get("workflow_version"),
                "requirement": run.get("requirement", ""),
                "status": run.get("status"),
                "started_at": run.get("started_at"),
                "finished_at": run.get("finished_at"),
                "ended_ts": time.time(),
                "elapsed": run.get("elapsed"),
                "stats": run.get("stats", {}),
                "approval_history": run.get("approval_history", []),
                "failure_reason": run.get("failure_reason", ""),
                "nodes": snap.get("nodes", []),
                "edges": snap.get("edges", []),
                "events": snap.get("events", []),
                "definition": snap.get("workflow", {}),
            }
            self.runs = [r for r in self.runs if r.get("run_id") != item["run_id"]]
            self.runs.insert(0, item)
            self.runs = self.runs[:self.LIMIT]
            self._flush()

    def list(self):
        with self.lock:
            return [{
                "run_id": r.get("run_id"),
                "workflow_name": r.get("workflow_name"),
                "workflow_version": r.get("workflow_version"),
                "requirement": r.get("requirement", ""),
                "status": r.get("status"),
                "started_at": r.get("started_at"),
                "ended_ts": r.get("ended_ts"),
                "elapsed": r.get("elapsed"),
                "stats": r.get("stats", {}),
                "node_count": len(r.get("nodes", [])),
                "event_count": len(r.get("events", [])),
            } for r in self.runs]

    def get(self, run_id):
        with self.lock:
            for r in self.runs:
                if r.get("run_id") == run_id:
                    return _clone(r)
            return None


# --------------------------------------------------------------------------
# 工作流定义仓库：草稿 + 不可变发布版本
# --------------------------------------------------------------------------
def _now_iso():
    return time.strftime("%Y-%m-%dT%H:%M:%S")


def _clone(obj):
    return json.loads(json.dumps(obj))


def _spec_hash(spec):
    """规格内容指纹：不包含 ID、时间和 revision 等元数据。"""
    payload = {
        "name": spec.get("name", ""),
        "summary": spec.get("summary", ""),
        "body": spec.get("body", ""),
        "modules": spec.get("modules", []),
        "constraints": spec.get("constraints", []),
    }
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


class Store:
    """保存工作流草稿与已发布版本。

    原型阶段用单个 JSON 文件落盘（原子替换），接口与后续换 SQLite 时保持一致：
    草稿可反复修改，发布后的版本不可变；运行只引用已发布版本或当前草稿的快照。
    """

    def __init__(self, path=STORE_PATH):
        self.lock = threading.RLock()
        self.path = path
        self.workflows = {}
        self._load()

    # ---- 持久化 ----
    def _load(self):
        try:
            with open(self.path, encoding="utf-8") as f:
                self.workflows = json.load(f)
        except Exception:
            self.workflows = {}
            self._seed()
            self._flush()

    def _seed(self):
        base = _clone(WORKFLOW)
        base["version"] = "v1"
        wid = base["workflow_id"]
        self.workflows[wid] = {
            "id": wid,
            "name": base["name"],
            "requirement": base.get("requirement", ""),
            "versions": [{"version": "v1", "created_at": _now_iso(),
                          "note": "初始版本", "definition": base}],
            "draft": {"definition": _clone(base), "base_version": "v1",
                      "dirty": False, "updated_at": _now_iso()},
        }

    def _flush(self):
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(self.workflows, f, ensure_ascii=False, indent=2)
        os.replace(tmp, self.path)

    # ---- 查询 ----
    def default_id(self):
        with self.lock:
            return next(iter(self.workflows), None)

    def list(self):
        with self.lock:
            return [{
                "id": w["id"], "name": w["name"],
                "latest": w["versions"][-1]["version"] if w["versions"] else None,
                "versions": [v["version"] for v in w["versions"]],
                "dirty": bool(w["draft"].get("dirty")),
            } for w in self.workflows.values()]

    def get(self, wf_id):
        with self.lock:
            wf = self.workflows.get(wf_id)
            return _clone(wf) if wf else None

    def version(self, wf_id, label):
        with self.lock:
            wf = self.workflows.get(wf_id)
            if not wf:
                return None
            for v in wf["versions"]:
                if v["version"] == label:
                    return _clone(v["definition"])
            return None

    # ---- 写入 ----
    def save_draft(self, wf_id, definition, name=None, requirement=None, dirty=True):
        with self.lock:
            wf = self.workflows.get(wf_id)
            if not wf:
                return None, "工作流不存在"
            base = wf["draft"].get("base_version") or "v0"
            definition["workflow_id"] = wf_id
            definition["version"] = base + "+草稿"
            wf["draft"] = {"definition": definition, "base_version": base,
                           "dirty": dirty, "updated_at": _now_iso()}
            if name:
                wf["name"] = name
            if requirement is not None:
                wf["requirement"] = requirement
                definition["requirement"] = requirement
            self._flush()
            return _clone(wf["draft"]), None

    def publish(self, wf_id, note=""):
        with self.lock:
            wf = self.workflows.get(wf_id)
            if not wf:
                return None, "工作流不存在"
            label = "v%d" % (len(wf["versions"]) + 1)
            definition = _clone(wf["draft"]["definition"])
            definition["workflow_id"] = wf_id
            definition["version"] = label
            wf["versions"].append({"version": label, "created_at": _now_iso(),
                                   "note": note or "发布", "definition": definition})
            wf["draft"] = {"definition": _clone(definition), "base_version": label,
                           "dirty": False, "updated_at": _now_iso()}
            self._flush()
            return {"version": label, "definition": definition}, None

    def create(self, name, definition):
        with self.lock:
            wid = "wf_" + uuid.uuid4().hex[:8]
            definition["workflow_id"] = wid
            definition["version"] = "v0+草稿"
            definition.setdefault("name", name)
            self.workflows[wid] = {
                "id": wid, "name": name, "versions": [],
                "draft": {"definition": definition, "base_version": "v0",
                          "dirty": True, "updated_at": _now_iso()},
            }
            self._flush()
            return self.get(wid)


# --------------------------------------------------------------------------
# 设计规格仓库：SE 流程的入口（spec → tasks → DAG）
#
# 规格回答"要做什么"，模板回答"按什么流程做"，编排器把两者合成一张 DAG。
# 规格与工作流分开存：同一份规格可以被不同模板反复编排，产物各自成为草稿。
# --------------------------------------------------------------------------
SPEC_MODULE_PRIORITIES = ("P0", "P1", "P2")


class SpecError(ValueError):
    """规格字段不合法；message 直接回给前端。"""


def _lines(value):
    """把数组 / 多行文本统一成"去空行、去空白"的字符串列表。"""
    if value is None:
        return []
    if isinstance(value, str):
        parts = [value]
    elif isinstance(value, (list, tuple)):
        parts = [v for v in value if v is not None]
    else:
        parts = [value]
    out = []
    for item in parts:
        text = item if isinstance(item, str) else str(item)
        for line in text.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
            line = line.strip()
            if line:
                out.append(line)
    return out


REQ_STATUSES = ("draft", "frozen", "stale")


def _req_int(value, default=0):
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _norm_requirements_meta(raw):
    """需求文档的冻结元数据（来自 AI 讨论）；只收白名单字段。"""
    if not isinstance(raw, dict):
        return None
    status = str(raw.get("status") or "").strip().lower()
    if status not in REQ_STATUSES:
        return None
    decisions = []
    for item in (raw.get("decisions") or [])[:200]:
        if not isinstance(item, dict):
            continue
        decisions.append({
            "id": str(item.get("id") or "")[:20],
            "question": str(item.get("question") or "")[:300],
            "choice": str(item.get("choice") or "")[:300],
            "by": str(item.get("by") or "")[:40],
            "at": str(item.get("at") or "")[:40],
            "note": str(item.get("note") or "")[:300],
        })
    meta = {
        "status": status,
        "version": max(1, _req_int(raw.get("version"), 1)),
        "gate": str(raw.get("gate") or "")[:40],
        "frozen_at": str(raw.get("frozen_at") or "")[:40],
        "frozen_by": str(raw.get("frozen_by") or "")[:80],
        "decisions": decisions,
        "acceptance_total": _req_int(raw.get("acceptance_total")),
        "gate_counts": (raw.get("gate_counts")
                        if isinstance(raw.get("gate_counts"), dict) else {}),
        "reopen_history": [str(x)[:300] for x in (raw.get("reopen_history") or [])[:20]
                           if str(x).strip()],
        "reopened_at": str(raw.get("reopened_at") or "")[:40],
        "edited_at": str(raw.get("edited_at") or "")[:40],
    }
    draft = raw.get("draft")
    if isinstance(draft, dict):
        meta["draft"] = draft
    return meta


def normalize_spec(body, spec_id=None):
    """把前端提交的规格整理成规范结构；不合法时抛 SpecError。"""
    name = (body.get("name") or "").strip()
    if not name:
        raise SpecError("请填写规格名称")
    if len(name) > 80:
        raise SpecError("规格名称太长（最多 80 字）")

    raw_modules = body.get("modules") or []
    if not isinstance(raw_modules, list):
        raise SpecError("modules 必须是数组")
    if len(raw_modules) > 20:
        raise SpecError("一份规格最多 20 个模块")
    modules = []
    used_ids = set()
    for i, m in enumerate(raw_modules, 1):
        if isinstance(m, str):
            m = {"name": m}
        if not isinstance(m, dict):
            raise SpecError("第 %d 个模块格式不正确" % i)
        mname = (m.get("name") or "").strip()
        if not mname:
            raise SpecError("第 %d 个模块缺少名称" % i)
        if len(mname) > 60:
            raise SpecError("第 %d 个模块名称太长（最多 60 字）" % i)
        module_id = (m.get("id") or "").strip()
        if not re.match(r"^[A-Za-z][A-Za-z0-9_-]{0,63}$", module_id) or module_id in used_ids:
            module_id = "M%d" % i
            suffix = 2
            while module_id in used_ids:
                module_id = "M%d-%d" % (i, suffix)
                suffix += 1
        used_ids.add(module_id)
        priority = (m.get("priority") or "P1").strip().upper()
        if priority not in SPEC_MODULE_PRIORITIES:
            priority = "P1"
        modules.append({
            "id": module_id,
            "name": mname,
            "goal": (m.get("goal") or "").strip()[:200],
            "priority": priority,
            "acceptance": _lines(m.get("acceptance"))[:10],
            # 文档里的「模块划分表」带依赖列：保留下来，分解任务时据此排先后
            "deps": [d for d in _lines(m.get("deps"))
                     if re.match(r"^[A-Za-z][A-Za-z0-9_-]{0,63}$", d)][:20],
        })

    text = (body.get("body") or "").strip()
    if not text and not modules:
        raise SpecError("设计规格至少要写正文，或者列一个模块")

    summary = (body.get("summary") or "").strip()[:200]
    if not summary:
        first = next((ln.strip() for ln in text.split("\n") if ln.strip()), "")
        summary = first[:60] or name

    return {
        "id": spec_id,
        "name": name,
        "summary": summary,
        "body": text,
        "modules": modules,
        "constraints": _lines(body.get("constraints"))[:20],
        # 需求讨论冻结出来的文档带这份元数据；手写的规格没有
        "requirements": _norm_requirements_meta(body.get("requirements")),
    }


class SpecStore:
    """设计规格落盘仓库（data/specs.json）。

    与工作流仓库分开：规格是输入，工作流是产物；改规格不影响已发布的流程图。
    """

    def __init__(self, path=SPEC_PATH):
        self.lock = threading.RLock()
        self.path = path
        self.specs = {}
        self._load()

    def _load(self):
        try:
            with open(self.path, encoding="utf-8") as f:
                self.specs = json.load(f)
            for spec in self.specs.values():
                spec.setdefault("revision", 1)
                spec["content_hash"] = _spec_hash(spec)
        except Exception:
            self.specs = {}
            self._seed()
            self._flush()

    def _seed(self):
        spec = normalize_spec({
            "name": "登录功能设计规格",
            "summary": WORKFLOW.get("requirement", ""),
            "body": "为系统实现用户名密码登录：支持记住登录态、失败重试锁定、登录日志审计。",
            "modules": [
                {"name": "账号与登录", "goal": "用户名密码登录、记住登录态", "priority": "P0",
                 "acceptance": ["连续 5 次输错锁定 15 分钟", "登录态可保持 7 天"]},
                {"name": "安全审计", "goal": "登录日志与异常告警", "priority": "P1",
                 "acceptance": ["每次登录写入审计日志"]},
            ],
            "constraints": ["不新增第三方依赖", "密码只存哈希"],
        }, spec_id="SP1")
        spec["created_at"] = _now_iso()
        spec["updated_at"] = spec["created_at"]
        spec["revision"] = 1
        spec["content_hash"] = _spec_hash(spec)
        self.specs["SP1"] = spec

    def _flush(self):
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(self.specs, f, ensure_ascii=False, indent=2)
        os.replace(tmp, self.path)

    # ---- 查询 ----
    def list(self):
        with self.lock:
            items = sorted(self.specs.values(), key=lambda s: s.get("updated_at") or "",
                           reverse=True)
            return [{
                "id": s["id"], "name": s["name"], "summary": s.get("summary", ""),
                "module_count": len(s.get("modules", [])),
                "modules": [m["name"] for m in s.get("modules", [])],
                "revision": s.get("revision", 1),
                "content_hash": s.get("content_hash") or _spec_hash(s),
                "updated_at": s.get("updated_at"),
                "requirements_status": (s.get("requirements") or {}).get("status") or "",
                "requirements_version": (s.get("requirements") or {}).get("version") or 0,
            } for s in items]

    def get(self, spec_id):
        with self.lock:
            spec = self.specs.get(spec_id)
            return _clone(spec) if spec else None

    def _next_id(self):
        n = len(self.specs) + 1
        while ("SP%d" % n) in self.specs:
            n += 1
        return "SP%d" % n

    # ---- 写入 ----
    def create(self, body):
        spec = normalize_spec(body)
        with self.lock:
            spec["id"] = self._next_id()
            spec["created_at"] = spec["updated_at"] = _now_iso()
            spec["revision"] = 1
            spec["content_hash"] = _spec_hash(spec)
            self.specs[spec["id"]] = spec
            self._flush()
            return _clone(spec)

    def update(self, spec_id, body):
        spec = normalize_spec(body, spec_id=spec_id)
        with self.lock:
            old = self.specs.get(spec_id)
            if not old:
                return None, "规格不存在"
            old_meta = old.get("requirements") or {}
            new_meta = spec.get("requirements")
            new_hash = _spec_hash(spec)
            if not new_meta:
                # 前端表单保存不会带 requirements：继承旧元数据；
                # 但内容真被改过的话，这份冻结版就不算冻结了，降级 stale。
                new_meta = dict(old_meta) if old_meta else None
                if (new_meta and new_meta.get("status") == "frozen"
                        and (old.get("content_hash") or "") != new_hash):
                    new_meta["status"] = "stale"
                    new_meta["edited_at"] = _now_iso()
                    new_meta["reopen_history"] = (new_meta.get("reopen_history") or []) + [
                        "%s 冻结内容被人工修改（v%s 之后本次保存）"
                        % (_now_iso(), _req_int(old_meta.get("version"), 1))]
            elif old_meta:
                # 带着元数据来 = 新一轮讨论的正式冻结，以它为准，版本号不许倒退。
                new_meta["version"] = max(_req_int(new_meta.get("version"), 1),
                                          _req_int(old_meta.get("version"), 1))
            if new_meta:
                spec["requirements"] = _norm_requirements_meta(new_meta)
            spec["created_at"] = old.get("created_at") or _now_iso()
            spec["updated_at"] = _now_iso()
            spec["revision"] = int(old.get("revision") or 1) + 1
            spec["content_hash"] = new_hash
            self.specs[spec_id] = spec
            self._flush()
            return _clone(spec), None

    def reopen_requirements(self, spec_id, reason=""):
        """人工重开：冻结版本降为 stale，重开原因记进 reopen_history。"""
        with self.lock:
            spec = self.specs.get(spec_id)
            if not spec:
                return None, "规格不存在"
            meta = spec.get("requirements") or {}
            if not meta:
                return None, "这份规格不是从需求讨论冻结出来的，没有可重开的版本"
            if meta.get("status") == "stale":
                return None, "已经是待重开状态"
            meta["status"] = "stale"
            meta["reopened_at"] = _now_iso()
            history = (meta.get("reopen_history") or []) + [
                "%s %s" % (_now_iso(), (reason or "人工重开")[:200])]
            meta["reopen_history"] = history
            meta["decisions"] = (meta.get("decisions") or []) + [{
                "id": "R%d" % len(history),
                "question": "重开需求文档 v%s" % (meta.get("version") or 1),
                "choice": (reason or "需要重新讨论")[:300],
                "by": "人工", "at": _now_iso(), "note": ""}]
            spec["requirements"] = meta
            spec["updated_at"] = _now_iso()
            spec["revision"] = int(spec.get("revision") or 1) + 1
            spec["content_hash"] = _spec_hash(spec)
            self._flush()
            return _clone(spec), None

    def delete(self, spec_id):
        """删除一份规格；只动 data/specs.json，已生成的工作流草稿不受影响。"""
        with self.lock:
            if spec_id not in self.specs:
                return False, "规格不存在"
            removed = self.specs.pop(spec_id)
            self._flush()
            return True, removed.get("name") or spec_id

    def delete_many(self, ids):
        """批量删除：返回 (删掉的 id, 本来就不存在的 id)；只落盘一次。"""
        deleted, missing = [], []
        with self.lock:
            for spec_id in ids:
                if spec_id in self.specs:
                    self.specs.pop(spec_id, None)
                    deleted.append(spec_id)
                else:
                    missing.append(spec_id)
            if deleted:
                self._flush()
        return deleted, missing


STORE = Store()
ARCHIVE = RunArchive(os.path.join(DATA_DIR, "runs.json"))
SPECS = SpecStore()


# --------------------------------------------------------------------------
# PM Agent：设计规格 → 任务清单（T3）
#
# 输入是规格里的模块、验收条款与全局约束，输出是可直接编排的 tasks[]。
# 这里是确定性的规则式分解：可解释、可复现、不依赖外部模型；将来接真实模型
# 时只换 decompose_spec 的实现，tasks 的字段契约不变。
# --------------------------------------------------------------------------
TASK_ROLE_RULES = (
    ("前端", ("前端", "页面", "界面", "交互", "组件", "样式", "小程序", "客户端", "表单")),
    ("后端", ("接口", "服务", "数据库", "存储", "后端", "api", "并发", "幂等", "算法", "回调", "任务",
              "查询", "校验", "处理")),
    ("测试", ("测试", "用例", "回归", "压测")),
    # “容量”“发布”可能是业务参数或业务动作（如教室容量、商品发布），不是
    # 运维任务的充分条件；只有明确的部署/运维语境才归到运维，否则商品审核、
    # 查询统计类模块会被错拆成 healthcheck 脚本，业务实现反而无人负责。
    ("运维", ("部署", "监控", "运维", "扩容", "上线", "发布上线", "生产发布", "版本发布",
              "值班", "容量规划", "容量评估")),
)
TASK_PRIORITY_ESTIMATE = {"P0": 5, "P1": 3, "P2": 2}
TASK_DESIGN_WORDS = ("接口", "数据模型", "数据表", "流程", "架构", "算法", "协议",
                     "状态机", "对账", "回调")


def _single_script_entry(text):
    """从规格约束里找“单文件脚本”的入口文件名；找不到返回空串。

    只认约束里明确出现“单个/单文件/单脚本”+ *.py 的写法，不猜普通项目入口。
    """
    for clause in str(text or "").split("\n"):
        if not re.search(r"单文件|单个.{0,30}(?:脚本|文件|\.py)|单脚本", clause):
            continue
        for name in re.findall(
                r"(?<![\w/])([A-Za-z_][A-Za-z0-9_\-]*\.py)(?![\w/])", clause):
            if name in ("setup.py", "conftest.py", "__init__.py") or name.startswith("test_"):
                continue
            return name
    return ""


def _project_profile(spec):
    """从完整规格识别项目技术形态，供 PM 分割和测试编排共用。

    强判定“纯前端静态工具”；Python 项目再从全局约束里抽出
    “单文件 + 仅标准库”这类硬约束（entry/single_file/stdlib_only），
    避免骨架模板把规格要求的单文件脚本改写成 Flask/src 工程。
    没命中任何约束时保持原来的通用 Python 规则。
    """
    parts = [spec.get("name"), spec.get("summary"), spec.get("body")]
    parts.extend(spec.get("constraints") or [])
    for module in (spec.get("modules") or []):
        parts.extend([module.get("name"), module.get("goal")])
        parts.extend(module.get("acceptance") or [])
    text = " ".join(str(item or "") for item in parts).lower()
    frontend = any(mark in text for mark in (
        "纯前端", "前端单页", "浏览器本地", "浏览器端", "客户端本地",
    ))
    no_backend = any(mark in text for mark in (
        "无后端", "不依赖后端", "无需后端", "不上传服务器", "不上传服务端",
        "无服务器", "no backend",
    ))
    if frontend and no_backend:
        return {
            "project_type": "frontend_static",
            "language": "javascript",
            "test_runner": "node",
            "entry": "",
            "single_file": False,
            "stdlib_only": False,
        }
    constraints_text = "\n".join(str(c or "") for c in (spec.get("constraints") or []))
    entry = _single_script_entry(constraints_text)
    single_file = bool(entry) or bool(re.search(
        r"单文件|单个.{0,30}(?:脚本|文件|\.py)|单脚本", constraints_text))
    stdlib_only = bool(re.search(
        r"标准库|不引入第三方|不依赖第三方|无第三方|零依赖|仅用内置|stdlib",
        constraints_text.lower()))
    return {
        "project_type": "python_service",
        "language": "python",
        "test_runner": "pytest",
        "entry": entry,
        "single_file": single_file,
        "stdlib_only": stdlib_only,
    }


def _task_role(text, profile=None):
    """按任务描述猜执行角色；猜不到就归后端。"""
    if (profile or {}).get("project_type") == "frontend_static":
        return "前端"
    if (profile or {}).get("single_file"):
        # 单文件 Python 脚本的所有功能都在同一个入口文件内，不存在前端/运维拆分。
        return "后端"
    low = (text or "").lower()
    for role, words in TASK_ROLE_RULES:
        if any(w in low for w in words):
            return role
    return "后端"


def _needs_design(module):
    """P0 模块，或描述里带接口/数据模型这类词的模块，单独出一条设计任务。"""
    if module.get("priority") == "P0":
        return True
    text = ((module.get("name") or "") + " " + (module.get("goal") or "")).lower()
    return any(w in text for w in TASK_DESIGN_WORDS)


def _task_depth(tasks):
    """最长依赖链层数；顺带找出没有后继的收尾任务。"""
    by_id = {t["id"]: t for t in tasks}
    memo = {}

    def depth(tid):
        if tid in memo:
            return memo[tid]
        task = by_id.get(tid)
        if not task:
            return 0
        memo[tid] = 1 + max([depth(d) for d in task["depends_on"]] or [0])
        return memo[tid]

    return max([depth(t["id"]) for t in tasks] or [0])


# 五段式工程阶段：设计 → 编码 → 测试 → 评审 → 交付
PHASES = ("设计", "编码", "测试", "评审", "交付")
PHASE_OF = {
    "foundation": "设计", "design": "设计", "implementation": "编码",
    "verification": "测试", "review": "评审", "integration": "测试", "delivery": "交付",
    "contract": "编码",
}
# 这些任务一次只交付一个完整文件/产物，不再拆流程级子步骤。
CODE_WRITE_TASK_KINDS = (
    "implementation", "api", "data", "foundation", "assembly",
    "integration", "delivery", "contract",
)


def _module_slug(module):
    """给文件路径用的稳定短名：优先 ASCII，中文名退回 M1/M2。"""
    raw = (module.get("name") or "").strip().lower()
    ascii_part = re.sub(r"[^a-z0-9]+", "-", raw).strip("-")
    if len(ascii_part) >= 3:
        return ascii_part[:24]
    return (module.get("id") or "m1").lower()


def _python_slug(module):
    """Python 包/模块名必须可 import：ASCII 标识符、下划线分隔、不以数字开头。"""
    raw = (module.get("name") or "").strip().lower()
    ascii_part = re.sub(r"[^a-z0-9]+", "_", raw).strip("_")
    if len(ascii_part) < 3:
        ascii_part = re.sub(r"[^a-z0-9]+", "_", (module.get("id") or "m1").lower()).strip("_")
    if not ascii_part:
        ascii_part = "m1"
    if ascii_part[0].isdigit():
        ascii_part = "m_" + ascii_part
    import keyword as _keyword
    if _keyword.iskeyword(ascii_part):
        ascii_part = ascii_part + "_module"
    return ascii_part[:24]


def _impl_files(module, role, profile=None):
    """按角色给出该模块的落地文件——写代码的 Agent 需要明确的落点。"""
    slug = _module_slug(module)
    py_slug = _python_slug(module)
    if (profile or {}).get("project_type") == "frontend_static":
        return ["src/modules/%s.js" % slug, "src/styles/%s.css" % slug]
    if role == "前端":
        return ["src/%s/view.js" % slug, "src/%s/style.css" % slug]
    if role == "运维":
        return ["deploy/%s.md" % slug, "src/%s/healthcheck.py" % py_slug]
    return ["src/%s/service.py" % py_slug, "src/%s/models.py" % py_slug]


def _api_files(module):
    """接口实现任务的文件落点；业务实现任务只负责 service/models。"""
    return ["src/api/%s.py" % _python_slug(module)]


def _impl_how(module, role, acceptance, profile=None):
    slug = _module_slug(module)
    py_slug = _python_slug(module)
    if (profile or {}).get("project_type") == "frontend_static":
        base = ("原生 JavaScript + HTML/CSS 在浏览器本地实现；业务能力通过 ES module "
                "导出，不创建 Python/FastAPI 后端，不发起文件上传请求")
    elif role == "前端":
        base = ("原生 JS + SVG 直接操作 DOM，不引入构建链；先写静态结构与样式，"
                "再接 src/%s/service.py 暴露的接口" % py_slug)
    elif role == "运维":
        base = "写部署说明与健康检查脚本，用 python 跑一次自检"
    else:
        base = ("Python 标准库实现：models.py 放数据模型与校验，service.py 放业务逻辑与接口路由，"
                "不引第三方依赖")
    if acceptance:
        base += "；完成后按验收条款逐条自查，测试留给后面的测试节点"
    return base


def _impl_what(module, acceptance):
    name = module.get("name") or "模块"
    goal = (module.get("goal") or "").strip()
    text = "交付「%s」的可运行实现" % name
    if goal:
        text += "：%s" % goal[:80]
    if acceptance:
        text += "；满足 %d 条验收（%s）" % (
            len(acceptance), "；".join(str(a)[:30] for a in acceptance[:2]))
    return text


# 常见实体词表：中文名 → (单数, 复数)。命中时表名/符号名才像 users，
# 而不是把模块 id 当表名；没命中就退化成模块 slug。
ENTITY_GLOSS = {
    "用户": ("user", "users"), "账号": ("account", "accounts"), "会员": ("member", "members"),
    "订单": ("order", "orders"), "商品": ("product", "products"), "库存": ("stock", "stock"),
    "支付": ("payment", "payments"), "退款": ("refund", "refunds"), "对账": ("reconcile", "reconciles"),
    "账单": ("bill", "bills"), "审核": ("review", "reviews"), "审批": ("approval", "approvals"),
    "消息": ("message", "messages"), "通知": ("notice", "notices"), "邮件": ("mail", "mails"),
    "文件": ("file", "files"), "角色": ("role", "roles"), "权限": ("permission", "permissions"),
    "日志": ("log", "logs"), "任务": ("task", "tasks"), "项目": ("project", "projects"),
    "评论": ("comment", "comments"), "优惠券": ("coupon", "coupons"), "购物车": ("cart", "carts"),
    "信息流": ("feed", "feeds"), "推荐": ("feed", "feeds"), "笔记": ("note", "notes"),
    "点赞": ("like", "likes"), "关注": ("follow", "follows"), "告警": ("alert", "alerts"),
    "草稿": ("draft", "drafts"), "内容": ("post", "posts"), "风控": ("risk", "risks"),
}
ENTITY_SUFFIX = ("功能实现", "功能", "实现", "模块", "管理", "服务", "接口", "页面", "系统", "流程", "设计")


def _entity_of(module):
    """猜这个模块围绕哪个实体：优先常见词表，其次剥掉“功能/模块/实现”这类后缀。"""
    name = (module.get("name") or "").strip()
    text = name + " " + (module.get("goal") or "")
    for cn, pair in ENTITY_GLOSS.items():
        if cn in text:
            return cn, pair[0], pair[1]
    base = name
    for suffix in ENTITY_SUFFIX:
        if base.endswith(suffix) and len(base) > len(suffix):
            base = base[:-len(suffix)]
            break
    base = base.strip() or (module.get("name") or "业务")
    fallback = _module_slug(module).replace("-", "_")
    if re.match(r"^m\d+$", fallback):
        fallback = "item"
    plural = fallback if fallback.endswith("s") else fallback + "s"
    return base, fallback, plural


def _step_files(steps):
    """子步骤里显式写到的文件，按出现顺序去重。"""
    seen, files = set(), []
    for step in steps or []:
        path = str(step.get("file") or "").strip()
        if path and path not in seen:
            seen.add(path)
            files.append(path)
    return files


# 能力词表：一条“要做什么”的小句命中这里，就得到落点文件、计划符号和判定标准。
# 它描述的是“代码形态”（校验/鉴权/状态机/查询…），不是某个具体功能，
# 所以换一个规格仍然适用；没命中的小句退回 service.py，由标题去定位。
CAPABILITIES = [
    (("登录", "认证", "鉴权"), "service.py",
     ["login()", "issue_token()"], "正确凭证能换到令牌，错误凭证被拒",
     "校验凭证 → 签发令牌，失败分支与错误码明确"),
    (("密码", "哈希", "加密"), "security.py",
     ["hash_password()", "verify_password()"], "明文不落库，正确密码可通过",
     "加盐后单向哈希；校验复用同一算法"),
    (("验证码", "短信", "邮件"), "notify.py",
     ["send_code()", "verify_code()"], "验证码可发送、可校验、会过期",
     "生成带有效期的码，校验成功后作废"),
    (("令牌", "会话", "登录态", "token"), "service.py",
     ["issue_token()", "verify_token()"], "有效期内可换到令牌，过期被拒",
     "签发与校验成对出现，过期时间可配置"),
    (("锁定", "失败次数", "限流"), "service.py",
     ["record_failure()", "is_locked()"], "达到阈值后拒绝，冷却后恢复",
     "失败计数 + 冷却窗口"),
    (("注册", "查重", "唯一"), "service.py",
     ["create_{s}()", "exists_{s}()"], "重复输入被拒，且不写脏数据",
     "先查重再写入"),
    (("支付", "扣款", "收款"), "service.py",
     ["create_payment()", "mark_paid()"], "金额与状态正确",
     "金额用最小货币单位，状态单向流转"),
    (("退款",), "service.py",
     ["refund()"], "退款后状态可回滚",
     "记录原单号、金额与原因"),
    (("对账",), "service.py",
     ["reconcile()"], "差异能逐条列出来",
     "按日切分，输出差异清单"),
    (("回调", "幂等"), "service.py",
     ["handle_callback()"], "重复回调不重复入账",
     "按事件 id 去重"),
    (("审核", "审批", "驳回"), "service.py",
     ["approve()", "reject()"], "非法状态流转被拒",
     "状态机限定合法边"),
    (("列表", "分页", "搜索", "筛选"), "service.py",
     ["list_{p}()"], "空结果与越界页不报错",
     "参数边界收紧，返回总数"),
    (("导入", "导出"), "service.py",
     ["import_rows()", "export_rows()"], "格式错误有明确提示",
     "逐行校验后入库"),
    (("权限", "角色", "越权"), "security.py",
     ["check_permission()"], "越权请求被拒",
     "按角色与资源判定"),
    (("日志", "审计", "留痕"), "audit.py",
     ["log_event()"], "事件字段完整、可按条件查询",
     "只追加不改写"),
    (("通知", "推送", "消息"), "notify.py",
     ["send_notice()"], "发送失败有重试与记录",
     "失败落库，可重放"),
    (("缓存",), "cache.py",
     ["get_cache()", "set_cache()"], "命中、失效都符合预期",
     "带 TTL 与显式失效"),
    (("定时", "调度", "重试"), "jobs.py",
     ["run_job()"], "重复执行不产生重复数据",
     "带幂等键"),
    (("上传", "文件"), "storage.py",
     ["save_file()"], "类型与大小被校验",
     "白名单 + 大小上限"),
    (("清理", "过期", "保留"), "jobs.py",
     ["purge_expired()"], "过期数据被清掉，未过期保留",
     "按时间阈值扫描"),
    (("模型", "字段", "实体", "表结构"), "models.py",
     ["class {cls}", "validate_{s}()"], "非法字段被拒",
     "数据类 + 校验函数"),
]


def _brief(text, limit=80):
    """单行摘要：去掉换行与多余空白，超长截断并加省略号。"""
    line = re.sub(r"\s+", " ", str(text or "")).strip()
    return line if len(line) <= limit else line[:limit - 1] + "…"


def _clauses(text):
    """把目标拆成可执行的小句：按逗号/分号/句号切开，去掉序号与空白。

    “并且/同时/以及”不再单切：它们后面往往是一个动作的补语，切开后会得到
    “不依赖定时器累加”这种没有谓语的半句，变成不可能完成的子步骤。
    切完仍然很短、又没有动作词的碎片，按原顺序并回上一句。
    括号与引号里的内容不切，避免把 JSON 示例切成碎片标题。
    """
    parts, buf = [], []
    depth, quote, escape = 0, "", False
    for ch in str(text or ""):
        if quote:
            buf.append(ch)
            if escape:
                escape = False
            elif ch == "\\":
                escape = True
            elif ch == quote:
                quote = ""
            continue
        if ch in ("'", '"') and depth > 0:
            quote = ch
            buf.append(ch)
            continue
        if ch in "([{":
            depth += 1
        elif ch in ")]}":
            depth = max(0, depth - 1)
        if ch in "，,；;。\n" and depth == 0:
            parts.append("".join(buf))
            buf = []
            continue
        buf.append(ch)
    if buf:
        parts.append("".join(buf))
    out = []
    for p in parts:
        p = p.strip(" \t\u3000·、0123456789.（）()")
        if len(p) < 2 or p in out:
            continue
        if out and len(p) <= 8 and not _has_action(p) and _cap_of(p) is None:
            out[-1] = "%s，%s" % (out[-1], p)
            continue
        out.append(p)
    return out


NEGATION_WORDS = ("不需要", "无需", "不用", "不必", "禁止", "不得", "不要", "不支持",
                  "不提供", "不涉及", "不做", "不能", "不允许", "没有", "免于", "免")


def _negated_at(low, idx):
    """能力词前面紧挨着否定词（如“不需要登录”“免登录”）时返回 True。"""
    for neg in NEGATION_WORDS:
        pos = low.rfind(neg, 0, idx)
        if pos >= 0 and idx - (pos + len(neg)) <= 6:
            return True
    return False


def _cap_of(clause, hint=""):
    """小句 → 能力条目。

    同一个词可能命中多条（“登录日志”既能算登录也能算审计），所以先看
    模块名里有没有这个词——模块叫“安全审计”时，日志优先于登录。
    被否定的能力词不算（“不需要登录”不能生成 login()/issue_token()）。
    """
    low = clause.lower()
    hint_low = (hint or "").lower()
    best, best_key = None, None
    for item in CAPABILITIES:
        for k in item[0]:
            k_low = k.lower()
            if k_low not in low:
                continue
            if _negated_at(low, low.index(k_low)):
                continue
            pos = [hint_low.index(x) for x in item[0] if x in hint_low]
            key = (1 if pos else 0, -(min(pos) if pos else 10 ** 6),
                   -low.index(k_low), len(k_low))
            if best_key is None or key > best_key:
                best, best_key = item, key
    return best


# 约束/质量属性用词 vs 动作/落点用词。子步骤的标题必须是“要写什么”，
# 不能是“要满足什么”——后者没有可实现的符号，模型只能写解释性文字，
# 语法门必然报“第 1 行：invalid syntax”，然后整条任务反复重试。
CONSTRAINT_HINT_RE = re.compile(
    r"响应时间|响应|耗时|延迟|性能|吞吐|并发|离线|断网|无网络|纯单机|可用性|稳定性|"
    r"兼容|内存|体积|包体|带宽|不超过|小于|大于|以内|至少|验收|通过率|准确率|覆盖率|%|毫秒|ms")
ACTION_HINT_RE = re.compile(
    r"校验|验证|计算|渲染|绘制|生成|保存|写入|读取|存储|加载|查询|筛选|排序|导出|导入|"
    r"发送|推送|通知|同步|解析|转换|压缩|解码|编码|匹配|合并|拆分|统计|计数|更新|删除|"
    r"新增|创建|注册|登录|鉴权|加密|解密|签名|去重|重试|回滚|调度|轮询|恢复|续算|启动|"
    r"停止|暂停|继续|结束|计时|倒计时|记录|上报|绑定|解绑|挂载|监听|处理|格式化|映射|"
    r"装配|定义|声明|建立|搭建|实现|编写|设计|接通|补齐|提供|维护|展示|显示|管理")


def _has_action(text):
    return bool(ACTION_HINT_RE.search(str(text or "")))


def _is_constraint_clause(clause, cap=None):
    """这条小句是“约束”吗？命中能力词表的一律当实现，保持原有行为。"""
    text = str(clause or "")
    if not text:
        return False
    if text.startswith("满足约束") or text.startswith("并确保"):
        return True
    low = text.lower()
    for item in CAPABILITIES:
        for k in item[0]:
            idx = low.find(k.lower())
            if idx >= 0 and _negated_at(low, idx):
                return True
    if cap:
        return False
    if not CONSTRAINT_HINT_RE.search(text):
        return False
    if _has_action(text):
        return bool(re.search(r"小于|大于|不超过|以内|至少|%|毫秒|ms|响应时间", text))
    return True


def _constraint_step(module, acceptance, svc, cn):
    """整条目标都是约束时的兜底步骤：把验收口径落成可调用的自检函数。"""
    detail = "；".join(_brief(str(a), 50) for a in (acceptance or [])[:2])
    detail = detail or "把验收口径落成可调用的检查函数"
    return {"title": "实现%s的可校验约束" % cn,
            "how": ("写 %s：把验收口径落成可调用的保障/自检函数（例如 ensure_offline_mode()、"
                    "measure_response_ms()），返回可断言的布尔值或整数毫秒；数值用整数常量，"
                    "不要写 0.2秒、200ms 这类字面量。需要满足：%s" % (svc, detail)),
            "file": svc, "symbols": ["ensure_offline_mode()", "measure_response_ms()"],
            "assertion": detail, "est_lines": 25}


def _impl_steps(module, role, acceptance, has_data=False, has_api=False, profile=None):
    """功能实现类任务的子步骤：从“这个模块要做什么”拆，不套固定模板。

    - 每个小句一步，标题就是那句话，做到哪写到哪；
    - 命中能力词表时给出落点文件、计划符号、判定标准；
    - 测试不在这里做（单元测试是后面测试节点的事），
      已经单独拆出数据任务/接口任务时，这里也不重复建表、写路由。
    """
    cn, single, plural = _entity_of(module)
    slug = _module_slug(module)
    py_slug = _python_slug(module)
    svc = "src/%s/service.py" % py_slug
    api = "src/api/%s.py" % py_slug
    cls = "".join(part.capitalize() for part in single.split("_"))

    if role != "后端" or (profile or {}).get("project_type") == "frontend_static":
        files = _impl_files(module, role, profile)
        view = files[0]
        css = files[1] if len(files) > 1 else files[0]
        frontend_static = (profile or {}).get("project_type") == "frontend_static"
        interaction_how = (
            "在 %s 实现并导出可独立测试的本地业务函数，由 mount(root) 接入 DOM；"
            "输入、返回值和错误分支逐条满足验收，压缩/处理必须在浏览器本地完成，"
            "禁止 fetch/XHR 上传或依赖后端" % view
            if frontend_static else "写 %s：渲染、事件、异常提示" % view)
        return [{"title": "搭%s的页面结构" % cn, "how": "写 %s：骨架、空态、加载态" % css,
                 "file": css, "symbols": [], "assertion": "页面能打开且结构完整",
                 "est_lines": 40},
                {"title": "接%s的数据与交互" % cn, "how": interaction_how,
                 "file": view,
                 "symbols": (["mount(root)", "可独立测试的本地业务函数"]
                             if frontend_static else []),
                 "assertion": "交互有反馈，异常态可见",
                 "est_lines": 40}]

    goal = module.get("goal") or ""
    clauses = _clauses(goal)[:5] or [module.get("name") or "业务逻辑"]
    steps, used_models, deferred = [], False, []
    hint = module.get("name") or ""
    for clause in clauses:
        cap = _cap_of(clause, hint)
        if _is_constraint_clause(clause, cap):
            # “响应时间小于 0.2 秒”“纯单机离线运行”是验收口径，不是代码落点：
            # 不建子步骤，改为挂到同文件的实现步骤上作为硬性约束。
            deferred.append(clause)
            continue
        if cap:
            fname = cap[1]
            used_models = used_models or fname == "models.py"
            steps.append({
                "title": _brief(clause, 40),
                "how": cap[4],
                "file": "src/%s/%s" % (py_slug, fname),
                "symbols": [s.replace("{s}", single).replace("{p}", plural) for s in cap[2]],
                "assertion": cap[3],
                "est_lines": 25,
            })
        else:
            steps.append({"title": _brief(clause, 40),
                          "how": "写 %s：把这条行为落成函数，入参、返回值、失败分支写清楚" % svc,
                          "file": svc, "symbols": [], "assertion": _brief(clause, 40),
                          "est_lines": 25})
    if deferred and steps:
        tail = "；".join(_brief(c, 40) for c in deferred[:3])
        steps[-1]["how"] = "%s；同时必须满足（不得为了满足它写出非法字面量）：%s" % (
            steps[-1].get("how") or "", tail)
    if not steps:
        # 整个模块的目标都是约束（典型：“性能与离线约束”）：落成一个可调用的自检实现，
        # 否则会得到只写散文、必然卡在语法门的空转任务。
        steps.append(_constraint_step(module, acceptance, svc, cn))
    if not has_data and not used_models:
        steps.insert(0, {"title": "定义%s的数据结构" % cn,
                         "how": "写 src/%s/models.py：数据类 + 字段校验" % py_slug,
                         "file": "src/%s/models.py" % py_slug,
                         "symbols": ["class %s" % cls, "validate_%s()" % single],
                         "assertion": "字段与规格一致，非法输入被拒",
                         "est_lines": 25})
    if not has_api:
        steps.append({"title": "接通%s的调用入口" % cn,
                      "how": "写 %s：入参校验 → 调服务 → 统一返回体" % api,
                      "file": api, "symbols": ["POST /api/%s" % plural],
                      "assertion": "成功与失败两类返回结构一致",
                      "est_lines": 30})
    if len(steps) < 2:
        steps.append({"title": "补齐%s的失败分支" % cn,
                      "how": "写 %s：把拒绝、未找到、冲突各类错误码补齐" % svc,
                      "file": svc, "symbols": ["handle_error()"],
                      "assertion": "失败路径都有明确错误码", "est_lines": 15})
    return steps


def _test_steps(module, acceptance, profile=None):
    """测试节点：一条验收条款一条用例，最后统一跑一遍。"""
    slug = _module_slug(module)
    py_slug = _python_slug(module)
    node_test = (profile or {}).get("test_runner") == "node"
    test = ("tests/%s.test.mjs" % slug if node_test else "tests/test_%s.py" % py_slug)
    steps = []
    for i, a in enumerate((acceptance or [])[:6]):
        case_id = ("AC-%d" % (i + 1) if node_test else "test_ac%d_case" % (i + 1))
        steps.append({"title": "用例 AC-%d：%s" % (i + 1, _brief(a, 40)),
                      "how": (("写 %s：test('AC-%d ...', ...)；使用 node:test 与 "
                               "node:assert，只断言这一条") % (test, i + 1)
                              if node_test else
                              "写 %s::%s，上方标注 # acceptance: AC-%d，只断言这一条"
                              % (test, case_id, i + 1)),
                      "file": test, "symbols": [case_id if node_test else case_id + "()"],
                      "acceptance_id": "AC-%d" % (i + 1),
                      "assertion": str(a)[:80], "est_lines": 12})
    if not steps:
        steps = [{"title": "用例：正常路径",
                  "how": (("写 %s：node:test 正常路径") if node_test else
                          ("写 %s::test_ok")) % test,
                  "file": test, "symbols": ["smoke" if node_test else "test_ok()"], "assertion": "主流程通过",
                  "est_lines": 15},
                 {"title": "用例：异常路径",
                  "how": (("写 %s：node:test 异常路径") if node_test else
                          ("写 %s::test_bad")) % test,
                  "file": test, "symbols": ["bad input" if node_test else "test_bad()"], "assertion": "错误处理正确",
                  "est_lines": 15}]
    steps.append({"title": "运行测试并记录证据",
                  "how": (("node --test %s，把通过/失败/跳过数写进产物" % test)
                          if node_test else
                          "python -m pytest -q，把通过/失败/跳过数写进产物"),
                  "file": test, "symbols": [], "assertion": "退出码 0 且用例数大于 0",
                  "est_lines": 0})
    return steps


def _design_steps(module, acceptance, profile=None):
    """设计节点：把模块目标翻成接口/字段/错误码约定，不写实现。"""
    slug = _module_slug(module)
    doc = "docs/design-%s.md" % slug
    frontend = (profile or {}).get("project_type") == "frontend_static"
    steps = [{"title": "约定「%s」的%s" % (_brief(c, 34),
                                             "模块输入输出" if frontend else "接口与字段"),
              "how": ("写 %s：浏览器事件、模块函数、输入输出与异常状态" % doc
                      if frontend else "写 %s：请求/响应字段、类型、必填项" % doc),
              "file": doc, "assertion": "字段与规格一致，无遗漏"}
             for c in (_clauses(module.get("goal"))[:3] or [module.get("name") or "模块"])]
    steps.append({"title": "定义错误处理与返回结构",
                  "how": (("写 %s：成功、无效图片、浏览器不支持、压缩失败的界面状态" % doc)
                          if frontend else
                          ("写 %s：成功/参数错误/冲突/未授权各自的码与体" % doc)),
                  "file": doc, "assertion": "每个失败分支都有唯一错误码"})
    steps.append({"title": "对齐 %d 条验收条款" % len(acceptance or []),
                  "how": "逐条标注由哪个接口或字段满足，缺口单列"})
    return steps


def _steps_for(kind, module, role, acceptance, has_data=False, has_api=False, profile=None):
    """把任务拆成子步骤：每一步都写清"做什么 + 怎么做"，实现类尽量落到符号。"""
    slug = _module_slug(module)
    if kind == "foundation":
        if (profile or {}).get("project_type") == "frontend_static":
            return [
                {"title": "声明前端工程与测试命令", "file": "package.json",
                 "how": "写合法 JSON：type=module，scripts.test=node --test"},
                {"title": "建立浏览器单页入口", "file": "index.html",
                 "how": "写可直接打开的 HTML，加载 src/app.js 与 src/styles.css"},
                {"title": "建立前端启动模块", "file": "src/app.js",
                 "how": "使用 ES module 装配各功能模块，不调用后端 API"},
                {"title": "建立基础样式", "file": "src/styles.css",
                 "how": "写布局、状态提示、响应式和可访问性基础样式"},
                {"title": "写本地运行说明", "file": "README.md",
                 "how": "说明如何打开页面以及如何运行 node --test"},
            ]
        return [
            {"title": "建立目录与依赖清单", "file": "requirements.txt",
             "symbols": ["requirements.txt"], "est_lines": 5,
             "how": "创建 src/、tests/ 目录与 README.md；requirements.txt 写规格/设计实际需要的第三方依赖（规格未指定框架时留空，不要擅自引入）",
             "assertion": "目录结构就位，requirements.txt 列出实际使用的第三方包"},
            {"title": "建立可启动的应用入口", "file": "src/app.py",
             "symbols": ["create_app()", "__main__"], "est_lines": 30,
             "how": ("在 src/app.py 提供最小可启动入口：按规格/设计要求选型（未指定时可先提供可导入的 "
                     "create_app() 与 __main__ 启动骨架），if __name__ == '__main__' 的监听方式遵循规格；"
                     "src/__init__.py 可以导入它；不要 import 尚未创建的模块"),
             "assertion": "from src.app import create_app 能导入通过"},
            {"title": "建立测试基线", "file": "tests/test_smoke.py",
             "symbols": ["unittest"], "est_lines": 15,
             "how": "写 1 条骨架自检用例，确保 python -m pytest -q 能收集并跑通",
             "assertion": "python -m pytest -q 退出码 0"},
        ]
    if kind == "design":
        return _design_steps(module, acceptance, profile)
    if kind == "implementation":
        return _impl_steps(module, role, acceptance, has_data, has_api, profile)
    if kind == "verification":
        return _test_steps(module, acceptance, profile)
    if kind == "review":
        # 阶段4（评审）是"读代码 + 给结论"的一次性动作，没有可交付的代码片段，
        # 拆子步骤只会让画布上多出一层空节点、并诱导逐步审核逐条停下等人工。
        # 这里显式返回空列表：评审任务不带子步骤。
        return []
    if kind == "integration":
        if (profile or {}).get("project_type") == "frontend_static":
            return [{"title": "加载完整单页入口",
                     "how": "确认 index.html 能加载 src/app.js 与各功能 ES module"},
                    {"title": "验证本地处理与下载链路",
                     "how": "使用 Node 测试可执行的纯函数，并人工核对浏览器无上传请求"},
                    {"title": "全量回归",
                     "how": "node --test 执行全部 *.test.mjs 并记录通过数"}]
        return [{"title": "装配各模块入口", "how": "确认一份入口能同时加载所有模块的接口"},
                {"title": "端到端跑主流程", "how": "按第一个模块的目标串一条完整链路"},
                {"title": "全量回归", "how": "python -m pytest -q 跑一遍，对比改动前后"}]
    if kind == "delivery":
        return [{"title": "写运行说明", "how": "启动命令、端口、依赖版本"},
                {"title": "写配置项说明", "how": "环境变量、数据目录、默认值"},
                {"title": "列出已知风险与回滚", "how": "遗留问题、影响范围、怎么退回上一版"}]
    return [{"title": "执行任务", "how": "按验收标准完成"}]


ENDPOINT_RE = re.compile(r"\b(GET|POST|PUT|PATCH|DELETE)\s+(/api/[\w/{}\-.:]+)", re.I)
TABLE_HEAD_RE = re.compile(r"^\*\*\s*([A-Za-z_][\w]*)\s+([^*]{1,20}?表)\s*\*\*", re.M)
ENDPOINT_OWNER_ALIASES = {
    "auth": "认证 登录 用户", "login": "登录 认证 用户",
    "session": "会话 登录 认证 身份", "logout": "登出 退出",
    "users": "用户 账号", "profile": "资料 用户",
    "items": "物品 商品", "tasks": "任务",
    "audits": "审计 记录 日志", "trades": "交易 订单",
    "messages": "消息 会话", "reports": "举报 审核",
    "reviews": "评价 评审", "health": "健康 启动 服务",
    "classrooms": "教室 空教室 房间", "rooms": "房间 教室",
    "reservations": "预约 预订", "reservation": "预约 预订",
    "bookings": "预约 预订", "booking": "预约 预订",
    "mine": "我的 本人", "my": "我的 本人",
    "cancel": "取消", "checkin": "签到 到场",
    "maintenance": "维护 释放", "release": "释放 过期",
    "expired": "过期 释放",
}

def _bigrams(text):
    text = re.sub(r"[\s，,。.;；:：()（）\[\]/、*_`|-]+", "", text or "")
    return {text[i:i + 2] for i in range(len(text) - 1)}


BOLD_HEAD_RE = re.compile(r"^\*\*\s*([^*]{1,30}?)\s*\*\*\s*$")


def _doc_profile(spec):
    """从规格正文里抽"能变成任务"的证据：接口、数据表、模块细节段。

    这是"节点会随文档变"的关键：没有接口的规格不会凭空长出接口任务；
    文档里写了几张表、几个接口，任务里就能看到对应的工作项。
    """
    body = spec.get("body") or ""
    endpoints = []
    recent = ""
    for line in body.splitlines():
        mb = BOLD_HEAD_RE.match(line.strip())
        if mb:
            recent = mb.group(1)
        for m in ENDPOINT_RE.finditer(line):
            path = m.group(2).rstrip(".,;")
            item = (m.group(1).upper(), path)
            if item not in [(e[0], e[1]) for e in endpoints]:
                endpoints.append(item + (recent or path.split("/")[-1],))
    tables = []
    for m in TABLE_HEAD_RE.finditer(body):
        tables.append((m.group(1), m.group(2)))
    sections = {}
    for level, head, lines in _doc_sections(body):
        sections[head] = "\n".join(lines)[:4000]
    return {"endpoints": endpoints, "tables": tables[:10], "sections": sections}


def _doc_sections(text):
    """(level, title, lines) —— 只需要标题与紧随其后的正文。"""
    out, cur = [], None
    for line in text.splitlines():
        m = re.match(r"^(#{1,6})\s+(.*\S)\s*$", line)
        if m:
            cur = (len(m.group(1)), m.group(2).strip(), [])
            out.append(cur)
        elif cur is not None:
            cur[2].append(line)
    return out


_ENDPOINT_ID_RE = re.compile(
    r"^(?:\{[^{}\/]+\}|id[A-Za-z0-9_-]*|not[-_]?exist[-_]?id|\d+)$", re.I)
_ENDPOINT_ACTION_TOKENS = {
    "session", "login", "auth", "logout", "health", "maintenance",
    "checkin", "cancel", "release",
}


def _endpoint_route_key(path):
    """把文档里的具体 id 归一到同一个可比较路由键。"""
    raw = str(path or "").strip().strip("`")
    raw = raw.split("?", 1)[0].split("#", 1)[0].replace("\\", "/")
    if not raw.startswith("/"):
        return ""
    raw = re.sub(r"/+", "/", raw)
    trailing = len(raw) > 1 and raw.endswith("/")
    parts = []
    for segment in raw.strip("/").split("/"):
        if not segment:
            continue
        parts.append("{id}" if _ENDPOINT_ID_RE.fullmatch(segment) else segment.lower())
    result = "/" + "/".join(parts) if parts else "/"
    if trailing and result != "/":
        result += "/"
    return result


def _owner_of(label, modules):
    """这个接口/表属于哪个模块：模块名命中权重 2，目标描述命中权重 1。"""
    if not modules:
        return None
    lb = _bigrams(label)
    best, score = None, 0
    for m in modules:
        sc = (2 * len(lb & _bigrams(m.get("name") or ""))
              + len(lb & _bigrams(m.get("goal") or "")))
        if sc > score:
            best, score = m, sc
    return best if score >= 1 else None


def _endpoint_owner_label(label, path, method=""):
    """给英文 REST 路径补中文语义；参数位和动作语义必须参与归属判断。"""
    tokens = [part.lower() for part in re.split(r"[/{}_.:-]+", path or "") if part]
    aliases = []
    has_param = False
    for token in tokens:
        if token in ("api", "v1", "v2"):
            continue
        if _ENDPOINT_ID_RE.fullmatch(token):
            has_param = True
            continue
        if token in ENDPOINT_OWNER_ALIASES:
            aliases.append(ENDPOINT_OWNER_ALIASES[token])
    verb = str(method or "").upper()
    if verb == "GET" and has_param:
        aliases.append("查看 详情 单条")
    elif verb in ("POST", "PUT", "PATCH") and not has_param and not any(
            token in _ENDPOINT_ACTION_TOKENS for token in tokens):
        aliases.append("创建 新增")
    elif verb == "DELETE":
        aliases.append("删除")
    if aliases:
        return " ".join(aliases)
    return str(label or "").strip()


def _claim(label, modules, used):
    """一个接口/表只能归一个模块：已经认领过的不再重复分给别的模块。"""
    owner = _owner_of(label, modules)
    if owner is None or owner["id"] in used:
        return None
    used.add(owner["id"])
    return owner


def _endpoint_label(method, path):
    return "%s %s" % (method, path)


def _step_target_file(task, step, step_index):
    files = [str(p).replace("\\", "/").strip() for p in (task.get("files") or []) if p]
    explicit = []
    for key in ("file", "path"):
        if step.get(key):
            explicit.append(str(step[key]).replace("\\", "/").strip())
    explicit.extend(str(p).replace("\\", "/").strip() for p in (step.get("files") or []) if p)
    description = " ".join(str(step.get(k) or "") for k in ("title", "how"))
    explicit.extend(re.findall(r"(?:[\w.-]+/)*[\w.-]+\.(?:py|js|ts|tsx|jsx|html|css|json|md|sql)", description))
    for path in explicit:
        if path in files:
            return path
    if files:
        return files[min(step_index, len(files) - 1)]
    return ""


def _valid_run_id(run_id):
    """运行编号只允许字母数字与 ._-，防止把 ../ 拼进工作区路径。"""
    text = str(run_id or "")
    return bool(re.match(r"^[A-Za-z0-9][A-Za-z0-9._-]*$", text)) and ".." not in text


def _workspace_path(ws_dir, rel):
    """把任务里的相对路径解析到运行工作区内；越界或路径非法时返回空串（不判断文件是否存在）。"""
    if not ws_dir or not rel:
        return ""
    root = os.path.realpath(ws_dir)
    parts = [p for p in str(rel).replace("\\", "/").split("/") if p not in ("", ".")]
    if not parts or any(p == ".." for p in parts) or re.match(r"^[A-Za-z]:", parts[0]):
        return ""
    target = os.path.realpath(os.path.join(root, *parts))
    if target != root and not target.startswith(root + os.sep):
        return ""
    return target


# ---------- 成果展示：交付物清单 / 在线预览 / 交付包 / 试运行 ----------
DELIVERABLE_SKIP_DIRS = {
    ".autflow", ".venv", ".git", "node_modules", "__pycache__",
    ".pytest_cache", ".mypy_cache", ".ruff_cache", ".tox", ".cache",
    ".idea", ".vscode", ".eggs",
}
DELIVERABLE_SKIP_FILES = {".DS_Store", "Thumbs.db"}
DELIVERABLE_STATIC_EXTS = {
    ".html", ".htm", ".js", ".mjs", ".css", ".json", ".svg", ".png", ".jpg",
    ".jpeg", ".gif", ".webp", ".ico", ".woff", ".woff2", ".ttf", ".otf",
    ".wasm", ".map", ".txt", ".xml", ".csv", ".md", ".mp3", ".mp4", ".webm",
}
_PREVIEW_MIME = {
    ".html": "text/html; charset=utf-8", ".htm": "text/html; charset=utf-8",
    ".js": "text/javascript; charset=utf-8", ".mjs": "text/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8", ".json": "application/json; charset=utf-8",
    ".map": "application/json; charset=utf-8", ".svg": "image/svg+xml",
    ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
    ".gif": "image/gif", ".webp": "image/webp", ".ico": "image/x-icon",
    ".woff": "font/woff", ".woff2": "font/woff2", ".ttf": "font/ttf",
    ".otf": "font/otf", ".wasm": "application/wasm",
    ".txt": "text/plain; charset=utf-8", ".xml": "application/xml; charset=utf-8",
    ".csv": "text/csv; charset=utf-8", ".md": "text/markdown; charset=utf-8",
    ".mp3": "audio/mpeg", ".mp4": "video/mp4", ".webm": "video/webm",
}


def _deliverable_rel_paths(ws_dir):
    """列出运行工作区里的交付文件；排除运行内部目录、依赖与测试缓存。"""
    if not os.path.isdir(ws_dir):
        return []
    out = []
    for root, dirs, files in os.walk(ws_dir):
        dirs[:] = sorted(
            d for d in dirs
            if d not in DELIVERABLE_SKIP_DIRS
            and not d.startswith(".")
            and not d.startswith("pytest-of-"))
        for name in sorted(files):
            if name in DELIVERABLE_SKIP_FILES or name.endswith((".pyc", ".pyo")):
                continue
            rel = os.path.relpath(os.path.join(root, name), ws_dir)
            out.append(rel.replace(os.sep, "/"))
    return out


def _deliverable_layout(ws_dir, files):
    """识别交付物形态（网页 / 命令行程序 / 库）并给出入口、启动命令与 README。"""
    fset = set(files or [])

    def pick(candidates):
        for rel in candidates:
            if rel in fset:
                return rel
        return ""

    web_entry = pick(["index.html", "public/index.html", "web/index.html",
                      "frontend/index.html", "dist/index.html", "index.htm",
                      "static/index.html"])

    py_files = [f for f in files if "/" not in f and f.endswith(".py")
                and not f.startswith(("test_", "conftest")) and f not in ("setup.py",)]
    # 装配任务生成的 Flask 应用入口是 app/server.py（或 app/main.py），
    # 需要按模块方式启动（python -m app.server），否则 app 包内的相对导入会失败。
    py_entry = ""
    for pref in ("main.py", "app.py", "cli.py", "run.py", "server.py",
                 "src/app.py", "src/main.py", "src/server.py", "src/cli.py", "src/run.py",
                 "app/server.py", "app/main.py", "app/__init__.py"):
        if pref in fset and pref.endswith(".py"):
            py_entry = pref
            break
    if not py_entry:
        for rel in sorted(fset):
            if (rel.count("/") == 1
                    and rel.rsplit("/", 1)[1] in ("app.py", "main.py", "server.py")
                    and rel.rsplit("/", 1)[0] not in ("tests", "test")):
                py_entry = rel
                break
    if not py_entry:
        for rel in py_files:
            try:
                with open(os.path.join(ws_dir, rel), encoding="utf-8", errors="ignore") as fh:
                    if "__main__" in fh.read():
                        py_entry = rel
                        break
            except OSError:
                continue
    if not py_entry and py_files:
        py_entry = py_files[0]

    node_entry = ""
    scripts = {}
    pkg = {}
    if "package.json" in fset:
        try:
            with open(os.path.join(ws_dir, "package.json"), encoding="utf-8") as fh:
                pkg = json.load(fh)
        except (OSError, ValueError):
            pkg = {}
        if isinstance(pkg, dict):
            scripts = pkg.get("scripts") if isinstance(pkg.get("scripts"), dict) else {}
            main = str(pkg.get("main") or "").replace("\\", "/").lstrip("./")
            if main in fset and main.endswith((".js", ".mjs", ".cjs")):
                node_entry = main
    if not node_entry:
        js_files = [f for f in files if "/" not in f and f.endswith((".js", ".mjs", ".cjs"))
                    and not f.startswith("test") and ".test." not in f and ".spec." not in f]
        for pref in ("index.js", "main.js", "cli.js", "server.js", "app.js", "index.mjs"):
            if pref in js_files:
                node_entry = pref
                break
        if not node_entry and js_files:
            node_entry = js_files[0]

    readme = pick(["README.md", "README.txt", "README", "readme.md"])
    readme_text = ""
    if readme:
        try:
            with open(os.path.join(ws_dir, readme), encoding="utf-8", errors="ignore") as fh:
                readme_text = fh.read(12000)
        except OSError:
            readme_text = ""

    start_script = pick(["start.sh", "run.sh", "scripts/start.sh", "scripts/run.sh"])
    commands = []
    if start_script:
        commands.append("./%s" % start_script if "/" not in start_script
                        else "bash %s" % start_script)
    if web_entry:
        commands.append("在浏览器中直接打开 %s（或使用下方「在线预览」）" % web_entry)
    if py_entry:
        module = _python_entry_module(py_entry)
        commands.append("python -m %s" % module if module
                        else "python %s" % py_entry)
    if node_entry:
        commands.append("node %s" % node_entry)
    for name in ("start", "serve", "dev"):
        if scripts.get(name):
            commands.append("npm run %s" % name)
    if scripts.get("test"):
        commands.append("npm test")

    # 程序入口优先于静态页面：Flask 类应用同时带 static/index.html 时，
    # 应识别为 python 入口（可试运行），静态页面只用于在线预览。
    if py_entry:
        kind, entry = "python", py_entry
    elif node_entry:
        kind, entry = "node", node_entry
    elif web_entry:
        kind, entry = "web", web_entry
    else:
        kind, entry = "other", ""
    service_preview = False
    if entry and kind in ("python", "node"):
        candidates = [entry]
        if kind == "python":
            base = os.path.dirname(entry)
            for name in ("server.py", "app.py", "main.py", "wsgi.py", "asgi.py"):
                rel = (base + "/" + name) if base else name
                if rel in fset and rel not in candidates:
                    candidates.append(rel)
        for rel in candidates:
            try:
                with open(os.path.join(ws_dir, *rel.split("/")),
                          encoding="utf-8", errors="ignore") as fh:
                    source = fh.read(200000)
            except OSError:
                continue
            if any(token in source for token in (
                "serve_forever(", "HTTPServer", "ThreadingHTTPServer",
                "Flask(", "FastAPI(", "uvicorn.run", "app.run(",
                "http.createServer(", ".listen(",
            )):
                service_preview = True
                break
    api_only = False
    if not web_entry and service_preview:
        try:
            with open(os.path.join(ws_dir, ".autflow", "contract.json"), encoding="utf-8") as fh:
                contract = json.load(fh)
            integration = contract.get("integration") if isinstance(contract, dict) else None
        except (OSError, ValueError):
            integration = None
        if (isinstance(integration, dict)
                and integration.get("browser_e2e") is False
                and not integration.get("root_page")):
            api_only = True
    return {
        "kind": kind, "entry": entry, "web_entry": web_entry,
        "python_entry": py_entry, "node_entry": node_entry,
        "start_script": start_script,
        "service_preview": service_preview,
        "api_only": api_only,
        "readme": readme, "readme_text": readme_text, "commands": commands,
    }


def _deliverable_contract_acceptance(nodes, contract, manual_pending):
    """按契约的 verified_by_task_id 汇总验收，避免重复统计整模块 acceptance 清单。"""
    items = contract.get("acceptance") if isinstance(contract, dict) else []
    if not isinstance(items, list) or not items:
        return []
    node_by_task = {}
    for node in nodes or []:
        if isinstance(node, dict) and node.get("task_id"):
            node_by_task[str(node.get("task_id"))] = node
    task_by_id = {}
    for task in (contract.get("tasks") or []):
        if isinstance(task, dict) and task.get("task_id"):
            task_by_id[str(task.get("task_id"))] = task
    manual_ids = {str(item.get("acceptance_id") or "")
                  for item in (manual_pending or [])}
    rows = []
    for item in items:
        if not isinstance(item, dict):
            continue
        aid = str(item.get("acceptance_id") or "").strip()
        if not aid:
            continue
        vid = str(item.get("verified_by_task_id") or "").strip()
        node = node_by_task.get(vid) or {}
        task = task_by_id.get(vid) or {}
        report = node.get("test_report") if isinstance(node.get("test_report"), dict) else {}
        cases = report.get("cases") if isinstance(report.get("cases"), list) else []
        ids = task.get("acceptance_ids") if isinstance(task.get("acceptance_ids"), list) else []
        labels = {aid}
        try:
            labels.add("AC-%d" % (ids.index(aid) + 1))
        except ValueError:
            pass
        relevant = [
            c for c in cases
            if isinstance(c, dict)
            and str(c.get("acceptance_id") or "").strip() in labels
        ]
        row = {"passed": 0, "failed": 0, "skipped": 0, "manual": 0}
        for case in relevant:
            status = str(case.get("status") or "").lower()
            if status == "passed":
                row["passed"] += 1
            elif status == "skipped":
                if test_unit.is_manual_verification_case(case):
                    row["manual"] += 1
                else:
                    row["skipped"] += 1
            else:
                row["failed"] += 1
        if relevant:
            if row["failed"]:
                state = "failed"
            elif row["passed"]:
                state = "passed"
            elif row["manual"]:
                state = "manual"
            else:
                state = "skipped"
        else:
            # 集成任务没有逐条用例明细，只有最终全量测试汇总；
            # 成功且全量通过时，视为该任务负责的验收集成条款已通过。
            output = node.get("output") if isinstance(node.get("output"), dict) else {}
            out_total = int(output.get("total") or 0)
            out_passed = int(output.get("passed") or 0)
            if (out_total > 0 and out_passed >= out_total
                    and str(node.get("status") or "").upper() == "SUCCESS"):
                state = "passed"
                row["passed"] = 1
            elif item.get("manual") or aid in manual_ids:
                state = "manual"
                row["manual"] = 1
            else:
                state = "missing"
        rows.append({
            "node_id": node.get("id") or vid,
            "node": node.get("name") or vid or node.get("id"),
            "id": aid,
            "text": str(item.get("statement") or item.get("text") or ""),
            "status": state,
            "passed": row["passed"], "failed": row["failed"],
            "skipped": row["skipped"], "manual": row["manual"],
        })
    return rows


def _deliverable_tests(nodes, contract=None):
    """汇总测试节点、验收条款覆盖情况与总数，供成果展示页使用。"""
    tests = []
    acceptance = []
    totals = {"passed": 0, "failed": 0, "skipped": 0, "collect_errors": 0,
              "manual_pending": 0, "nodes": 0}
    all_manual_pending = []
    contract_acceptance = (
        isinstance(contract, dict) and isinstance(contract.get("acceptance"), list)
        and bool(contract.get("acceptance"))
    )
    for node in nodes or []:
        if not isinstance(node, dict):
            continue
        report = node.get("test_report") if isinstance(node.get("test_report"), dict) else {}
        is_test = node.get("kind") == "verification" or bool(report)
        if not is_test:
            continue
        summary = report.get("summary") if isinstance(report.get("summary"), dict) else {}
        cases = report.get("cases") if isinstance(report.get("cases"), list) else []
        execution = report.get("execution") if isinstance(report.get("execution"), dict) else {}
        if execution.get("real_tests") is False and not cases:
            # 验收测试冻结只做范围检查，不执行用例；旧 collect_errors 不是测试失败。
            continue
        p = int(summary.get("passed") or 0)
        f = int(summary.get("failed") or 0)
        s = int(summary.get("skipped") or 0)
        ce = int(summary.get("collect_errors") or 0)
        if cases:
            # 以用例明细为准：摘要里的 skipped 在某些 runner 下不含平台级 SKIP
            p = sum(1 for c in cases if isinstance(c, dict)
                    and str(c.get("status") or "").lower() == "passed")
            s = sum(1 for c in cases if isinstance(c, dict)
                    and str(c.get("status") or "").lower() == "skipped")
            f = sum(1 for c in cases if isinstance(c, dict)
                    and str(c.get("status") or "").lower() not in ("passed", "skipped"))
        manual_pending = []
        for item in (report.get("manual_pending") or []):
            if not isinstance(item, dict):
                continue
            manual_pending.append({
                "node_id": node.get("id"),
                "node": node.get("name") or node.get("id"),
                "acceptance_id": str(item.get("acceptance_id") or ""),
                "case_id": str(item.get("case_id") or ""),
                "file": str(item.get("file") or ""),
                "detail": str(item.get("detail") or "")[:300],
            })
        if not manual_pending:
            # 旧报告没有 manual_pending 字段时从 coverage 的 manual 状态补齐。
            for cov in (report.get("coverage") or []):
                if not isinstance(cov, dict) or cov.get("status") != "manual":
                    continue
                manual_pending.append({
                    "node_id": node.get("id"),
                    "node": node.get("name") or node.get("id"),
                    "acceptance_id": str(cov.get("acceptance_id") or ""),
                    "case_id": str(cov.get("case_id") or ""),
                    "file": "", "detail": "",
                })
        all_manual_pending.extend(manual_pending)
        totals["passed"] += p
        totals["failed"] += f
        totals["skipped"] += s
        totals["collect_errors"] += ce
        totals["manual_pending"] += len(manual_pending)
        totals["nodes"] += 1
        tests.append({
            "node_id": node.get("id"), "name": node.get("name") or node.get("id"),
            "status": node.get("status") or "",
            "passed": p, "failed": f, "skipped": s, "collect_errors": ce,
            "manual_pending": [
                {"acceptance_id": item["acceptance_id"],
                 "case_id": item["case_id"], "file": item["file"],
                 "detail": item["detail"]}
                for item in manual_pending
            ],
            "command": report.get("command") or "",
            "report_path": node.get("test_report_path") or "",
            "uncovered": node.get("uncovered_acceptance") or [],
            "cases": [
                {"id": c.get("id") or c.get("case_id") or "",
                 "acceptance_id": c.get("acceptance_id") or "",
                 "status": c.get("status") or "",
                 "manual": bool(test_unit.is_manual_verification_case(c)),
                 "detail": str(c.get("detail") or "")[:500]}
                for c in cases if isinstance(c, dict)
            ],
        })
        if contract_acceptance:
            continue
        per = {}
        for case in cases:
            if not isinstance(case, dict):
                continue
            ac = str(case.get("acceptance_id") or "").strip()
            if not ac:
                continue
            row = per.setdefault(ac, {"passed": 0, "failed": 0, "skipped": 0,
                                      "manual": 0})
            st = str(case.get("status") or "").lower()
            if st == "passed":
                row["passed"] += 1
            elif st == "skipped":
                row["skipped"] += 1
                if test_unit.is_manual_verification_case(case):
                    row["manual"] += 1
            else:
                row["failed"] += 1
        criteria = node.get("acceptance") or []
        for i, text in enumerate(criteria if isinstance(criteria, list) else []):
            ac = "AC-%d" % (i + 1)
            row = per.get(ac) or {"passed": 0, "failed": 0, "skipped": 0, "manual": 0}
            if row["failed"]:
                state = "failed"
            elif row["passed"]:
                state = "passed"
            elif row["manual"]:
                state = "manual"
            elif row["skipped"]:
                state = "skipped"
            else:
                state = "missing"
            acceptance.append({
                "node_id": node.get("id"), "node": node.get("name") or node.get("id"),
                "id": ac, "text": str(text), "status": state,
                "passed": row["passed"], "failed": row["failed"],
                "skipped": row["skipped"], "manual": row.get("manual", 0),
            })
    if contract_acceptance:
        acceptance = _deliverable_contract_acceptance(
            nodes, contract, all_manual_pending)
    return tests, acceptance, totals, all_manual_pending


def _deliverable_manifest(run_id, ws_dir, run_obj, nodes):
    """一次运行的可展示成果清单：文件、形态、入口、测试/验收摘要与可用性。"""
    files = _deliverable_rel_paths(ws_dir)
    layout = _deliverable_layout(ws_dir, files)
    file_rows = []
    for rel in files:
        try:
            size = os.path.getsize(os.path.join(ws_dir, *rel.split("/")))
        except OSError:
            continue
        file_rows.append({"path": rel, "name": rel.rsplit("/", 1)[-1],
                          "size": size, "ext": os.path.splitext(rel)[1].lower()})
    contract = (run_obj or {}).get("contract")
    if not isinstance(contract, dict):
        try:
            with open(os.path.join(ws_dir, ".autflow", "contract.json"),
                      encoding="utf-8") as fh:
                contract = json.load(fh)
        except (OSError, ValueError):
            contract = None
    tests, acceptance, totals, manual_pending = _deliverable_tests(nodes, contract)
    status = str((run_obj or {}).get("status") or "")
    failed_tests = int(totals.get("failed") or 0) + int(totals.get("collect_errors") or 0)
    missing_acceptance = sum(1 for item in acceptance
                             if str(item.get("status") or "") == "missing")
    # 成果可试用必须同时满足：运行成功结束、测试没有失败/收集错误、
    # 且所有验收条款都至少被用例提及（待人工验证的 manual 不阻塞，但会显著提示）。
    # 只按 run.status 判断会把“运行成功但测试仍失败/条款没覆盖”的项目当成可交付成果。
    ready = status == "SUCCESS" and failed_tests == 0 and missing_acceptance == 0
    not_ready_reason = ""
    if status != "SUCCESS":
        not_ready_reason = "运行尚未成功结束（当前状态：%s）。测试全部通过后即可在此试用完整成果。" % (status or "未知")
    elif failed_tests:
        not_ready_reason = "运行已结束，但仍有 %d 项测试未通过；修复并重新运行后即可在此试用完整成果。" % failed_tests
    elif missing_acceptance:
        not_ready_reason = ("运行已结束，但还有 %d 条验收条款没有对应的测试用例覆盖；"
                            "补齐测试后即可在此试用完整成果。" % missing_acceptance)
    preview_url = ""
    if layout["web_entry"]:
        parent = os.path.dirname(layout["web_entry"])
        preview_url = "/api/runs/%s/preview/%s" % (
            run_id, (parent + "/") if parent else "")
    requirement = str((run_obj or {}).get("requirement") or "")
    if not requirement:
        definition = (run_obj or {}).get("definition") or {}
        requirement = str(definition.get("name") or "") if isinstance(definition, dict) else ""
    return {
        "ok": True, "run_id": run_id, "status": status, "ready": ready,
        "not_ready_reason": not_ready_reason,
        "requirement": requirement,
        "kind": layout["kind"], "entry": layout["entry"],
        "web_entry": layout["web_entry"], "python_entry": layout["python_entry"],
        "node_entry": layout["node_entry"],
        "node_available": bool(shutil.which("node")),
        "service_preview": bool(layout.get("service_preview")),
        "api_only": bool(layout.get("api_only")),
        "preview_url": preview_url,
        "download_url": "/api/runs/%s/download" % run_id,
        "execute_url": "/api/runs/%s/execute" % run_id,
        "files": file_rows, "file_count": len(file_rows),
        "commands": layout["commands"], "readme": layout["readme"],
        "readme_text": layout["readme_text"],
        "tests": tests, "totals": totals, "acceptance": acceptance,
        "manual_pending": manual_pending,
    }


def _preview_cache_file(run_id, task_id, step_index, target):
    """一条子步骤的生成结果缓存路径：同一次运行、同一个子步骤只生成一次。"""
    key = "%s__%s__%s" % (task_id, step_index, str(target).replace("/", "_"))
    key = re.sub(r"[^\w.\-]", "_", key)
    run_key = re.sub(r"[^\w.\-]", "_", str(run_id or "draft"))
    return os.path.join(PREVIEW_CACHE_DIR, run_key, key)


def _preview_file_cache(run_id, task_id, target):
    """一个任务文件的整份代码缓存：子步骤预览直接从这里切片，不需要再调模型。"""
    key = "%s__file__%s" % (task_id, str(target).replace("/", "_"))
    key = re.sub(r"[^\w.\-]", "_", key)
    run_key = re.sub(r"[^\w.\-]", "_", str(run_id or "draft"))
    return os.path.join(PREVIEW_CACHE_DIR, run_key, key)


def _write_cache_file(path, text):
    """原子写缓存：预览与后台预生成并发时，读到的永远是完整文件。"""
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "wb") as f:
            f.write(text.encode("utf-8"))
        os.replace(tmp, path)
        return True
    except OSError:
        return False


def _read_text(path):
    """读文本文件；不存在或读失败返回 None（空文件返回 ""）。"""
    if not path or not os.path.isfile(path):
        return None
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            return fh.read()
    except OSError:
        return None


def _write_text(path, text):
    """原子写文本：先写 .tmp 再替换，审核时不会读到写了一半的文件。"""
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
        os.replace(tmp, path)
        return True
    except OSError:
        return False


HISTORY_DIR = os.path.join(DATA_DIR, "file_history")

_PACKAGE_SKIP_DIRS = {"__pycache__", ".venv", "node_modules", ".git", "data",
                      ".autflow", ".pytest_cache", "site-packages"}


def _ensure_python_packages(workspace, files):
    """给写进工作区的 Python 源文件补齐包标记 ``__init__.py``。

    生成的实现经常把模块放进 ``src/api``、``src/m3`` 这类目录却不写
    ``__init__.py``。运行时靠 PEP 420 命名空间包还能导入，但静态导入校验
    和部分 pytest 入口会把它判成"不存在的本地模块"，一次误判就要整份
    重写三次测试。交付前统一补空 ``__init__.py``，成本为 0、风险很低。
    """
    if not workspace:
        return []
    root = os.path.abspath(workspace)
    created = []
    for rel in files or []:
        if not str(rel).lower().endswith(".py"):
            continue
        full = os.path.abspath(os.path.join(root, str(rel).replace("/", os.sep)))
        try:
            if os.path.commonpath((root, full)) != root:
                continue
        except ValueError:
            continue
        if not os.path.isfile(full):
            continue
        directory = os.path.dirname(full)
        while directory and os.path.abspath(directory) != root:
            if os.path.basename(directory) in _PACKAGE_SKIP_DIRS:
                break
            init = os.path.join(directory, "__init__.py")
            if not os.path.isfile(init):
                try:
                    with open(init, "w", encoding="utf-8") as handle:
                        handle.write("")
                    created.append(os.path.relpath(init, root).replace("\\", "/"))
                except OSError:
                    break
            directory = os.path.dirname(directory)
    return created


def _history_version_path(run_id, round_no, rel):
    """某一轮修改前的文件快照：data/file_history/<run>/v<round>/<rel>。"""
    run_key = re.sub(r"[^\w.\-]", "_", str(run_id or "draft"))
    parts = [p for p in str(rel).replace("\\", "/").split("/") if p not in ("", ".")]
    if not parts or any(p == ".." for p in parts):
        return ""
    return os.path.join(HISTORY_DIR, run_key, "v%d" % max(1, int(round_no or 1)), *parts)


def _latest_history_text(run_id, rel):
    """返回（版本号, 文本）：这个文件最近一次修改前的内容。"""
    run_key = re.sub(r"[^\w.\-]", "_", str(run_id or "draft"))
    root = os.path.join(HISTORY_DIR, run_key)
    if not os.path.isdir(root):
        return 0, ""
    versions = []
    for name in os.listdir(root):
        m = re.match(r"^v(\d+)$", name)
        if m:
            versions.append(int(m.group(1)))
    for ver in sorted(versions, reverse=True):
        text = _read_text(os.path.join(root, "v%d" % ver, *str(rel).replace("\\", "/").split("/")))
        if text is not None:
            return ver, text
    return 0, ""


# 逐步骤审核：未通过的代码先放在 staging，通过后才合并进工作区（物理文件）
STAGING_DIR = os.path.join(DATA_DIR, "staging")


def _staging_path(run_id, rel):
    run_key = re.sub(r"[^\w.\-]", "_", str(run_id or "draft"))
    parts = [p for p in str(rel).replace("\\", "/").split("/") if p not in ("", ".")]
    if not parts or any(p == ".." for p in parts):
        return ""
    return os.path.join(STAGING_DIR, run_key, *parts)


# 代码预生成：运行开始时在后台把每个任务文件按模型生成一次，之后查看代码直接命中缓存
PREFETCH = {}
PREFETCH_LOCK = threading.Lock()
MAX_PREFETCH_FILES = 60


def _prefetch_status(run_id):
    if not run_id:
        return None
    with PREFETCH_LOCK:
        state = PREFETCH.get(run_id)
        return dict(state) if state else None


def _prefetch_targets(definition):
    """按任务挑出要预生成的文件：优先子步骤显式声明的落点，其余任务文件次之。"""
    items, seen = [], set()
    for task in (definition.get("tasks") or []):
        files = [str(f) for f in (task.get("files") or []) if str(f).strip()]
        if not files:
            continue
        targets = []
        for step in (task.get("steps") or []):
            name = str((step or {}).get("file") or "").strip()
            if name in files and name not in targets:
                targets.append(name)
        for name in files:
            if name not in targets:
                targets.append(name)
        for name in targets[:6]:
            key = (str(task.get("id")), name)
            if key in seen:
                continue
            seen.add(key)
            items.append((task, name))
    return items[:MAX_PREFETCH_FILES]


def _prefetch_worker(run_id, items, ai_by_task):
    state = PREFETCH.get(run_id)
    if not state:
        return
    ws_dir = state.get("workspace") or ""
    while True:
        with PREFETCH_LOCK:
            if state.get("cancelled"):
                break
            index = state.get("cursor", 0)
            if index >= len(items):
                break
            state["cursor"] = index + 1
            task, target = items[index]
            state["current"] = "%s · %s" % (task.get("id"), target)
        try:
            cache = _preview_file_cache(run_id, str(task.get("id")), target)
            file_path = _workspace_path(ws_dir, target) if ws_dir else ""
            if (file_path and os.path.isfile(file_path)) or os.path.isfile(cache):
                with PREFETCH_LOCK:
                    state["done"] += 1
                continue
            ai_id = ai_by_task.get(str(task.get("id"))) or None
            try:
                code = _generate_step_code(
                    task,
                    {"title": task.get("title") or "", "how": task.get("how") or ""},
                    target, ai_id)
            except llm_client.LLMNotConfigured:
                if not ai_id:
                    raise
                # 指定 AI 没配好时退回默认接入点，别让整个任务组都预生成失败
                code = _generate_step_code(
                    task,
                    {"title": task.get("title") or "", "how": task.get("how") or ""},
                    target, None)
            _write_cache_file(cache, code)
            with PREFETCH_LOCK:
                state["done"] += 1
            if ENGINE.run.get("run_id") == run_id:
                with ENGINE.lock:
                    ENGINE._emit("preview.ready", None, "代码已预生成：%s" % target)
        except Exception as exc:                    # 单个文件失败不影响其它文件
            with PREFETCH_LOCK:
                state["failed"] += 1
                state["last_error"] = str(exc)[:200]
    with PREFETCH_LOCK:
        state["workers_left"] = int(state.get("workers_left") or 1) - 1
        if state["workers_left"] <= 0:
            state["state"] = "done"
            state["current"] = ""


def _prefetch_start(run_id, definition, workspace, ai_by_task):
    items = _prefetch_targets(definition or {})
    with PREFETCH_LOCK:
        existing = PREFETCH.get(run_id)
        if existing and existing.get("state") == "running":
            return dict(existing)
        workers = min(2, len(items)) or 1
        state = {"state": "running", "total": len(items), "done": 0, "failed": 0,
                 "current": "", "workspace": workspace, "run_id": run_id,
                 "started_at": time.time(), "cancelled": False, "last_error": "",
                 "cursor": 0, "workers_left": workers}
        if not items:
            state["state"] = "done"
            state["workers_left"] = 0
        PREFETCH[run_id] = state
    for _ in range(workers if items else 0):
        threading.Thread(target=_prefetch_worker,
                         args=(run_id, items, dict(ai_by_task or {})),
                         daemon=True).start()
    return _prefetch_status(run_id)


def _prefetch_cancel(run_id):
    with PREFETCH_LOCK:
        state = PREFETCH.get(run_id)
        if state:
            state["cancelled"] = True


def _attach_symbols(payload, code, target):
    """给代码预览响应挂上符号索引：前端据此按符号查看，同时保留整文件。"""
    try:
        info = symbol_index.split_symbols(code, target)
        syms = info.get("symbols") or []
        payload["symbols"] = syms
        payload["strategy"] = info.get("strategy") or "none"
        payload["symbol_confidence"] = info.get("confidence") or "none"
        payload["symbol_note"] = info.get("note") or ""
        payload["granularity"] = "symbol" if syms else "file"
    except Exception as exc:            # 切分失败不能挡住看代码
        payload["symbols"] = []
        payload["strategy"] = "none"
        payload["symbol_confidence"] = "none"
        payload["symbol_note"] = "符号切分失败：%s" % exc
        payload["granularity"] = "file"
    return payload


def _norm_symbol_name(name):
    """把「class User」「create_user()」「POST /api/register」都收敛成可比较的名字。"""
    text = str(name or "").strip().lower()
    text = re.sub(r"\((.*?)\)", " ", text)
    text = text.split("/")[-1]
    text = re.sub(r"\b(post|get|put|patch|delete|class|def|function|func|fn|struct|"
                  r"interface|type|export|public|private|static|async|const|let|var)\b",
                  " ", text)
    text = re.sub(r"[^a-z0-9_]+", " ", text)
    return re.sub(r"[^a-z0-9]+", "", text)


def _step_code_slice(step, code, symbols):
    """按子步骤计划产出的符号，从整份代码里切出这一步对应的片段。"""
    planned = [_norm_symbol_name(s) for s in (step.get("symbols") or [])]
    planned = [p for p in planned if p]
    if not planned or not symbols:
        return None
    hits = []
    for sym in symbols:
        name = _norm_symbol_name(sym.get("name"))
        if not name:
            continue
        for want in planned:
            if name == want or (len(want) >= 3 and want in name) \
                    or (len(name) >= 3 and name in want):
                hits.append(sym)
                break
    if not hits:
        return None
    lines = code.split("\n")
    start = min(int(s.get("start") or 1) for s in hits)
    end = max(int(s.get("end") or start) for s in hits)
    start = max(1, start)
    end = min(len(lines), end)
    if end < start:
        return None
    return {"code": "\n".join(lines[start - 1:end]), "start": start, "end": end,
            "names": [str(s.get("name") or "") for s in hits]}


def _preview_payload(payload, step, code, target, whole=False):
    """子步骤默认只返回这一步的代码；whole=1 时才返回整份文件。"""
    payload = _attach_symbols(payload, code, target)
    sliced = None if whole else _step_code_slice(step, code, payload.get("symbols") or [])
    if sliced:
        payload["code"] = sliced["code"]
        payload["slice"] = {"start": sliced["start"], "end": sliced["end"],
                            "names": sliced["names"]}
        payload["granularity"] = "symbol"
    else:
        payload["slice"] = None
        payload["granularity"] = "file"
    return payload


def _strip_fences(text):
    """剥离 Markdown 代码围栏。围栏不配对时返回空串，由调用方报错，绝不把脏代码落盘。"""
    raw = (text or "").strip()
    if not raw:
        return ""
    blocks = re.findall(r"```[a-zA-Z0-9_+.-]*[ \t]*\r?\n(.*?)```", raw, re.S)
    if blocks:
        return "\n".join(b.strip("\n") for b in blocks).strip()
    if "```" in raw:
        return ""
    return raw


def _fix_future_import_order(code):
    """把 from __future__ 放回模块 docstring 之后、普通 import 之前。

    模型经常先写 `from src... import ...` 再写 `from __future__ import annotations`，
    或者旧版 _auto_import 插到了前面；这会让整个文件在 ast.parse 时直接语法失败。
    """
    if not isinstance(code, str):
        return code
    future_re = re.compile(r"^\s*from\s+__future__\s+import\s+")
    lines = code.splitlines()
    futures = [line for line in lines if future_re.match(line)]
    if not futures:
        return code
    n = len(lines)
    i = 0
    while i < n and (not lines[i].strip() or lines[i].lstrip().startswith("#")):
        i += 1
    doc_end = None
    if i < n:
        stripped = lines[i].lstrip()
        if stripped.startswith('"""') or stripped.startswith("'''"):
            quote = stripped[:3]
            if quote in stripped[3:]:
                doc_end = i
            else:
                j = i + 1
                while j < n and quote not in lines[j]:
                    j += 1
                doc_end = min(j, n - 1)
    insert_at = (doc_end + 1) if doc_end is not None else 0
    kept = [line for line in lines if not future_re.match(line)]
    before = sum(1 for idx, line in enumerate(lines)
                 if idx < insert_at and not future_re.match(line))
    return "\n".join(kept[:before] + futures + [""] + kept[before:])


_DSML_CONTROL_TAG = re.compile(
    r"</?(?:final_answer|final|br|parameter|function|tool_call|invoke)"
    r"(?:\s[^<>]*)?>", re.I)

_CODE_WRAPPER_TAG = re.compile(
    r"^\s*</?(?:code|pre)(?:\s[^<>]*)?>\s*$", re.I)


def _strip_dsml_control_tags(code):
    """移除偶发漏进正文的 DSML 控制标签行；普通代码行保持原样。

    模型偶尔把工具调用的包装标签写进文件正文：早期只处理 final/final_answer，
    实际还出现过 </final> 与 <parameter>，导致语法门报“第 N 行 invalid syntax”
    并在同一输出上反复失败。所有已知标签统一在这里按行剥离。
    """
    if not isinstance(code, str):
        return code
    drop_tokens = ("\uff5cDSML\uff5c",
                   "\uff5cend▁of▁sentence\uff5c")
    out = []
    for line in code.splitlines():
        if any(token in line for token in drop_tokens):
            continue
        if _CODE_WRAPPER_TAG.match(line):
            continue
        cleaned = _DSML_CONTROL_TAG.sub("", line)
        if line.strip() and not cleaned.strip():
            continue
        out.append(cleaned)
    return "\n".join(out)


def _normalize_generated_code(target, text):
    """去掉 JSON 源码前偶发的裸语言标签；其他内容保持原样严格校验。"""
    code = _strip_fences(text)
    code = _strip_dsml_control_tags(code)
    if str(target or "").lower().endswith(".py"):
        code = _fix_future_import_order(code)
    if str(target or "").lower().endswith(".json"):
        code = re.sub(r"^json\s*\r?\n(?=\s*[\{\[])", "", code,
                      count=1, flags=re.I)
    return code


def _syntax_error(target, code):
    """Python 用 ast、JavaScript 用 Node --check 做落盘前语法自检。"""
    lower = str(target or "").lower()
    if lower.endswith(".py"):
        try:
            ast.parse(code)
        except SyntaxError as exc:
            return "第 %s 行：%s" % (exc.lineno or "?", exc.msg)
    elif lower.endswith((".js", ".mjs", ".cjs")):
        try:
            proc = subprocess.run(
                ["node", "--check", "--input-type=module"], input=str(code or ""),
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                text=True, encoding="utf-8", errors="replace", timeout=15,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            return "无法执行 JavaScript 语法检查：%s" % exc
        if proc.returncode:
            detail = next((line.strip() for line in (proc.stdout or "").splitlines()
                           if "SyntaxError:" in line), "JavaScript 语法错误")
            return detail
    elif lower.endswith(".json"):
        try:
            json.loads(str(code or ""))
        except ValueError as exc:
            return "JSON 格式错误：%s" % exc
    return ""


def _javascript_module_runtime_error(target, code):
    """用 Node 导入候选源码，捕获语法检查发现不了的模块初始化错误。

    临时文件放在目标文件同目录，保证相对 import 仍按原路径解析；只检查
    候选文件，不执行浏览器入口或启动 HTTP 服务。
    """
    lower = str(target or "").lower()
    if not lower.endswith((".js", ".mjs")):
        return ""
    folder = os.path.dirname(os.path.abspath(target)) or "."
    temp_path = ""
    try:
        os.makedirs(folder, exist_ok=True)
        with tempfile.NamedTemporaryFile(
                mode="w", encoding="utf-8", newline="\n",
                prefix=".autflow-check-", suffix=".mjs",
                dir=folder, delete=False) as stream:
            stream.write(str(code or ""))
            temp_path = stream.name
        script = ("import { pathToFileURL } from 'node:url'; "
                  "await import(pathToFileURL(process.argv[1]).href);")
        proc = subprocess.run(
            ["node", "--input-type=module", "-e", script, temp_path],
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
            encoding="utf-8", errors="replace", timeout=15,
        )
        if proc.returncode:
            output = proc.stdout or ""
            # 这些浏览器全局在 Node 下本来就不存在；它们在模块顶层的使用
            # 不等于拼接错误，真实页面运行时仍由浏览器提供。
            if (re.search(r"\b(?:document|window|FileReader|navigator|localStorage|"
                          r"sessionStorage|HTMLElement) is not defined\b", output)
                    or re.search(r"Unknown file extension ['\"]\.css['\"]", output)):
                return ""
            detail = output.strip().splitlines()
            error_line = next((line.strip() for line in reversed(detail)
                               if re.search(r"(?:ReferenceError|TypeError|SyntaxError|Error):",
                                            line)), "")
            return "JavaScript 模块初始化失败：%s" % (
                (error_line or (detail[-1] if detail else "Node 导入失败"))[:240])
    except (OSError, subprocess.SubprocessError) as exc:
        return "无法执行 JavaScript 模块运行检查：%s" % exc
    finally:
        if temp_path:
            try:
                os.remove(temp_path)
            except OSError:
                pass
    return ""


_STDLIB_NAMES = {
    "os", "sys", "re", "json", "time", "datetime", "hashlib", "hmac", "uuid", "random",
    "typing", "collections", "itertools", "functools", "math", "base64", "secrets",
    "pathlib", "dataclasses", "enum", "abc", "logging", "sqlite3", "http", "urllib",
    "unittest", "pytest", "asyncio", "threading", "subprocess", "shutil", "tempfile",
    "contextlib", "decimal", "string", "copy", "traceback", "inspect", "types",
    "fastapi", "pydantic", "sqlalchemy", "flask", "requests", "jwt", "bcrypt",
}
# 语言内置名（list/all/len/dict...）绝不能被当成“本项目的符号”自动补 import。
_BUILTIN_NAMES = set(dir(builtins)) - {"__builtins__"}


def _defined_names(code):
    """文件里已经定义/导入/赋值的名字，用于判断缺不缺 import。"""
    names = set()
    try:
        tree = ast.parse(code)
    except SyntaxError:
        return names
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names.add(node.name)
        elif isinstance(node, ast.arg):
            names.add(node.arg)
        elif isinstance(node, ast.Name) and isinstance(node.ctx, (ast.Store, ast.Del)):
            names.add(node.id)
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            for a in node.names:
                names.add(a.asname or a.name.split(".")[0])
        elif isinstance(node, ast.ExceptHandler) and node.name:
            names.add(node.name)
    return names


def _module_path(rel):
    """src/m1/models.py → src.m1.models

    目录名带连字符、点开头或处于依赖目录（.venv/node_modules/site-packages）时
    返回空串：那种路径根本不能当模块名，补进 import 只会让第 1 行变非法。
    """
    parts = [p for p in str(rel or "").replace("\\", "/").split("/") if p]
    if parts and parts[-1].endswith(".py"):
        parts[-1] = parts[-1][:-3]
    if parts and parts[-1] == "__init__":
        parts = parts[:-1]
    for part in parts:
        if not part.isidentifier():
            return ""
    return ".".join(parts)


def _auto_import(code, target, index):
    """把片段里用到、但既没定义也没导入的已知符号补上 import。

    index: {符号名: 相对文件路径}，只包含工作区里真实存在的符号，避免瞎猜。
    """
    if not str(target or "").lower().endswith(".py"):
        return code
    defined = _defined_names(code)
    used = set()
    try:
        tree = ast.parse(code)
    except SyntaxError:
        return code
    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load):
            used.add(node.id)
    missing = []
    for name in sorted(used - defined - _STDLIB_NAMES - _BUILTIN_NAMES):
        rel = index.get(name)
        if not rel or rel == target:
            continue
        module = _module_path(rel)
        if not module:
            continue
        missing.append((module, name))
    if not missing:
        return code
    lines = code.splitlines()
    head = ["from %s import %s" % (m, n) for m, n in sorted(set(missing))]
    # 插在模块 docstring 之后，保持文件头整洁
    at = 0
    if lines and lines[0].lstrip().startswith(('"""', "'''")):
        quote = lines[0].lstrip()[:3]
        at = 1
        while at < len(lines) and quote not in lines[at]:
            at += 1
        at = min(at + 1, len(lines))
    # from __future__ 必须保持在所有普通 import 之前，自动补的 import 只能插在它后面；
    # 否则文件会变成 SyntaxError（日志里反复出现的“语法检查未通过：from __future__ import annotations”）。
    scan = at
    last_future = -1
    while scan < len(lines):
        stripped = lines[scan].strip()
        if not stripped or stripped.startswith("#"):
            scan += 1
            continue
        if stripped.startswith("from __future__ import"):
            last_future = scan
            scan += 1
            continue
        break
    if last_future >= 0:
        at = last_future + 1
    block = head + ([""] if at < len(lines) else [])
    return "\n".join(lines[:at] + block + lines[at:])


def _append_snippet(text, snippet):
    body = (text or "").rstrip()
    piece = (snippet or "").strip("\n")
    if not body:
        return piece + "\n"
    return body + "\n\n\n" + piece + "\n"


def _replace_range(text, start, end, snippet):
    """把 1 起闭区间的代码替换成 snippet。"""
    lines = (text or "").splitlines()
    if start < 1 or end < start or start > len(lines):
        return ""
    new = lines[:start - 1] + (snippet or "").strip("\n").splitlines() + lines[end:]
    return "\n".join(new) + "\n"


STEP_LANG = {".py": "python", ".js": "javascript", ".ts": "typescript",
             ".java": "java", ".go": "go", ".sql": "sql", ".rb": "ruby",
             ".php": "php", ".cs": "csharp", ".rs": "rust", ".vue": "vue"}


def _generate_step_code(task, step, target, ai_id=None, prior="", feedback="",
                        previous="", mode="file", workspace=None,
                        design_context="", temperature=0.2):
    """让模型生成一段代码。

    mode="snippet"：只生成当前子步骤的片段，prompt 里带上同文件已生成的代码、
    上一步的错误代码和人工反馈，并强约束“不越权写别的子步骤”。
    """
    conf = SETTINGS.spec(ai_id) if ai_id else SETTINGS.data
    if not (conf.get("base_url") and conf.get("api_key")):
        raise llm_client.LLMNotConfigured(
            "还没配置模型：点右上角「模型」填好 base_url 与 API Key，再重试这个子步骤")
    doing = step.get("what") or step.get("title") or ""
    how = step.get("how") or ""
    done = step.get("done_when") or step.get("assertion") or ""
    symbols = "、".join(str(s) for s in (step.get("symbols") or [])[:6])
    acceptance = "；".join(str(a) for a in (task.get("acceptance") or [])[:4])
    ext = os.path.splitext(str(target or ""))[1].lower()
    lang = STEP_LANG.get(ext, "")
    interface_context = []
    if workspace and ext == ".py":
        target_rel = str(target or "").replace("\\", "/")
        candidates = [str(path).replace("\\", "/")
                      for path in (task.get("files") or [])]
        if target_rel.startswith("src/api/"):
            module_name = os.path.splitext(os.path.basename(target_rel))[0]
            module_dir = _workspace_path(workspace, "src/%s" % module_name)
            if module_dir and os.path.isdir(module_dir):
                for name in sorted(os.listdir(module_dir)):
                    if name.endswith(".py"):
                        candidates.append("src/%s/%s" % (module_name, name))
        elif target_rel.startswith("src/"):
            module_dir = os.path.dirname(target_rel)
            full_dir = _workspace_path(workspace, module_dir)
            if full_dir and os.path.isdir(full_dir):
                for name in sorted(os.listdir(full_dir)):
                    if name.endswith(".py"):
                        candidates.append(module_dir + "/" + name)
        seen_interfaces = set()
        for rel in candidates:
            rel = rel.replace("\\", "/")
            if rel == target_rel or rel in seen_interfaces or not rel.endswith(".py"):
                continue
            full = _workspace_path(workspace, rel)
            source = _read_text(full) if full and os.path.isfile(full) else ""
            if source.strip():
                seen_interfaces.add(rel)
                interface_context.append("### %s\n```python\n%s\n```" %
                                         (rel, source[:5000]))
            if len(seen_interfaces) >= 4:
                break
    interface_text = "\n\n".join(interface_context)
    # 除任务/同目录文件外，把工作区里其他本地模块的真实顶层导出也给模型一份。
    # 旧实现只给“任务文件 + 同目录文件”，模型写跨模块 import 时只能猜名字，
    # 于是出现 from src.m2.models import list / state 这类凭空补出来的名字。
    module_manifest = ""
    if workspace and ext == ".py":
        try:
            target_rel = str(target or "").replace("\\", "/")
            local_files = []
            skip_dirs = {".venv", "venv", "env", "node_modules", "__pycache__",
                         ".git", ".autflow", "site-packages", "dist", "build",
                         ".mypy_cache", ".pytest_cache"}
            for dirpath, dirnames, filenames in os.walk(workspace):
                dirnames[:] = [d for d in dirnames
                               if d not in skip_dirs and not d.startswith(".")]
                for name in filenames:
                    if not name.endswith(".py"):
                        continue
                    relp = os.path.relpath(
                        os.path.join(dirpath, name), workspace).replace("\\", "/")
                    if relp == target_rel or relp.startswith("tests/"):
                        continue
                    local_files.append(relp)
            if local_files:
                module_manifest = test_unit.local_interface_manifest(
                    workspace, [], include_files=local_files,
                    max_modules=12, max_symbols=24)
        except Exception:
            module_manifest = ""
    interface_rule = (
        "必须以已生成的相关源码为真实接口契约：调用前核对函数、类、方法是否实际存在；"
        "若业务模块只提供工厂函数/类方法，必须按其真实构造和方法调用，禁止假定存在同名模块级函数；"
        "禁止通过修改异常类 __bases__ 等运行时篡改类型继承关系。"
    )
    if mode == "snippet":
        system = ("你是资深工程师。只输出当前子步骤这一段代码，不要整文件、不要解释、"
                  "不要 Markdown 围栏。不要重复已经存在的代码，也不要实现别的子步骤。")
        parts = [
            "目标文件：%s" % target,
            "任务：%s" % (task.get("title") or ""),
            "当前子步骤：%s" % doing,
            "怎么做：%s" % how,
            "必须产出：%s" % (symbols or "完成该子步骤所需的最小代码"),
            "局部验收：%s" % (done or acceptance or "无"),
            "硬性约束：只写这个子步骤；不要写 import 以外的其他子步骤；"
            "不要输出解释；不要写测试；不超过 60 行。"
            "同一模块后续片段必须延续已有代码的作用域：DOM 查询结果、按钮等局部变量"
            "只能在已存在的 mount/init 函数或回调内部使用；事件监听器必须在该函数内注册，"
            "禁止把引用这些局部变量的语句追加到模块顶层。"
            "跨包 import（src./app./lib. 开头）只能引用工作区里真实存在的文件，"
            "不确定就不要 import，直接在本文件实现，严禁臆造模块或函数。",
            interface_rule,
        ]
        if prior.strip():
            parts.append("同一个文件里已经写好的代码（不要重复，直接复用其中的名字）：\n"
                         "```%s\n%s\n```" % (lang, prior.strip()[-6000:]))
        if design_context.strip():
            parts.append("该模块已审核的设计契约（必须遵守，不要另造接口）：\n"
                         "```text\n%s\n```" % design_context.strip()[-8000:])
        if interface_text:
            parts.append("本任务相关的现有源码接口（只读；调用必须与这些真实定义一致）：\n%s"
                         % interface_text[-16000:])
        if module_manifest.strip():
            parts.append("工作区本地模块的真实顶层导出（只读参考；只能使用清单里"
                         "存在的名字，不能把类方法或内置名当模块级函数）：\n%s"
                         % module_manifest[-12000:])
        if previous.strip():
            parts.append("你上一次为这个子步骤生成的代码（有问题，需要改）：\n"
                         "```%s\n%s\n```" % (lang, previous.strip()[-4000:]))
        if feedback.strip():
            parts.append("人工修改意见（必须逐条落实）：%s" % feedback.strip()[:1500])
        parts.append("只输出要追加到 %s 的这一段代码。" % target)
        messages = [{"role": "system", "content": system},
                    {"role": "user", "content": "\n\n".join(parts)}]
    else:
        parts = [
            "目标文件：%s" % target,
            "任务：%s" % (task.get("title") or ""),
            "这一步：%s" % doing,
            "怎么做：%s" % how,
            "验收：%s" % acceptance,
            "完成标准：%s" % done,
            interface_rule,
        ]
        if design_context.strip():
            parts.append("该模块已审核的设计契约（必须遵守，不要另造接口）：\n"
                         "```text\n%s\n```" % design_context.strip()[-8000:])
        if interface_text:
            parts.append("本任务相关的现有源码接口（只读；调用必须与这些真实定义一致）：\n%s"
                         % interface_text[-16000:])
        if module_manifest.strip():
            parts.append("工作区本地模块的真实顶层导出（只读参考；只能使用清单里"
                         "存在的名字，不能把类方法或内置名当模块级函数）：\n%s"
                         % module_manifest[-12000:])
        if previous.strip():
            parts.append("这个文件现在的完整内容（上一次的产物，有问题，需要改）：\n"
                         "```%s\n%s\n```" % (lang, previous.strip()[-8000:]))
        if prior.strip():
            parts.append("这个文件当前的完整内容。本次是在它的基础上增改本任务，"
                         "必须保留其中已有的、与本次验收相关的全部功能和公开接口，"
                         "不能只输出本次新增的片段：\n"
                         "```%s\n%s\n```" % (lang, prior.strip()[:12000]))
        if feedback.strip():
            parts.append("人工修改意见（必须逐条落实）：%s" % feedback.strip()[:1500])
        parts.append(
            "跨包 import（src./app./lib. 开头）只能引用工作区里真实存在的文件，"
            "不确定就不要 import，直接在本文件实现，严禁臆造模块或函数。")
        parts.append("请给出可直接覆盖写入 %s 的完整代码（不是片段）。" % target)
        messages = [
            {"role": "system", "content": "你是资深工程师。只输出目标文件的完整源码，"
                                          "不要解释、不要 Markdown 围栏。"},
            {"role": "user", "content": "\n\n".join(parts)},
        ]
    finish = ""
    saw_reasoning = False
    for attempt in range(2):
        if attempt and mode != "snippet":
            messages = [
                {"role": "system", "content": "只输出完整源码，不要任何解释。"},
                {"role": "user", "content": "文件：%s\n要求：%s\n%s\n%s\n%s\n%s\n"
                                            "直接输出文件内容。"
                                            % (target, doing, how, interface_rule,
                                               interface_text[-16000:],
                                               module_manifest[-12000:])},
            ]
        reply = LLM.chat(messages, timeout=120, temperature=temperature,
                         max_tokens=16000, ai_id=ai_id, thinking=False)
        finish = reply.get("finish") or ""
        if reply.get("reasoning"):
            saw_reasoning = True
        content = (reply.get("content") or "").strip()
        code = _normalize_generated_code(target, content)
        if not code and content and "```" in content:
            raise llm_client.LLMError(
                "E-FORMAT", "模型返回的 Markdown 围栏不完整（finish_reason=%s），已拒绝写入。"
                            "再点一次重试，或换一个模型。" % (finish or "unknown"))
        if code and workspace:
            bad = test_unit.validate_local_imports(code, workspace)
            if bad:
                hint = ("你引用的这些模块在工作区里不存在：%s。只能 import 工作区里真实存在的"
                        "文件对应的模块；没有的就直接在本文件实现，严禁臆造。"
                        % "、".join(bad[:6]))
                if attempt == 0:
                    messages = [
                        {"role": "system", "content": "只输出完整源码，不要解释。"},
                        {"role": "user", "content":
                            "目标文件：%s\n%s\n\n你刚才的代码：\n```\n%s\n```\n"
                            "请重写这个文件，只使用真实存在的本地模块。"
                            % (target, hint, code[-4000:])},
                    ]
                    continue
                raise llm_client.LLMError(
                    "E-FORMAT", "生成的代码引用了工作区不存在的模块：%s" % "、".join(bad[:6]))
            # 跨模块名字也要在写入前核对：import 的本地模块存在，但名字不存在。
            # 当前任务自己的文件（可能本轮后面才补齐符号）只提示不拦截；其他模块硬拒绝，
            # 并把这些模块真实可用的导出清单回给模型，让它同一轮改对。
            try:
                issues = test_unit.local_import_name_issues(workspace, target, code)
            except Exception:
                issues = []
            task_files = {
                str(path).replace("\\", "/").strip()
                for path in (task.get("files") or []) if str(path).strip()}
            hard_issues = [issue for issue in issues
                           if issue.get("module_file") not in task_files]
            if hard_issues:
                hints = []
                for issue in hard_issues[:4]:
                    hints.append("从 %s 导入了不存在的名字：%s（该模块真实可用：%s）"
                                 % (issue.get("module") or "",
                                    "、".join(issue.get("missing") or []),
                                    "、".join((issue.get("available") or [])[:20]) or "无"))
                hint = ("代码里有本地模块不存在的名字，禁止臆造：" + "；".join(hints) +
                        "。请改成这些模块真实导出的名字，或直接在本文件实现。")
                if attempt == 0:
                    messages = [
                        {"role": "system", "content": "只输出完整源码，不要解释。"},
                        {"role": "user", "content":
                            "目标文件：%s\n%s\n\n你刚才的代码：\n```\n%s\n```\n"
                            "请重写这个文件，只使用真实存在的本地符号。\n"
                            "本地模块真实导出（只读参考）：\n%s"
                            % (target, hint, code[-4000:],
                               module_manifest[-12000:])},
                    ]
                    continue
                raise llm_client.LLMError(
                    "E-FORMAT", "生成的代码导入了不存在的本地名字：%s" % hint)
        if code:
            return code
    raise llm_client.LLMError(
        "E-FORMAT", "模型返回了空内容（finish_reason=%s）%s。可以把「模型」里的 max_tokens 调大，"
                    "或换一个非思考模型再点一次。"
        % (finish or "unknown",
           "，只返回了思考内容、没有正文" if saw_reasoning else ""))


def _spec_fixed_data_files(spec):
    """规格正文/验收/约束里明确要求的固定数据文件。"""
    texts = [spec.get("name") or "", spec.get("summary") or "",
             spec.get("body") or ""]
    texts.extend(str(item) for item in (spec.get("constraints") or []))
    for module in (spec.get("modules") or []):
        texts.append(str(module.get("goal") or ""))
        texts.extend(str(item) for item in (module.get("acceptance") or []))
    files = []
    for text in texts:
        for path in contract_mod.data_artifact_paths(text):
            if path not in files:
                files.append(path)
    # 同一份固定数据在规格里可能既写 `data/students.json`，也在说明文字里
    # 写简称 `students.json`。只创建 data/ 下的规范路径，不能把简写也当成
    # 第二个目标文件；否则种子任务会生成两套内容，随后在根目录副本上
    # 反复重写、触发 E-STALL，或让实现/测试读到不同的数据。
    canonical = {path.rsplit("/", 1)[-1]: path for path in files
                 if path.startswith("data/") and path.endswith(".json")}
    result = []
    for path in files:
        if "/" not in path and path in canonical:
            continue
        result.append(path)
    return result


def decompose_spec(spec):
    """设计规格 → (tasks, trace, stats)：三级结构（阶段 → 任务 → 子步骤）。

    分解规则（可解释、可复现）：
      P1 设计：工程骨架打头；P0 或涉及接口/数据模型的模块追加「方案与接口设计」
      P2 编码：每个模块一条「功能实现」，写明目标文件、技术路线、验收条款
      P3 测试：每个模块一条「单元测试与回归」，要求 pytest 用例矩阵
      P4 评审：每个模块一条「代码评审」，对照验收条款给结论（不拆子步骤）
      P5 交付：集成联调 + 交付清单，收所有分支
    子步骤归属：设计/测试任务拆子步骤；编码、交付、工程骨架与契约任务以完整文件为交付单元，
    steps 为空；P4 评审是一次性读码出结论，steps 也为空。
    每条任务都带 what（做什么）/ how（怎么做）/ files 或 steps / acceptance（验收）。
    `plan_from_tasks` 再把它们变成 DAG 节点。
    """
    modules = [dict(m) for m in (spec.get("modules") or [])]
    constraints = list(spec.get("constraints") or [])
    project_profile = _project_profile(spec)
    frontend_static = project_profile["project_type"] == "frontend_static"
    script_entry = (project_profile.get("entry") or ""
                    if project_profile.get("single_file") else "")
    single_script = bool(script_entry)
    stdlib_only = bool(project_profile.get("stdlib_only"))
    trace = []

    if not modules:
        modules = [{"id": "M1", "name": spec.get("summary") or spec.get("name") or "整体功能",
                    "goal": "", "priority": "P1", "acceptance": []}]
        trace.append("规格没有列模块，按整体功能当作单模块处理")
    trace.append("读取规格「%s」：%d 个模块、%d 条全局约束"
                 % (spec.get("name") or spec.get("id"), len(modules), len(constraints)))
    trace.append("技术栈识别：%s / %s / %s"
                 % (project_profile["project_type"], project_profile["language"],
                    project_profile["test_runner"]))
    if single_script:
        trace.append("规格硬约束：单文件 Python 入口 %s（仅标准库=%s），按规格生成骨架与实现任务，不生成 Flask/src 工程模板"
                     % (script_entry, stdlib_only))

    tasks = []
    seq = [0]
    spec_rev = int(spec.get("revision") or 1)
    spec_fingerprint = spec.get("content_hash") or _spec_hash(spec)

    def add(title, module, role, priority, estimate, deps, acceptance=None,
            kind="implementation", out_schema="code-result-v1", acceptance_sources=None,
            source_label=None, what="", how="", files=None, steps=None, level=2,
            part="", test_command=""):
        seq[0] += 1
        module_id = module.get("id") if module else ""
        module_name = module.get("name") if module else ""
        spec_ref = ("%s/%s" % (spec["id"], module_id)) if module else spec["id"]
        criteria = list(acceptance or [])
        source_refs = list(acceptance_sources or [])
        if len(source_refs) < len(criteria):
            fallback = source_label or "%s/derived/%s" % (spec_ref, kind)
            source_refs.extend([fallback] * (len(criteria) - len(source_refs)))
        phase = PHASE_OF.get(kind, "编码")
        task = {
            "id": "T%d" % seq[0],
            "title": title,
            "phase": phase,
            "phase_id": "P%d" % (PHASES.index(phase) + 1),
            "level": level,
            "what": what or title,
            "how": how or "按验收标准实现",
            "files": list(files or []),
            "steps": ([] if kind in CODE_WRITE_TASK_KINDS and steps is None else
                      list(steps if steps is not None else _steps_for(
                          kind, module or {}, role, criteria, profile=project_profile))),
            "module": module_name,
            "module_id": module_id,
            "role": role,
            "priority": priority,
            "estimate": estimate,
            "depends_on": list(deps),
            "acceptance": criteria,
            "acceptance_sources": source_refs[:len(criteria)],
            "spec_ref": spec_ref,
            "spec_revision": spec_rev,
            "spec_hash": spec_fingerprint,
            "kind": kind,
            "out_schema": out_schema,
            "project_type": project_profile["project_type"],
            "language": project_profile["language"],
            "test_runner": project_profile["test_runner"],
            **({"test_command": test_command} if test_command else {}),
            # 测试任务先进入人工审查；默认 60 秒超时，失败回退最多 3 次。
            **({"test_review_required": True, "test_timeout": 60,
                "max_rollbacks": test_unit.DEFAULT_MAX_ROLLBACKS}
               if kind == "verification" else {}),
            # 任务分组：分解时显式给，没给就按标题/kind 归一
            "part": part or part_of_task({"title": title, "kind": kind, "what": what}),
            "source": {
                "spec_id": spec["id"],
                "revision": spec_rev,
                "module_id": module_id,
                "module_name": module_name,
            },
        }
        tasks.append(task)
        return task

    contract = None
    if frontend_static:
        skeleton = add(
            "工程骨架与环境搭建", None, "前端", "P0", 1, [],
            ["浏览器可直接打开单页入口", "node --test 可执行前端测试"],
            kind="foundation", part="skeleton",
            what="建立纯前端单页项目：HTML 入口、ES modules、样式和 Node 测试基线",
            how="创建 index.html、src/app.js、src/styles.css 与 package.json；不创建后端服务",
            files=["README.md", "index.html", "src/app.js", "src/styles.css", "package.json"],
            source_label="%s/derived/engineering-skeleton" % spec["id"])
    elif single_script:
        sk_files = ["README.md", "tests/__init__.py"]
        if not stdlib_only:
            sk_files.insert(1, "requirements.txt")
        skeleton = add(
            "工程骨架与测试目录", None, "后端", "P0", 1, [],
            ["建立 README、测试目录与依赖声明（不写业务代码和占位测试）",
             "后续契约节点创建可启动的单文件入口 %s" % script_entry],
            kind="foundation", part="skeleton",
            what="按规格建立单文件脚本工程：测试目录、README 与依赖声明",
            how=("创建 tests/__init__.py、README.md%s；"
                 "不要在骨架子步骤里写 %s、不要写 assert True 占位测试；入口与公共契约由后续 Wave 0 契约节点统一创建"
                 % ("、requirements.txt" if not stdlib_only else "", script_entry)),
            files=sk_files,
            source_label="%s/derived/engineering-skeleton" % spec["id"])
        contract = add(
            "单文件 Wave 0 契约与公共骨架", None, "coder", "P0", 2,
            [skeleton["id"]],
            ["根目录 %s 提供单一启动入口（main() 或 serve_forever()）与 __main__ 入口" % script_entry,
             "公共常量、辅助函数、请求解析、响应构造、路由分发、存储访问全部集中在契约中",
             "后续模块只注册/实现自己的业务，不重复定义入口与公共 helper",
             "启动入口、端口与存储路径严格遵守规格；规格禁止配置时不得擅自增加 CLI/"
             "环境变量配置，也不得改变规格约定的默认端口和数据库路径"],
            kind="contract", part="contract", out_schema="code-result-v1",
            what=("先于全部模块实现，在根目录 %s 建立 Wave 0 契约："
                  "启动入口、公共常量/helper、路由分发约定、请求/响应格式、"
                  "数据库/存储约定与模块注册点" % script_entry),
            how=("读取规格全文和全局约束，只写公共骨架与该约定的最小启动逻辑；"
                 "不得代替各模块实现业务，也不得重复创建 src/ 或 Flask 工程；"
                 "helper/路由/存储接口必须被后续模块复用"),
            files=[script_entry],
            source_label="%s/derived/single-file-contract" % spec["id"])
        contract["contract"] = {
            "entry": script_entry,
            "requires": ["startup_entry", "public_helpers", "route_dispatch",
                         "request_response_format", "storage_contract"],
        }
        contract["requires_runnable_entry"] = True
        trace.append("单文件 Wave 0：先由契约节点建立 %s 的入口与公共契约，全部模块实现依赖它"
                     % script_entry)
    else:
        skeleton = add("工程骨架与环境搭建", None, "后端", "P0", 1, [],
                       ["Python 包与测试目录就位，测试可收集", "目录结构与规格存放就位"],
                       kind="foundation", part="skeleton",
                       what="把 Python 工程骨架和测试基线立起来",
                       how=("建 src/、tests/ 目录与包标记文件，写 tests/test_smoke.py 作为最小导入测试；"
                            "确保 python -m pytest -q 能收集测试。README、requirements.txt、"
                            "src/app.py、src/server.py 与 start.sh 由后续装配/交付任务负责，"
                            "不要在骨架阶段抢占这些文件"),
                       files=["src/__init__.py", "tests/__init__.py", "tests/test_smoke.py"],
                       source_label="%s/derived/engineering-skeleton" % spec["id"])

    # 文档证据 → 归属模块（按接口/表的标题与模块名做字面匹配）
    doc_profile = (_doc_profile(spec) if not frontend_static and not single_script
                   else {"endpoints": [], "tables": []})
    doc_eps, doc_tbls = {}, {}
    claimed = set()
    for method, path, label in doc_profile["endpoints"]:
        route_path = _endpoint_route_key(path)
        route_key = "%s %s" % (method.upper(), route_path)
        if not route_path or route_key in doc_eps:
            continue
        owner = _owner_of(_endpoint_owner_label(label, path, method), modules)
        if owner:
            doc_eps[route_key] = (method.upper(), route_path, owner["id"])
            claimed.add(owner["id"])
    claimed_tbl = set()
    for name, label in doc_profile["tables"]:
        owner = _claim("%s %s" % (name, label), modules, claimed_tbl)
        if owner:
            doc_tbls["%s %s" % (name, label)] = (name, owner["id"])
    if doc_eps or doc_tbls:
        trace.append("文档证据：%d 个接口、%d 张表，按名称归到相关模块"
                     % (len(doc_eps), len(doc_tbls)))

    design_count = 0
    data_count = 0
    api_count = 0
    review_of = {}
    base_dep = contract["id"] if single_script and contract else skeleton["id"]
    # 先把规格点名的固定数据文件交给一个明确任务创建，再让业务模块、
    # 装配和测试依赖它。否则验收里的 data/xxx.json 只存在于文字里，
    # 实现会各自猜路径，测试则得到一个没人负责的文件。
    owned_so_far = set()
    for existing in tasks:
        owned_so_far.update(contract_mod._task_files(existing))
    fixed_data = [path for path in _spec_fixed_data_files(spec)
                  if path not in owned_so_far]
    if fixed_data:
        data_seed = add(
            "固定数据文件与种子数据准备", None,
            "前端" if frontend_static else "后端", "P0", 1, [base_dep],
            ["按规格创建固定数据文件：" + "、".join(fixed_data),
             "文件内容与规格验收/探针中的示例一致，后续实现与测试直接读取"],
            kind="foundation", part="seed", out_schema="code-result-v1",
            what="创建规格明确引用的固定数据文件，作为实现、启动和测试的共同数据基石",
            how=("逐条读取规格正文、模块验收和全局约束中的固定文件路径与示例，"
                 "按原路径生成内容；JSON/YAML/TOML 文件必须是合法文本；"
                 "尊重规格要求的字段名、示例记录与初始值；任务验收条款中出现的"
                 "学号、姓名、教室编号、初始数组等固定值就是唯一种子数据，"
                 "必须逐字照用，不得用常识、设计示例或自编示例替换；"
                 "不要改写到别的路径，也不要在首次请求或测试运行时临时猜数据"),
            files=fixed_data,
            source_label="%s/derived/fixed-data" % spec["id"])
        trace.append("固定数据落成：%d 个文件由「%s」创建（%s）"
                     % (len(fixed_data), data_seed["title"], "、".join(fixed_data)))
        base_dep = data_seed["id"]
        if single_script:
            single_prev = base_dep
    single_prev = base_dep if single_script else ""
    single_tests = []
    for m in modules:
        priority = m.get("priority") or "P1"
        acc = list(m.get("acceptance") or [])
        role = _task_role((m.get("name") or "") + " " + (m.get("goal") or ""),
                          project_profile)
        estimate = TASK_PRIORITY_ESTIMATE.get(priority, 3) + (1 if len(acc) >= 3 else 0)
        module_ref = "%s/%s" % (spec["id"], m["id"])
        acc_sources = ["%s/acceptance/%d" % (module_ref, i + 1) for i in range(len(acc))]

        deps = [base_dep]
        if _needs_design(m):
            module_key = str(m.get("id") or "m").lower()
            design_stem = _module_slug(m)
            if single_script and design_stem != module_key:
                design_stem = "%s-%s" % (design_stem, module_key)
            design = add(("「%s」交互与模块设计" if frontend_static
                          else "「%s」方案与接口设计") % m["name"],
                         m, "架构师", priority, 2, deps,
                         (["输出浏览器模块输入输出与交互状态", "与规格验收条款逐条对齐"]
                          if frontend_static else
                          ["输出接口与数据结构说明", "与规格验收条款逐条对齐"]),
                         kind="design", part="skeleton", out_schema="design-v1",
                         what=(("给出「%s」的浏览器事件、模块函数、输入输出与异常状态约定"
                               if frontend_static else
                               "给出「%s」的接口、数据结构与错误码约定") % m["name"]),
                         how=(("写 docs/design-%s.md：DOM 事件、模块导出、状态与异常分支"
                              if frontend_static else
                              "写 docs/design-%s.md：接口表、字段表、异常分支")
                             % design_stem),
                         files=["docs/design-%s.md" % design_stem],
                         acceptance_sources=["%s/derived/design" % module_ref,
                                              "%s/acceptance" % module_ref])
            design_count += 1
            deps = [design["id"]]
            if single_script and contract:
                deps.append(contract["id"])

        # 文档证据：这个模块自己的接口与数据表 → 单独成任务（文档没写就不会有）
        slug = _module_slug(m)
        py_slug = _python_slug(m)
        mine_eps = [(method, path) for (method, path, oid) in doc_eps.values()
                    if oid == m["id"]]
        mine_tbls = [name for (name, oid) in doc_tbls.values() if oid == m["id"]]
        if mine_tbls and not single_script:
            data = add("「%s」数据模型与迁移" % m["name"], m, "后端", priority,
                       1 + (1 if len(mine_tbls) > 2 else 0), deps,
                       ["表结构与规格一致（%s）" % "、".join(mine_tbls[:3]),
                        "字段类型/约束/索引可落地，迁移脚本可重复执行"],
                       kind="implementation", part="data", out_schema="code-result-v1",
                       what="按规格建「%s」的数据模型：%s" % (m["name"], "、".join(mine_tbls)),
                       how="写 models；建表/改表脚本放 migrations/，含唯一键与外键",
                       files=["src/models/%s.py" % py_slug,
                              "migrations/001_%s.sql" % py_slug],
                       steps=[],
                       acceptance_sources=["%s/derived/data-model" % module_ref])
            deps = [data["id"]]
            data_count += 1
        # 验收测试在实现之前按规格/设计冻结，避免测试迁就实现。
        if single_script:
            test_file = "tests/test_%s.py" % str(m.get("id") or "m").lower()
            test_command = ""
            test_steps = []
            for idx, item in enumerate(acc or ["按规格正文逐条验证"]):
                test_steps.append({
                    "title": "冻结验收 %d" % (idx + 1),
                    "how": ("为该验收点写断言：%s；通过 python %s 启动真实服务走真实 HTTP，"
                            "或导入 %s 的公开函数；端口/数据库路径按规格决定，规格允许配置时"
                            "使用动态空闲端口与临时数据库，规格固定时使用规格值并把工作目录"
                            "放到临时副本，避免污染真实数据；不得假设 Flask/src 包存在"
                            % (_brief(item, 40), script_entry, script_entry)),
                    "file": test_file,
                    "symbols": [],
                    "assertion": item,
                    "est_lines": 20,
                })
            test_steps.append({
                "title": "记录测试骨架",
                "how": "python -m pytest -q %s" % test_file,
                "file": test_file, "symbols": [],
                "assertion": "所有用例通过且失败现场完整记录",
                "est_lines": 5,
            })
            test_what = ("为「%s」冻结验收测试：按规格入口 %s 真实验证正常 / 边界 / 异常"
                         % (m["name"], script_entry))
            test_how = ("pytest：%s，从规格入口 python %s 走真实 HTTP/公开接口验证"
                        "（不假设 Flask/src 包）" % (test_file, script_entry))
        else:
            test_file = ("tests/%s.test.mjs" % slug if frontend_static
                         else "tests/test_%s.py" % py_slug)
            test_command = ("node --test %s" % test_file if frontend_static else "")
            test_steps = None
            test_what = "为「%s」冻结验收测试：正常 / 边界 / 异常" % m["name"]
            test_how = (("Node 内置测试：%s，命令 %s" % (test_file, test_command))
                        if frontend_static else
                        "pytest：%s，命令 python -m pytest -q" % test_file)
        test_spec = add("「%s」验收测试冻结" % m["name"], m, "测试", priority,
                        1 + (1 if len(acc) >= 3 else 0),
                        list(deps),
                        acc or ["按规格正文逐条验证"],
                        kind="verification", part="testgen", out_schema="test-v1",
                        what=test_what, how=test_how, steps=test_steps,
                        files=[test_file], test_command=test_command,
                        acceptance_sources=acc_sources or ["%s/body" % module_ref])
        test_spec["testgen_only"] = True
        test_spec["test_frozen"] = True
        # 先冻结测试，再做实现；实现节点只能读这些测试。
        deps = list(dict.fromkeys(list(deps) + [test_spec["id"]]))

        if single_script:
            # 规格明确是单文件入口：一个模块一次交付完整文件内容，不按流程拆步骤。
            impl_steps = []
            impl_files = [script_entry]
            impl_what = "在根目录单文件入口 %s 内完整实现「%s」：%s；验收：%s" % (
                script_entry, m["name"], _brief(m.get("goal") or "", 80),
                "；".join(_brief(a, 60) for a in acc))
            impl_how = ("读取 %s 当前完整文件和 Wave 0 契约，只实现本模块功能并复用它提供的"
                        "入口、公共 helper、路由分发/请求响应格式/存储约定；不得重定义入口或"
                        "其他已存在的公共函数；不创建 src/、src/api/ 包，不使用规格未要求的框架；"
                        "遵守全局约束（%s）" % (
                            script_entry,
                            "仅标准库" if stdlib_only else "按规格约束"))
        else:
            impl_steps = []
            impl_files = _impl_files(m, role, project_profile)
            impl_what = _impl_what(m, acc)
            impl_how = _impl_how(m, role, acc, project_profile)
            module_text = " ".join([(m.get("name") or ""), (m.get("goal") or "")]
                                   + [str(a) for a in acc])
            matched = [str(c) for c in constraints
                       if not frontend_static and _brief(c, 400)
                       and any(word in module_text for word in
                               [w for w in re.split(r"[\s，,。；;：:（）()]+", str(c)) if len(w) >= 2][:6])]
            if matched:
                impl_how += "；必须满足相关全局约束：" + "；".join(_brief(c, 60) for c in matched[:4])
        if single_script and single_prev and single_prev != base_dep:
            # 单文件的所有模块共享同一个入口文件：上一个模块写完，下一个
            # 模块才能读改写。配合调度器的文件互斥，保证只有一个写者。
            deps = list(dict.fromkeys(list(deps) + [single_prev]))
        impl = add("「%s」功能实现" % m["name"], m, role, priority, estimate, deps, acc,
                   kind="implementation", part="feature", out_schema="code-result-v1",
                   what=impl_what, how=impl_how,
                   files=impl_files, steps=impl_steps, acceptance_sources=acc_sources)
        if single_script:
            impl["requires_runnable_entry"] = True
            single_prev = impl["id"]

        # 路由/API 必须建立在本模块已经落成的业务接口上。以前先生成 API、再生成
        # 功能实现，API Agent 只能猜 AuditService 在哪个模块、有哪些方法，最终会
        # 出现“导入不存在的类 / 调用不存在的方法”。现在固定为：
        # 数据/设计 → 功能实现 → API → 测试 → 评审。
        api = None
        if mine_eps and not single_script:
            api = add("「%s」接口实现" % m["name"], m, "后端", priority,
                      1 + (1 if len(mine_eps) > 2 else 0), [impl["id"]],
                      list(acc) or ["按规格正文逐条验证"],
                      kind="implementation", part="api", out_schema="code-result-v1",
                      what="实现「%s」的 %d 个接口：%s"
                           % (m["name"], len(mine_eps),
                              "、".join(_endpoint_label(*e) for e in mine_eps[:6])),
                      how="读取本模块已经生成的业务层公开接口，再按规格实现请求校验、调用与统一返回体；严格遵循规格接口约定与全局会话/错误响应约定",
                      files=_api_files(m),
                      steps=[],
                      acceptance_sources=acc_sources or ["%s/body" % module_ref])
            api_count += 1

        test = add("「%s」单元测试与回归" % m["name"], m, "测试", priority,
                   1 + (1 if len(acc) >= 3 else 0),
                   [api["id"] if api else impl["id"]],
                   acc or ["按规格正文逐条验证"],
                   kind="verification", part="test", out_schema="test-v1",
                   what=("在冻结测试上运行「%s」真实回归" % m["name"]),
                   how="读取已冻结的 %s，不修改断言；运行失败时按证据回退实现" % test_file,
                   steps=[],
                   files=[test_file], test_command=test_command,
                   acceptance_sources=acc_sources or ["%s/body" % module_ref])
        test["test_frozen"] = True
        test["test_phase"] = "approved"

        review = add("「%s」代码评审" % m["name"], m, "评审", priority, 1, [test["id"]],
                     acc or ["实现与验收条款一致"],
                     kind="review", part="review", out_schema="review-v1",
                     what="对照验收条款评审「%s」的实现，给出问题清单与结论" % m["name"],
                     how="读实现与测试，检查重复逻辑/异常处理/硬编码/越界；阻塞问题必须列出",
                     files=[], acceptance_sources=acc_sources or ["%s/body" % module_ref])
        review_of[m["id"]] = review
        if single_script:
            single_tests.append(test)

    if single_script:
        # 单文件只有写完最后一个模块才是完整可测实现；模块测试统一等最终
        # 实现节点完成，避免每个模块测试去测一个尚未写完的脚本。
        for t in single_tests:
            t["depends_on"] = [single_prev]
        trace.append("单文件入口 %s 的 %d 个实现按规格模块串行，测试统一等待最终实现"
                     % (script_entry, len([t for t in tasks
                                           if t.get("kind") == "implementation"
                                           and t.get("part") == "feature"])))

    # 模块划分表里的依赖列 → 真正的任务依赖：被依赖模块的入口任务先做。
    # 加边前先查可达性，成环的边直接不加（并在 trace 里记账）。
    by_id = {t["id"]: t for t in tasks}
    entry = {}
    for t in tasks:
        if not t["module_id"]:
            continue
        if t["kind"] in ("design", "implementation"):
            prev = entry.get(t["module_id"])
            if prev is None or t["kind"] == "design":
                entry[t["module_id"]] = t

    def _reaches(src_id, dst_id, seen=None):
        seen = seen or set()
        if src_id == dst_id:
            return True
        if src_id in seen:
            return False
        seen.add(src_id)
        return any(_reaches(d, dst_id, seen) for d in by_id[src_id].get("depends_on", []) if d in by_id)

    edge_n, cycle_n = 0, 0
    for m in modules:
        tgt = entry.get(m.get("id"))
        if not tgt:
            continue
        for dep in (m.get("deps") or []):
            src = entry.get(dep)
            if not src or src["id"] == tgt["id"]:
                continue
            if src["id"] in tgt["depends_on"]:
                continue
            if _reaches(src["id"], tgt["id"]):
                cycle_n += 1      # 依赖反向成环：丢掉这条，不硬塞
                continue
            tgt["depends_on"].append(src["id"])
            edge_n += 1
    if edge_n:
        trace.append("模块依赖落成 %d 条任务先后关系%s"
                     % (edge_n, "（另有 %d 条成环已丢弃）" % cycle_n if cycle_n else ""))

    if design_count:
        trace.append("P0 或涉及接口的模块追加「方案与接口设计」：%d 条" % design_count)
    if data_count or api_count:
        trace.append("按文档证据追加：数据模型 %d 条、接口实现 %d 条（没写接口/表的规格不会有这些）"
                     % (data_count, api_count))
    trace.append("每个模块固定四段：功能实现 → 单元测试 → 代码评审 → 汇入集成")
    trace.append("实现任务按优先级估时：P0 5 人日 / P1 3 人日 / P2 2 人日，验收条款 ≥3 条再 +1")

    tails = [t["id"] for t in tasks
             if not any(t["id"] in other["depends_on"] for other in tasks)]
    # 非纯前端项目必须先把各模块装配成一个能启动的应用，再做端到端联调。
    # 以前模板直接让“集成联调”节点把模块“装到一起”（该节点只能写测试文件），
    # 结果所有模块各自选用框架/存储/响应结构，整个工作区没有可运行入口，
    # 集成节点和“成果展示/试运行”都无从下手。
    assembly = None
    if not frontend_static and not single_script:
        assembly_port = contract_mod.runtime_port_from_spec(spec)
        port_hint = (
            "监听端口 %d（规格明确要求，不得改成别的端口）" % assembly_port
            if assembly_port else
            "监听端口按规格选型，规格未指定时用 PORT 默认 8000")
        needs_ui = contract_mod.requires_ui(spec, tasks)
        assembly_acceptance = [
            "统一入口可启动，所有模块接口在同一应用下可访问",
        ]
        if needs_ui:
            assembly_acceptance.append("静态页面可直接访问并与后端接口连通")
        assembly_acceptance.append("requirements.txt 列出真实依赖，按 README 可本地启动")
        assembly_files = ["src/app.py", "src/server.py", "start.sh", "requirements.txt"]
        if needs_ui:
            assembly_files.append("static/index.html")
        assembly_how = (
            "逐个读取 docs/design-m*.md 的 public_api 与接口说明，核对每个模块实际导出的函数、类和调用签名；"
            "有的模块没有 src/api/mN.py，只在 service 暴露函数，不同模块的 handler 参数/返回结构也可能不同。"
            "按真实入口接线或写薄适配器，禁止假设所有模块都有统一的 src.api.mN.handle_request(dict) 接口，"
            "禁止动态猜测模块名。契约 api_contract 的每条路径/方法都必须映射到真实存在的处理函数。"
            "同一 API 前缀下不同动作可能属于不同模块，必须按契约路径、方法和模块归属精确分流，"
            "禁止用 `/api/reservations` 之类前缀把查询、取消、签到或历史记录全部交给创建模块。"
            "若契约 integration.root_page 非空，必须在应用入口提供对应 GET 路由，直接返回 static/index.html "
            "并带 text/html Content-Type；页面必须包含登录、预约、签到、取消入口。"
            "在 src/app.py 扩展/提供唯一的 create_app() 并注册全部路由"
            "（可写薄适配器统一各模块的响应结构与存储），在 src/server.py "
            "提供可执行入口（%s）；若规格要求 ./start.sh 或脚本启动，"
            "在项目根写 start.sh 并调用 python -m src.app（若工作区存在 .venv，"
            "优先使用其中解释器，避免第三方依赖只在 venv 里导致启动失败），"
            "不得再另建 app/__init__.py 入口。"
        )
        if needs_ui:
            assembly_how += (
                "静态页面放 static/index.html。"
                "静态页面调用写接口（POST/PUT/PATCH）时，必须从契约验收/探针示例中读出"
                "每个写接口的完整请求体字段，全部做成可见输入或明确默认值并随请求提交，"
                "字段名和类型与契约一致；不能只提交部分字段，也不能依赖后端补默认值"
                "（例如创建预约必须提交 purpose、headcount、contact）。"
            )
        assembly_how += "依赖写 requirements.txt"
        assembly_how = assembly_how % port_hint
        assembly = add(
            "应用装配与运行入口", None, "后端", "P0", 2, tails,
            assembly_acceptance,
            kind="implementation", part="integrate", out_schema="code-result-v1",
            what=("把各模块装成一个可启动的应用：统一入口、路由注册、静态页面与依赖清单"
                  if needs_ui else
                  "把各模块装成一个可启动的应用：统一入口、路由注册与依赖清单"),
            how=assembly_how,
            files=assembly_files,
            source_label="%s/derived/assembly" % spec["id"])
        trace.append("P5 增加「应用装配与运行入口」：统一入口、静态页面与依赖（原模板只到集成测试）")
    integ_deps = [assembly["id"]] if assembly else tails
    integ_acc = ["端到端跑通主流程", "回归既有功能无退化"] + constraints
    integ_sources = [
        "%s/derived/integration-e2e" % spec["id"],
        "%s/derived/integration-regression" % spec["id"],
    ] + ["%s/constraints/%d" % (spec["id"], i + 1) for i in range(len(constraints))]
    integ = add("集成联调与整体验收", None, "测试", "P0", 2, integ_deps, integ_acc,
                kind="integration", part="integrate", out_schema="test-v1",
                what="把所有模块装到一起，跑端到端主流程并回归",
                how=("node --test 跑全量前端用例；按约束逐条核对" if frontend_static
                     else ("python -m pytest -q 跑全量用例（单文件入口 %s，按规格真实启动/HTTP 验证）；按约束逐条核对"
                           % script_entry if single_script
                           else "python -m pytest -q 跑全量用例；按约束逐条核对")),
                files=(["tests/integration.test.mjs"] if frontend_static
                       else ["tests/test_integration.py"]),
                test_command=("node --test" if frontend_static else ""),
                acceptance_sources=integ_sources)
    add("交付清单与上线说明", None, "架构师", "P1", 1, [integ["id"]],
        ["启动方式、配置文件、遗留风险写清楚"],
        kind="delivery", part="delivery", out_schema="code-result-v1",
        what="输出交付清单：怎么启动、怎么配置、还有哪些风险",
        how="写 README 的「运行方式」与「已知限制」两节",
        files=["README.md"],
        source_label="%s/derived/delivery" % spec["id"])
    if constraints:
        trace.append("%d 条全局约束并入整体验收清单" % len(constraints))

    phases = {}
    for t in tasks:
        phases.setdefault(t["phase"], []).append(t["id"])
    trace.append("阶段划分：" + "；".join("%s %d 条" % (p, len(phases.get(p, [])))
                                        for p in PHASES if phases.get(p)))

    stats = {
        "modules": len(modules),
        "tasks": len(tasks),
        "p0": len([t for t in tasks if t["priority"] == "P0"]),
        "estimate": sum(t["estimate"] for t in tasks),
        "depth": _task_depth(tasks),
        "phases": {p: len(phases.get(p, [])) for p in PHASES},
        "steps": sum(len(t["steps"]) for t in tasks),
        "endpoints": len(doc_eps),
        "tables": len(doc_tbls),
    }
    trace.append("共 %d 条任务 / %d 个子步骤，最长依赖链 %d 层，合计 %d 人日"
                 % (stats["tasks"], stats["steps"], stats["depth"], stats["estimate"]))
    return {"tasks": tasks, "trace": trace, "stats": stats}


class PMAgent:
    """PM 分解契约：实现可替换，但 tasks[] 的字段必须保持稳定。"""

    name = "rule"

    def decompose(self, spec, context=None):
        return decompose_spec(spec)


PM_AGENT = PMAgent()


# --------------------------------------------------------------------------
# 可替换的 Agent 执行器接口（B 任务）
#
# 编排器只依赖 `Agent.run(node, context) -> AgentResult` 这一个契约，不关心
# 具体实现是模拟器还是真实模型。MockAgent 用确定性模拟器产出可复现的结果，
# 保证 Mock 模式下全流程无需任何外部 API；LLMAgent 是可选的真实模型适配器，
# 通过环境变量/配置接入 OpenAI 兼容端点，失败时返回可分类、可重试的错误。
#
# 接入其它实现只需实现 run() 并注册到 AGENTS，编排器与前端都不用改。
# --------------------------------------------------------------------------
# 错误分类：code 是稳定错误码，category 是归类，retryable 决定是否自动重试。
AGENT_ERR = {
    "E-TIMEOUT": {"category": "timeout", "label": "执行超时", "retryable": True},
    "E-FORMAT":  {"category": "format",  "label": "格式门",   "retryable": True},
    "E-COMPILE": {"category": "compile", "label": "编译门",   "retryable": True},
    "E-REVIEW":  {"category": "review",  "label": "评审门",   "retryable": True},
    # 只有确认是用例/验收失败时才触发 rollback_to；测试环境问题仍使用 E-REVIEW。
    "E-TEST-FAIL": {"category": "test", "label": "测试未通过", "retryable": True},
    "E-NETWORK": {"category": "network", "label": "网络/服务", "retryable": True},
    "E-QUOTA":   {"category": "quota",   "label": "模型额度", "retryable": False},
    "E-AGENT":   {"category": "agent",   "label": "执行器",   "retryable": False},
    # 模型只读/只分析，没实际改动任务目标文件：通常是上下文或循环问题，
    # 带工具调用摘要做一次自动重试，而不是直接转人工。
    "E-NOWRITE": {"category": "agent",   "label": "未产生有效写入", "retryable": True},
    # 同一上下文连续重跑拿到逐字相同的输出：不是暂时性故障，重试只会重复失败
    "E-STALL":   {"category": "stall",   "label": "重试无变化", "retryable": False},
    # 阶段 3 测试单元的稳定分级；这些错误都由测试单元逻辑决定回退目标。
    "FAILED_ENV":       {"category": "environment", "label": "环境阻断", "retryable": False},
    "FAILED_TEST":      {"category": "test_code",  "label": "测试代码错误", "retryable": False},
    "FAILED_IMPORT":    {"category": "implementation", "label": "实现导入错误", "retryable": False},
    "FAILED_ASSERTION": {"category": "assertion",  "label": "断言失败", "retryable": False},
    "FAILED_TIMEOUT":   {"category": "timeout",    "label": "测试超时", "retryable": False},
    # 设计输出与冻结的验收契约冲突：归因到规格/设计，不归因到实现。
    "DESIGN_CONTRACT_CONFLICT": {"category": "design_conflict",
                                 "label": "设计契约冲突", "retryable": True},
    "PRD_CONTRACT_CONFLICT": {"category": "requirements_conflict",
                              "label": "PRD 契约冲突", "retryable": True},
    # 执行器说成功、却拿不出报告：这是假绿，必须与测试失败区分开
    "FAILED_REPORT_MISSING": {"category": "report", "label": "报告缺失", "retryable": False},
    "FAILED_COVERAGE":  {"category": "coverage",   "label": "验收未覆盖", "retryable": False},
    # 进程崩溃/重启导致在途节点结果未知，只用于 _recover 标记，不走重试
    "E-INTERRUPT": {"category": "interrupt", "label": "运行中断", "retryable": False},
}

# Agent 节点未显式声明 timeout 时的兜底时限（秒）。执行在独立线程里进行，
# 超时由调度循环判定，线程本身无法被杀掉，其迟到结果按 token 丢弃。
EXEC_TIMEOUT_DEFAULT = 60.0
# 评审节点要读多个文件再跑一遍模型，单独给一个更宽的兜底时限
REVIEW_TIMEOUT_DEFAULT = 120
# 测试节点"生成阶段"（模型写测试）的看门狗兜底：生成不是执行，不能套 test_timeout（默认 60s）。
GEN_TIMEOUT_DEFAULT = 300.0
# 评审要输出结构化 JSON（结论 + 问题清单 + 验收对照），比一般节点更费输出预算：
# 用户配置小于下限时按下限给（思考类模型常把 token 花在 reasoning 上，正文本就吃紧）
REVIEW_MIN_TOKENS = 4000
REVIEW_MAX_TOKENS = 16000


def make_error(code, reason, gate=None):
    meta = AGENT_ERR.get(code, {"category": "agent", "label": "执行器", "retryable": False})
    return {"code": code, "category": meta["category"], "label": meta["label"],
            "retryable": meta["retryable"], "reason": reason, "gate": gate or {}}


class AgentResult:
    def __init__(self, ok, output=None, error=None):
        self.ok = ok
        self.output = output or {}
        self.error = error

    @classmethod
    def success(cls, output):
        return cls(True, output=output)

    @classmethod
    def failure(cls, error, output=None):
        return cls(False, output=output, error=error)


# 交付物契约：声明了什么 schema，产物就必须长得像这个 schema。
# 之前格式门只把名字写进日志、从不校验内容，pm 节点产出 verify-v1 也照样"通过"。
OUTPUT_SCHEMAS = {
    "prd-v1": (("summary", str), ("requirements", list), ("tasks", list)),
    "design-v1": (("endpoints", list), ("entities", list)),
    "code-result-v1": (("loc", int),),          # 重构产物没有 files，只认代码量
    "scan-v1": (("score", int),),
    "test-v1": (("passed", int), ("total", int)),
    "verify-v1": (("merged", bool),),
    # AI 评审报告：结论、分数、问题清单三样缺一不可
    "review-v1": (("verdict", str), ("score", int), ("findings", list)),
}


def check_output_schema(schema, output):
    """返回 (是否合格, 原因)。未登记的自定义 schema 一律放行，避免卡住扩展。"""
    if not schema or schema not in OUTPUT_SCHEMAS:
        return True, ""
    if not isinstance(output, dict):
        return False, "产物不是 JSON 对象"
    artifact = output.get("artifact")
    if artifact != schema:
        return False, "产物声明的是 %r，节点要求 %r" % (artifact, schema)
    for key, expect in OUTPUT_SCHEMAS[schema]:
        if key not in output:
            return False, "缺少必填字段 %s" % key
        if not isinstance(output[key], expect):
            return False, "字段 %s 应为 %s，实际是 %s" % (
                key, expect.__name__, type(output[key]).__name__)
    return True, ""


class Agent:
    name = "base"

    def run(self, node, context):
        """执行一个 agent 节点，返回 AgentResult。context 由编排器注入。"""
        raise NotImplementedError


def _mock_output(n, context=None):
    """确定性模拟产物：**按节点声明的 out_schema 产出**，保证"声明什么就给什么"。

    旧版按节点 id（N4/N6/N7）分支，只对内置那套流程成立；一旦换成生成的图，
    N4 可能是"认证与账号实现"，却会拿到安全扫描的产物。改成契约驱动后，
    格式门校验才有意义（否则永远名不副实）。
    """
    context = context or {}
    role = n.get("role")
    name = n.get("name") or ""
    schema = n.get("out_schema") or {
        "pm": "prd-v1", "architect": "design-v1",
        "coder": "code-result-v1", "tester": "test-v1", "reviewer": "verify-v1",
        "qa": "verify-v1",
    }.get(role, "verify-v1")

    if schema == "prd-v1":
        tasks = context.get("tasks") or []
        if tasks:
            requirements = _clone(tasks)
        else:
            requirements = [{"id": "R1", "title": "梳理范围与关键交互"},
                            {"id": "R2", "title": "拆分模块与依赖"},
                            {"id": "R3", "title": "定义验收标准"}]
        return {"artifact": "prd-v1",
                "summary": (context.get("requirement") or name)[:80],
                "requirements": requirements,
                "tasks": _clone(tasks),
                "acceptance": ["每条任务有验收标准", "依赖关系完整、无环"]}
    if schema == "design-v1":
        entities = [
            {"id": "user", "name": "用户账户", "kind": "model"},
            {"id": "session", "name": "登录会话", "kind": "model"},
            {"id": "auth", "name": "认证服务", "kind": "service"},
        ]
        endpoints = [
            {"id": "E1", "method": "POST", "path": "/api/login", "name": "登录", "entity": "user"},
            {"id": "E2", "method": "POST", "path": "/api/logout", "name": "登出", "entity": "session"},
            {"id": "E3", "method": "GET", "path": "/api/me", "name": "当前用户", "entity": "user"},
        ]
        relations = [
            {"from": "E1", "to": "user", "label": "验证并写入"},
            {"from": "E1", "to": "auth", "label": "调用"},
            {"from": "E2", "to": "session", "label": "失效"},
            {"from": "E3", "to": "user", "label": "读取"},
        ]
        return {"artifact": "design-v1", "entities": entities, "endpoints": endpoints,
                "relations": relations, "tables": 2, "planned_cases": 6}
    if schema == "code-result-v1":
        return {"artifact": "code-result-v1", "loc": 0,
                "summary": "模拟运行：未生成文件，也未在本机执行代码"}
    if schema == "scan-v1":
        return {"artifact": "scan-v1", "critical": 0, "high": 1, "score": 92,
                "findings": ["口令未加盐（中危）"]}
    if schema == "test-v1":
        criteria = list(n.get("acceptance") or [])
        results = [{
            "criterion": item,
            "status": "pass",
            "evidence": "mock://%s/acceptance/%d" % (n.get("task_id") or n.get("id"), i + 1),
        } for i, item in enumerate(criteria)]
        if not results:
            return {"artifact": "test-v1", "passed": 12, "total": 12,
                    "duration_ms": 1840, "acceptance_results": []}
        return {"artifact": "test-v1", "passed": len(results), "total": len(results),
                "duration_ms": 1840, "acceptance_results": results}
    if schema == "verify-v1":
        return {"artifact": "verify-v1", "merged": True, "regression": "pass", "coverage": 0.84}
    if schema == "review-v1":
        # 没接 AI 评审时的占位结论：**明确标注是模拟**，不冒充真实评审
        return {"artifact": "review-v1", "kind": "mock-review", "verdict": "pass",
                "score": 88, "findings": [], "blocking": [], "suggestions": [],
                "summary": "模拟评审：本次没有接入 AI 评审（未配置模型或已关闭），"
                           "只占位走流程，不代表代码质量结论",
                "ai": {"available": False, "note": "模拟执行器"}}
    # 自定义 schema：至少把声明的名字回给格式门，具体结构由使用者自己约定
    return {"artifact": schema, "note": "模拟执行器产物", "node": n.get("id")}


class MockAgent(Agent):
    """确定性模拟执行器：无外部依赖，现场演示与测试的默认实现。"""

    name = "mock"

    def run(self, node, context):
        fault = context.get("fault")
        if fault:
            return AgentResult.failure(fault)
        output = _mock_output(node, context)
        # 审核退回后的重跑：把退回意见带进产物，避免"内容没有任何改变"
        rework = context.get("rework") or {}
        if rework:
            note = str(rework.get("note") or "").strip()
            round_no = int(rework.get("round") or 1)
            output["rework_note"] = note
            output["revision"] = round_no
            output["revised"] = True
            summary = output.get("summary")
            if isinstance(summary, str):
                output["summary"] = (summary + "｜已按第 %d 轮退回意见修订" % round_no)[:200]
            output.setdefault("changes", []).append(
                "第 %d 轮退回意见：%s" % (round_no, note))
        return AgentResult.success(output)


def _llm_prompt(node, context):
    schema = node.get("out_schema", "default")
    required = {
        "prd-v1": 'artifact="prd-v1"、summary 字符串、requirements 数组、tasks 数组',
        "design-v1": 'artifact="design-v1"、endpoints 数组、entities 数组',
        "code-result-v1": 'artifact="code-result-v1"、loc 整数、files 数组、summary 字符串',
        "scan-v1": 'artifact="scan-v1"、score 整数',
        "test-v1": (
            'artifact="test-v1"、passed 整数、total 整数、failed 整数、'
            'skipped 整数、collect_errors 整数、acceptance_results 数组'
        ),
        "verify-v1": (
            'artifact="verify-v1"、merged 布尔值、regression 字符串、'
            'summary 字符串、blocking 数组'
        ),
    }.get(schema)
    parts = [
        "你在 AutoFlow 工作流中扮演角色「%s」执行节点「%s」。" % (node.get("role"), node.get("name")),
        "原始需求：" + (context.get("requirement") or "（无）"),
        "请输出与该节点交付物（%s）一致的 JSON 对象，不要输出多余解释。" % schema,
    ]
    if required:
        parts.append("必须包含字段：%s。" % required)
    if node.get("acceptance"):
        parts.append("验收条款：" + "；".join(str(item) for item in node["acceptance"][:8]))
    deps = context.get("deps") or []
    if deps:
        parts.append("上游节点：" + "、".join(deps))
    rework = context.get("rework") or {}
    if rework.get("note"):
        parts.append("人工已退回修改（第 %s 轮），必须落实以下意见后再输出：%s"
                     % (rework.get("round") or 1, rework.get("note")))
    if context.get("contract"):
        try:
            summary = contract_mod.prompt_summary(context.get("contract"))
        except Exception:
            summary = ""
        if summary:
            parts.append(summary)
    return "\n".join(parts)


def _is_design_node(node):
    return node.get("kind") == "design" or node.get("out_schema") == "design-v1"


def _parse_llm_output(content, schema):
    """把模型 content 解析为节点声明的 JSON 产物，而不是套 llm-v1 外壳。"""
    if isinstance(content, dict):
        content.setdefault("artifact", schema)
        return content
    text = (content or "").strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*", "", text, flags=re.I)
        text = re.sub(r"\s*```$", "", text)
    try:
        value = json.loads(text)
    except Exception:
        start, end = text.find("{"), text.rfind("}")
        if start < 0 or end <= start:
            raise ValueError("模型输出不是 JSON 对象")
        try:
            value = json.loads(text[start:end + 1])
        except Exception as exc:
            raise ValueError("模型输出 JSON 解析失败：%s" % exc)
    if not isinstance(value, dict):
        raise ValueError("模型输出必须是 JSON 对象")
    value.setdefault("artifact", schema)
    return value


class LLMAgent(Agent):
    """可选的真实模型适配器：通过统一 LLMClient 调用节点指派的模型。

    页面保存的多 AI 配置与环境变量都由 SettingsStore 统一读取；这里仅传递
    节点已解析出的 ``ai_id``，避免执行器另起一套配置来源。调用失败时保留
    LLMClient 的稳定错误码，供编排器决定是否重试。
    """

    name = "llm"

    def run(self, node, context):
        timeout = int(node.get("timeout") or 60)
        schema = node.get("out_schema") or "default"
        messages = [
            {"role": "system", "content": "你是 AutoFlow 工作流中的角色 Agent，只输出 JSON。"},
            {"role": "user", "content": _llm_prompt(node, context)},
        ]
        # 需求解析/汇总这类节点的产物很长：默认 4096 会把 JSON 截断，而且没有
        # response_format=json_object 时模型容易漏逗号。这里统一开 JSON 模式，
        # 并按 finish_reason=length 自动翻倍预算重试。
        budget = max(8192, int(SETTINGS.data.get("max_tokens") or 4096))
        try:
            for attempt in range(3):
                reply = LLM.chat(messages, timeout=timeout, temperature=0.2,
                                 force_json=True, max_tokens=budget,
                                 ai_id=context.get("ai_id") or None)
                content = reply.get("content") or ""
                truncated = str(reply.get("finish") or "").lower() == "length"
                if truncated and budget < 32000:
                    budget = min(32000, max(16384, budget * 2))
                    messages.append({
                        "role": "user",
                        "content": "上次输出被截断。请精简描述，但保留全部必填字段，只输出完整 JSON。",
                    })
                    continue
                try:
                    output = _parse_llm_output(content, schema)
                except ValueError as exc:
                    if attempt < 2:
                        messages.append({
                            "role": "user",
                            "content": "上次输出不是合法 JSON（%s）。请只输出一个完整合法的 JSON 对象，"
                                       "不要包含解释、注释或代码围栏。" % exc,
                        })
                        continue
                    return AgentResult.failure(make_error("E-FORMAT", str(exc)))
                return AgentResult.success(output)
            return AgentResult.failure(make_error(
                "E-FORMAT", "模型输出在 %d token 上限内仍未给出合法 JSON" % budget))
        except llm_client.LLMError as exc:
            return AgentResult.failure(make_error(exc.code, exc.message))
        except Exception as exc:
            return AgentResult.failure(make_error("E-AGENT", "模型调用异常：%s" % exc))


class DesignAgent(Agent):
    """设计节点专用：无工具，只返回可校验的 design-v1 JSON。"""

    name = "design"

    def __init__(self, client=None):
        self.client = client or LLM

    def run(self, node, context):
        task = dict(context.get("task") or {})
        spec = context.get("spec") or {}
        upstream = context.get("upstream") or []
        contract = context.get("contract") or {}
        ctask = None
        if contract:
            ctask = contract_mod.task_for_node(contract, node, task)
            if ctask:
                # 设计也必须看到契约补全后的完整验收，而不是任务清单里被截断的前 8 条。
                task = contract_mod.scoped_task(task, contract, ctask)
        has_task = bool((ctask or {}).get("task_id")
                        or task.get("id") or node.get("task_id"))
        module_id = str((ctask or {}).get("module_id")
                        or task.get("module_id") or "").strip().upper()
        owned_paths: List[str] = []
        if has_task:
            for module in (contract.get("modules") or []):
                if (str(module.get("module_id") or "").strip().upper()
                        == module_id):
                    owned_paths = list(module.get("owned_paths") or [])
                    break
            if not owned_paths:
                owned_paths = [
                    path for item in (contract.get("tasks") or [])
                    if str(item.get("module_id") or "").strip().upper() == module_id
                    for path in (item.get("allowed_write") or [])
                ]
        owned_py = [str(path) for path in owned_paths if str(path).endswith(".py")]
        api_example = "src.m2.service.list_items"
        if owned_py:
            api_example = owned_py[0][:-3].replace("/", ".") + ".list_items"
        system_lines = [
            "你是架构师，只负责产出 design-v1 设计 JSON。",
            "不要调用工具，不要创建或修改文件，不要运行命令。",
            "只输出一个 JSON 对象，必须包含 artifact=\"design-v1\"、"
            "endpoints 数组、entities 数组和 public_api 数组。",
            "public_api 是本模块测试可以直接 import 的精确 Python 公开入口，每项写完整点路径；"
            "函数/可调用入口必须写出完整签名和返回类型，例如 %s(arg: str) -> dict，"
            "类只写点路径（如 pkg.models.Item）。"
            "这些签名会被冻结并同时约束实现与测试，参数名、默认值和返回类型不得省略或自行改动。"
            "返回类型必须与同一设计正文写明的返回对象一致；若正文写返回某个实体/模型，"
            "public_api 就写该模型的全限定名；若写返回 dict，正文与实现都必须返回可 JSON 化的 dict，"
            "不得出现声明返回 dict、正文却写返回某模型这类自相矛盾。"
            "必须列出所有测试会直接调用/导入的函数、类和 HTTP 分发入口；"
            "私有 helper、未实际实现的入口和 JavaScript 函数不得列入。" % api_example,
            "若模块通过 Python HTTP handler 对外提供接口，public_api 必须包含唯一的最终分发"
            "入口（如 handle_request）；测试不得猜测未声明的分发函数名。"
            "接口层（src/api/*.py）只能调用本设计 public_api 声明的服务函数，"
            "因此服务层若需要被接口层调用（包括查询、校验、响应拼装），必须在 public_api 中声明，"
            "禁止让接口层猜测或自造 handle_*_request 等内部入口，也禁止依赖未声明的返回结构。"
            "需要读写业务数据的 handler 必须提供可选的数据目录/根目录参数（如 data_dir 或 root）"
            "以及可选的时钟参数（如 now），让独立测试能注入临时数据和固定时间；"
            "若设计不允许测试直接调用 handler，design_notes 必须明确测试只能通过带 data_dir 的"
            "service 公开入口验证数据行为，不能让测试依赖工作区默认 data/ 或 monkeypatch.chdir。"
            "public_api 必须与 endpoints/entities、实现计划和验收条款一致；没有 Python 公开"
            "入口时写空数组。",
            "public_api 每一项的模块路径必须对应本模块实现计划中的 .py 文件"
            "（例如模块负责 src/m2/service.py 时，只能写 src.m2.service.xxx，"
            "不得写 src.m2.auth.xxx 这类不会创建的文件）；文件路径不存在则整个设计无效。",
            "每个 endpoint 必须含 id、method、path、success_status（数字或数字数组）、"
            "error_statuses（数字数组，无错误可留空数组）、request、response；"
            "成功/错误状态码必须来自下方冻结契约，不得自造。",
            "可额外提供 design_notes 数组；每条说明对应的 AC、模块导出/输入输出、"
            "状态变化和错误处理。纯前端模块不得设计服务端 API。",
            "设计说明、示例 JSON 和字段样例中的日期时间不得写死为会过期的具体日期"
            "（例如 2025-05-12）；需要示例时使用占位符或相对描述（如“相对当前日期的未来日期”），"
            "具体日期由实现/测试按当前时间生成。",
            "验收条款中已经明确的字段名、状态枚举值、错误码和状态码必须逐字沿用，"
            "不得在设计中改名或引入别名（例如验收写 classroomId 就不能改成 id/room，"
            "验收写 canceled 就不能写成 cancelled）；设计只能补充验收条款未指定的细节。",
            "固定数据文件和种子记录中的学号、姓名、教室编号、初始数组必须与验收条款/"
            "约束逐字一致，不得在示例、设计说明或后续测试中自行编造另一套示例值；"
            "需要举例时沿用验收里的固定种子，不能把 2025001 改成另一个学号。",
        ]
        if not has_task:
            system_lines.append(
                "本次节点没有绑定任务或模块，属于全局架构设计：public_api 必须为空数组 []，"
                "不要列出 src.app.*、src.m1.* 等实现入口；跨模块接口只在 endpoints、"
                "entities 和 design_notes 中说明，不要写入 public_api。")
        elif owned_py:
            system_lines.append(
                "本模块实现计划唯一允许的 Python 文件：%s；public_api 只能引用这些文件。"
                % "、".join(owned_py))
        system = "\n".join(system_lines)
        modules = spec.get("modules") or []
        api_lines = []
        api = ((context.get("contract") or {}).get("api_contract") or {})
        for route in (api.get("routes") or []):
            allowed = [str(item) for item in (route.get("allowed_methods") or [])]
            disallowed = [str(item) for item in (route.get("disallowed_methods") or [])]
            statuses = []
            for method, op in sorted((route.get("methods") or {}).items()):
                codes = [str(code) for code in (op.get("success_statuses") or [])]
                if codes:
                    statuses.append("%s→%s" % (method, "/".join(codes)))
                errors = [str(code) for code in (op.get("error_statuses") or [])]
                if errors:
                    statuses.append("%s错误→%s" % (method, "/".join(errors)))
            api_lines.append(
                "%s 允许：%s%s%s" % (
                    route.get("path"),
                    ",".join(allowed) or "（仅禁止/未确认）",
                    ("；禁止方法：" + ",".join(disallowed)) if disallowed else "",
                    ("；成功/错误状态：" + "，".join(statuses)) if statuses else "",
                ))
        unknown = api.get("unknown_path_statuses") or []
        unsupported = api.get("unsupported_method_statuses") or []
        validation = api.get("validation_error_statuses") or []
        if unknown or unsupported:
            api_lines.append("全局：未知路径 %s，已知路径未声明方法 %s"
                             % ("/".join(str(x) for x in unknown) or "未约定",
                                "/".join(str(x) for x in unsupported) or "未约定"))
        if validation:
            api_lines.append("全局：请求参数校验错误状态 %s（写方法或带路径参数的操作）"
                             % "/".join(str(x) for x in validation))
        for model in (api.get("models") or []):
            if not isinstance(model, dict):
                continue
            fields = [str(item) for item in (model.get("fields") or [])]
            if not fields:
                continue
            label = str(model.get("name") or "模型").strip()
            mode = str(model.get("mode") or "required")
            api_lines.append(
                "响应模型 %s %s {%s}" % (
                    label,
                    "的键集合必须恰为" if mode == "exact" else "必须包含字段",
                    ",".join(fields),
                ))
        storage = (context.get("contract") or {}).get("storage_contract") or {}
        for table in (storage.get("tables") or []):
            if isinstance(table, dict) and table.get("name"):
                api_lines.append("数据库表 %s 必须包含列 {%s}" % (
                    table.get("name"),
                    ",".join(str(item) for item in (table.get("columns") or [])),
                ))
        runtime = (contract.get("global") or {}).get("runtime") or {}
        integration = contract.get("integration") or {}
        runtime_parts = []
        if integration.get("entry") or runtime.get("entry"):
            runtime_parts.append("唯一入口 %s" % (integration.get("entry") or runtime.get("entry")))
        if integration.get("start_command") or runtime.get("start_command"):
            runtime_parts.append("启动命令 `%s`" % (integration.get("start_command")
                                                      or runtime.get("start_command")))
        if runtime.get("test_command"):
            runtime_parts.append("测试命令 `%s`" % runtime.get("test_command"))
        if integration.get("ready_probe"):
            runtime_parts.append("就绪探针 `%s`" % integration.get("ready_probe"))
        if integration.get("root_page"):
            runtime_parts.append("根页面 `%s`" % integration.get("root_page"))
        user = "\n".join([
            "原始需求：" + (context.get("requirement") or "（无）"),
            "规格名称：" + (spec.get("name") or ""),
            "规格摘要：" + (spec.get("summary") or ""),
            "模块：" + "；".join(
                "%s（%s）：%s" % (
                    item.get("name"),
                    item.get("priority") or "P1",
                    (item.get("goal") or "")[:120],
                )
                for item in modules[:8]
            ),
            "本次任务：" + (task.get("title") or node.get("name") or ""),
            "本模块实现计划文件（public_api 只能引用其中 .py）："
            + ("、".join(owned_py) if owned_py else "（本任务无模块实现文件）"),
            "做什么：" + (task.get("what") or ""),
            "怎么做：" + (task.get("how") or node.get("description") or ""),
            "验收条款：" + "；".join(
                str(item) for item in (task.get("acceptance") or []))[:16000],
            "运行与启动契约（唯一事实源，不得另造入口或启动命令）："
            + ("；".join(runtime_parts) if runtime_parts else "未约定"),
            "设计子步骤：" + "；".join(
                "%s：%s" % (item.get("title") or "", item.get("how") or "")
                for item in (task.get("steps") or [])[:8]),
            "上次设计被拒绝/返工原因（必须据此修正，不能重复同一冲突）：" + (
                str(node.get("rework_context") or "").strip()[:2000] or "无"),
            "API 契约（唯一事实源，设计不得与它冲突；exact 响应模型的键集合"
            "必须在 entities 中有一个字段集合完全一致的实体，required 模型"
            "只要求实体包含列出的必填字段；数据库表列也要由实体覆盖；"
            "每个 endpoint 的 error_statuses 必须完整列出该操作契约要求的"
            "错误状态码，且不得添加契约未列出的状态码）：" + (
                "；".join(api_lines) if api_lines else "本任务未解析到 API 契约"),
            "冻结契约全局规则（规格约束、跨模块会话/错误协议、固定种子数据要求；"
            "与任何模块自行设计的格式冲突时以此为准，禁止另造会话头、错误响应外壳"
            "或固定数据示例）：" + (
                contract_mod.prompt_summary(contract) if contract else "无"),
            "上游摘要：" + "；".join(
                "%s：%s" % (item.get("name"), (item.get("summary") or "")[:200])
                for item in upstream[:4]
            ),
        ])
        budget = max(8192, int(SETTINGS.data.get("max_tokens") or 4096))
        timeout = int(node.get("timeout") or context.get("timeout")
                      or SETTINGS.data.get("timeout") or 180)
        messages = [
            {"role": "system", "content": system},
            {"role": "user", "content": user},
        ]
        try:
            result = self.client.chat(
                messages, force_json=True, timeout=timeout,
                max_tokens=budget, ai_id=context.get("ai_id") or None,
            )
            if result.get("finish") == "length" and budget < 16384:
                budget = 16384
                messages.append({
                    "role": "user",
                    "content": "上次输出被截断。请压缩描述，但保留全部 endpoints/entities，只输出 JSON。",
                })
                result = self.client.chat(
                    messages, force_json=True, timeout=timeout,
                    max_tokens=budget, ai_id=context.get("ai_id") or None,
                )
            if result.get("finish") == "length":
                return AgentResult.failure(make_error(
                    "E-FORMAT", "design-v1 输出超过 %d token 上限" % budget))
            output = _parse_llm_output(result.get("content") or "", "design-v1")
        except ValueError as exc:
            return AgentResult.failure(make_error("E-FORMAT", str(exc)))
        except Exception as exc:
            return AgentResult.failure(make_error(
                getattr(exc, "code", "E-AGENT"), str(exc)))
        if not isinstance(output.get("endpoints"), list):
            return AgentResult.failure(make_error("E-FORMAT", "缺少 endpoints 数组"))
        if not isinstance(output.get("entities"), list):
            return AgentResult.failure(make_error("E-FORMAT", "缺少 entities 数组"))
        public_api = output.get("public_api")
        if public_api is None:
            public_api = []
        if not isinstance(public_api, list):
            return AgentResult.failure(make_error("E-FORMAT", "public_api 必须是数组"))
        output["public_api"] = [
            str(item).strip() for item in public_api if str(item).strip()
        ]
        if not has_task:
            # 全局架构节点没有自己的实现文件，不能声明跨模块 public_api；
            # 否则会拿空模块任务的 owned_paths 校验，导致永远 E-FORMAT。
            output["public_api"] = []
            output["artifact"] = "design-v1"
            return AgentResult.success(output)
        invalid_public_api = contract_mod.public_api_path_problems(
            output["public_api"], owned_paths)
        if invalid_public_api:
            return AgentResult.failure(make_error(
                "E-FORMAT",
                "public_api 引用了本模块不会创建的 Python 文件：%s"
                % "、".join(invalid_public_api[:8])))
        output["artifact"] = "design-v1"
        return AgentResult.success(output)


AGENTS = {"mock": MockAgent(), "llm": LLMAgent(), "design": DesignAgent()}


# --------------------------------------------------------------------------
# 运行中状态持久化：崩溃/重启后据此恢复，而不是盲目重跑
# --------------------------------------------------------------------------
class RunStateStore:
    """把当前活动运行（含节点状态与事件）原子落盘，供重启恢复。"""

    def __init__(self, path):
        self.lock = threading.RLock()
        self.path = path

    def save(self, payload):
        with self.lock:
            os.makedirs(os.path.dirname(self.path), exist_ok=True)
            # 固定的 .tmp 名在两个服务进程短暂重叠时会互相截断，最终可能把
            # run_state.json 变成全 0/半截文件。每次写使用唯一临时文件，完整
            # flush+fsync 后再原子替换；并保留上一份可解析快照作为灾备。
            token = "%s.%s" % (os.getpid(), threading.get_ident())
            tmp = self.path + ".%s.tmp" % token
            backup = self.path + ".bak"
            backup_tmp = backup + ".%s.tmp" % token
            try:
                with open(tmp, "w", encoding="utf-8") as f:
                    json.dump(payload, f, ensure_ascii=False)
                    f.flush()
                    os.fsync(f.fileno())
                if os.path.isfile(self.path):
                    try:
                        with open(self.path, encoding="utf-8") as current:
                            json.load(current)
                        shutil.copyfile(self.path, backup_tmp)
                        os.replace(backup_tmp, backup)
                    except Exception:
                        try:
                            os.remove(backup_tmp)
                        except OSError:
                            pass
                os.replace(tmp, self.path)
                self._prune_temp_files()
            finally:
                for stale in (tmp, backup_tmp):
                    try:
                        os.remove(stale)
                    except OSError:
                        pass

    def _temp_candidates(self):
        """列出本状态文件遗留的写入中间文件，最新的在前。"""
        folder = os.path.dirname(self.path) or "."
        base = os.path.basename(self.path) + "."
        found = []
        try:
            for name in os.listdir(folder):
                if not (name.startswith(base) and name.endswith(".tmp")):
                    continue
                if name.startswith(base + "bak."):
                    continue
                full = os.path.join(folder, name)
                try:
                    found.append((os.path.getmtime(full), full))
                except OSError:
                    continue
        except OSError:
            return []
        found.sort(reverse=True)
        return [item[1] for item in found]

    def _prune_temp_files(self, keep="", max_age=3600.0):
        """删除超过 max_age 秒的遗留中间文件；keep 指向正在恢复/刚被替换的文件。"""
        cutoff = time.time() - max_age
        for full in self._temp_candidates():
            if full == keep:
                continue
            try:
                if os.path.getmtime(full) >= cutoff:
                    continue
                os.remove(full)
            except OSError:
                pass

    def load(self):
        with self.lock:
            # 主文件正常时它就是已提交状态；主文件损坏/缺失时，先尝试最近的 .tmp，
            # 再退回 .bak。save() 先 fsync 临时文件再 os.replace，所以一个可解析的
            # .tmp 就是完整快照；之前 load() 完全忽略它们，导致崩溃后明明有最新数据
            # 却从旧 .bak 恢复。
            try:
                with open(self.path, encoding="utf-8") as f:
                    data = json.load(f)
                return data
            except Exception:
                pass
            for candidate in self._temp_candidates():
                try:
                    with open(candidate, encoding="utf-8") as f:
                        data = json.load(f)
                    if not isinstance(data, dict):
                        continue
                    # 把可解析的最新临时文件提升为主文件，后续 save 会继续维护 .bak。
                    try:
                        os.replace(candidate, self.path)
                    except OSError:
                        pass
                    return data
                except Exception:
                    continue
            try:
                with open(self.path + ".bak", encoding="utf-8") as f:
                    data = json.load(f)
                return data
            except Exception:
                pass
            return None

    def clear(self):
        with self.lock:
            for candidate in ([self.path, self.path + ".bak"]
                              + self._temp_candidates()):
                try:
                    os.remove(candidate)
                except OSError:
                    pass


# --------------------------------------------------------------------------
# 编排引擎
# --------------------------------------------------------------------------
_QA_AST_OK = (ast.Expression, ast.BoolOp, ast.Compare, ast.Name, ast.Constant,
              ast.And, ast.Or, ast.UnaryOp, ast.Not, ast.USub, ast.Load,
              ast.Gt, ast.GtE, ast.Lt, ast.LtE, ast.Eq, ast.NotEq,
              ast.BinOp, ast.Add, ast.Sub, ast.Mult, ast.Div, ast.Mod)


def _eval_qa_expression(expression, score):
    """按节点声明的表达式（如 qa_score >= 90）判定，而不是写死 80。

    只允许 qa_score、数字、比较/布尔/四则运算；解析失败或出现其它名字时
    退回默认阈值 80，避免表达式写错时把整条流程卡死。
    """
    text = str(expression or "").strip()
    if not text:
        return score >= 80
    try:
        tree = ast.parse(text, mode="eval")
    except SyntaxError:
        return score >= 80
    for node in ast.walk(tree):
        if not isinstance(node, _QA_AST_OK):
            return score >= 80
        if isinstance(node, ast.Name) and node.id != "qa_score":
            return score >= 80
    try:
        return bool(eval(compile(tree, "<qa_score>", "eval"),
                         {"__builtins__": {}}, {"qa_score": score}))
    except Exception:
        return score >= 80


class Engine:
    def __init__(self):
        self.lock = threading.RLock()
        self.cond = threading.Condition(self.lock)
        self.version = 0
        self.run = None
        self._thread = None
        self._stop = threading.Event()
        self._last_persist = 0.0
        # Agent 执行在独立线程池里进行：网络调用（LLM）不能占着引擎锁，
        # 否则一次慢请求就会把 /api/state、SSE 和编辑接口全部堵死。
        # 工作线程只把结果丢进队列，状态迁移仍然全部发生在调度线程内。
        self._pool = concurrent.futures.ThreadPoolExecutor(
            max_workers=8, thread_name_prefix="agent")
        self._results = queue.Queue()
        self._log_q = queue.Queue()          # 工作线程的执行日志，调度线程统一落盘
        self._exec_seq = 0
        # 运行配置在重启后保留（start/reset 不应丢配置）
        self.cfg = {"speed": 1.0, "demo": True, "qa_mode": "auto",
                    "agent": ("llm" if SETTINGS.public()["active"] else "mock")
                    if LOCAL_CODE_EXECUTION_ENABLED else "mock"}
        self.state_store = RunStateStore(RUN_STATE_PATH)
        # 每个子步骤上一次产出的哈希：用来识别“重试拿到逐字相同的答案”
        self._step_digests = {}
        # 当前运行所绑定的定义（运行时冻结，避免运行中编辑影响执行）
        # 重启后优先恢复已保存的草稿，否则画布会退回内置模板、与工作流库里的
        # 当前草稿不一致（项目契约确认等节点会凭空消失）。
        self.wf = _clone(WORKFLOW)
        try:
            wid = STORE.default_id()
            stored = STORE.get(wid) if wid else None
            draft_def = (stored or {}).get("draft", {}).get("definition")
            if isinstance(draft_def, dict) and draft_def.get("nodes"):
                self.wf = _clone(draft_def)
        except Exception:
            pass
        with self.lock:
            if not self._recover():
                self._new_run()

    # ---------------- 持久化与重启恢复 ----------------
    def persist(self):
        """把当前活动运行整体落盘（原子替换），供崩溃/重启后恢复。"""
        try:
            with self.lock:
                self.state_store.save({
                    "saved_at": time.time(),
                    "version": self.version,
                    "cfg": dict(self.cfg),
                    "wf": _clone(self.wf),
                    "run": _clone(self.run),
                })
        except Exception:
            pass

    @staticmethod
    def _workspace_rebase_pattern(old_ws):
        """匹配旧工作区根路径，兼容正反斜杠、大小写差异，并避免误伤同前缀的其它目录。"""
        parts = [re.escape(part) for part in re.split(r"[\\/]+", old_ws) if part]
        if not parts:
            return None
        return re.compile(r"[\\/]+".join(parts) + r"(?![A-Za-z0-9._-])",
                          re.IGNORECASE)

    def _rebase_workspace_refs(self, value, pattern, new_ws):
        """把运行记录里所有指向旧工作区的绝对路径替换成当前项目下的工作区路径。"""
        if isinstance(value, str):
            return pattern.sub(lambda _match: new_ws, value)
        if isinstance(value, list):
            for index, item in enumerate(value):
                value[index] = self._rebase_workspace_refs(item, pattern, new_ws)
        elif isinstance(value, dict):
            for key, item in value.items():
                value[key] = self._rebase_workspace_refs(item, pattern, new_ws)
        return value

    def _normalize_run(self, run):
        run.setdefault("run_id", "RUN-recovered")
        run.setdefault("workflow_id", self.wf.get("workflow_id"))
        run.setdefault("workflow_name", self.wf.get("name"))
        run.setdefault("workflow_version", self.wf.get("version"))
        run.setdefault("requirement", self.wf.get("requirement", ""))
        run.setdefault("tasks", self.wf.get("tasks") or [])
        run.setdefault("spec_id", self.wf.get("spec_id"))
        run.setdefault("spec_revision", self.wf.get("spec_revision"))
        run.setdefault("spec_hash", self.wf.get("spec_hash"))
        run.setdefault("status", "IDLE")
        run.setdefault("nodes", {})
        run.setdefault("edges", [])
        run.setdefault("events", [])
        run.setdefault("seq", 0)
        run.setdefault("elapsed", 0.0)
        run.setdefault("started_at", None)
        run.setdefault("finished_at", None)
        run.setdefault("speed", self.cfg["speed"])
        run.setdefault("demo", self.cfg["demo"])
        run.setdefault("qa_mode", self.cfg["qa_mode"])
        run.setdefault("fail_mode", "off")
        run.setdefault("concurrency", 3)
        run.setdefault("stats", {"dispatched": 0, "retries": 0, "skipped": 0, "human_waits": 0})
        run["stats"].setdefault("approval_returns", 0)
        run["stats"].setdefault("rollbacks", 0)
        run.setdefault("approval_history", [])
        run.setdefault("review_policy", "off")
        run.setdefault("ai_review_policy", "auto")
        run.setdefault("demo_node", None)
        run.setdefault("agent", self.cfg.get("agent", "mock"))
        run.setdefault("mode", "llm" if SETTINGS.public()["active"] else "mock")
        # 服务重启后旧 run 里的 mode 可能还是上一次未启用本机执行时的 mock。
        # 当前进程已显式启用本机执行且配置了可用模型时，恢复的运行应真实执行，
        # 否则评审/状态仍按 mock 处理，表现为“重启了还是没用”。
        if LOCAL_CODE_EXECUTION_ENABLED and SETTINGS.public().get("any_active"):
            run["mode"] = "llm"
            if str(run.get("agent") or "").lower() == "mock":
                run["agent"] = "llm"
        run.setdefault("workspace", "")
        # 迁移到别的目录/机器后，旧绝对路径会失效：恢复时统一重定位到当前项目的
        # data/workspaces/<run_id>，工作区随项目目录一起走，不依赖旧机器路径。
        run_id = str(run.get("run_id") or "")
        old_ws = str(run.get("workspace") or "")
        if _valid_run_id(run_id):
            new_ws = os.path.join(WORKSPACES_DIR, run_id)
            if old_ws and old_ws != new_ws:
                pattern = self._workspace_rebase_pattern(old_ws)
                if pattern is not None:
                    self._rebase_workspace_refs(run, pattern, new_ws)
            run["workspace"] = new_ws
        run.setdefault("artifacts", [])
        run.setdefault("recovered", False)
        run.setdefault("recovered", False)
        for node in run["nodes"].values():
            node.setdefault("duration", 0.0)
            node.setdefault("duration_base", float(node.get("duration") or 0.0))
            node.setdefault("phase_started_at", None)
        run["_archived"] = False
        return run

    def _recover(self):
        """启动时尝试恢复上一次未结束的运行。

        原则：已到达终态（SUCCESS/SKIPPED/FAILED/CANCELLED）的节点保持原样；
        崩溃时仍在 RUNNING（在途、结果未知）的节点进入 UNCERTAIN 待核对状态，
        **不盲目重复执行**，等待人工确认/重试/跳过。
        """
        data = self.state_store.load()
        if not data:
            return False
        wf = data.get("wf")
        run = data.get("run")
        if not isinstance(wf, dict) or not isinstance(run, dict):
            return False
        status = run.get("status")
        if status in ("IDLE", "SUCCESS", "FAILED", "CANCELLED", None):
            return False
        self.wf = wf
        self.run = self._normalize_run(run)
        self.cfg.update(data.get("cfg") or {})
        self.version = int(data.get("version") or self.run.get("seq") or 0)
        self._ensure_contract()

        uncertain = []
        for n in self.run["nodes"].values():
            n.setdefault("rollback_count", 0)
            n.setdefault("rollback_history", [])
            if n.get("status") == "RUNNING":
                if n.get("attempts"):
                    n["attempts"][-1]["result"] = "unknown"
                    n["attempts"][-1]["error_code"] = "E-INTERRUPT"
                n["status"] = "UNCERTAIN"
                n["message"] = "进程中断，执行结果未知，需人工核对（不自动重复执行）"
                n["remaining"] = 0.0
                uncertain.append(n["id"])
            # 异步执行标记在进程重启后一律作废（没有工作线程可能再回结果）
            n["executing"] = False
            n.pop("exec_token", None)
            n.pop("exec_started", None)
        self.run["recovered"] = True
        # 崩溃时流程正卡在人工审批上：没有"结果未知"的节点，就保持原来的等待态，
        # 不应该把一次正常的审批等待变成需要额外 resume 的"待核对"。
        if uncertain:
            self.run["status"] = "RECONCILING"
        else:
            # 等待态按节点现状重算：有测试/实现待审时显示 WAITING_REVIEW，
            # 避免恢复后 run 仍显示 WAITING_HUMAN 而实际在等审核。
            nodes = list(self.run["nodes"].values())
            if any(x.get("status") == "WAITING_REVIEW" for x in nodes):
                self.run["status"] = "WAITING_REVIEW"
            elif any(x.get("status") == "WAITING_HUMAN" for x in nodes):
                self.run["status"] = "WAITING_HUMAN"
            else:
                self.run["status"] = "RECONCILING"
        if uncertain:
            for nid in uncertain:
                self._emit("node.uncertain", nid, "进程中断，节点执行结果待核对")
            self._emit("run.recovered", None,
                       "检测到未完成运行，已恢复到核对状态（%d 个节点待核对）" % len(uncertain))
        elif status in ("WAITING_HUMAN", "WAITING_REVIEW"):
            self._emit("run.recovered", None, "检测到等待人工处理的运行，已保持等待态")
        else:
            self._emit("run.recovered", None, "检测到未完成运行，已恢复到核对状态")
        self.persist()
        return True

    def _spawn_loop(self):
        self._stop.set()          # 旧线程在下一轮循环自行退出
        ev = threading.Event()
        self._stop = ev
        self._thread = threading.Thread(target=self._loop, args=(ev,), daemon=True)
        self._thread.start()

    # ---------------- 运行生命周期 ----------------
    def _new_run(self):
        wf = self.wf
        tasks_by_id = {str(t.get("id")): t for t in (wf.get("tasks") or [])
                       if isinstance(t, dict)}
        nodes = {}
        for n in wf["nodes"]:
            task = tasks_by_id.get(str(n.get("task_id") or "")) or {}
            nodes[n["id"]] = dict(
                n, status="PENDING", retry_count=0, attempts=[], gate={}, output=None,
                logs=[], duration=0.0, duration_base=0.0, phase_started_at=None,
                remaining=0.0, started_at=None, finished_at=None,
                branch_taken=None, message="等待前置依赖", return_count=0,
                approval_history=[], rollback_count=0,
                rollback_history=[],
                test_frozen=bool(task.get("test_frozen")),
                testgen_only=bool(task.get("testgen_only")))
        for n in nodes.values():
            n.setdefault("max_retries", 2)
            if n.get("kind") == "verification":
                # 冻结测试任务直接进入执行；测试生成任务进入生成阶段。
                n["test_phase"] = ("approved" if n.get("test_frozen")
                                   and not n.get("testgen_only") else "generate")
                n["test_review"] = (
                    {"status": "approved", "comment": "测试已按规格冻结，无需人工审查", "at": None}
                    if n["test_phase"] == "approved" else
                    {"status": "pending", "comment": "", "at": None})
                n["test_timeout"] = int(n.get("test_timeout") or 60)
                n["max_rollbacks"] = int(
                    3 if n.get("max_rollbacks") is None else n["max_rollbacks"])
                n["rollback_count"] = 0
                n["rollback_budget_floor"] = 0
                n["test_stage"] = ""
                n["test_files"] = []
                n["test_report"] = None
                n["test_report_path"] = ""
                n["uncovered_acceptance"] = []
                n["rework_context"] = ""
                n["rework_history"] = []
        self.run = {
            "run_id": "RUN-" + time.strftime("%Y%m%d") + "-" + uuid.uuid4().hex[:4].upper(),
            "workflow_id": wf.get("workflow_id"),
            "workflow_name": wf.get("name"),
            "workflow_version": wf.get("version"),
            "requirement": wf.get("requirement", ""),
            "tasks": _clone(wf.get("tasks") or []),
            "spec_id": wf.get("spec_id"),
            "spec_revision": wf.get("spec_revision"),
            "spec_hash": wf.get("spec_hash"),
            "definition": _clone(wf),
            "status": "IDLE",
            "nodes": nodes,
            "edges": [dict(e, active=True) for e in wf["edges"]],
            "events": [],
            "seq": 0,
            "elapsed": 0.0,
            "started_at": None,
            "finished_at": None,
            "speed": self.cfg["speed"],
            "demo": self.cfg["demo"],
            "qa_mode": self.cfg["qa_mode"],
            "fail_mode": "off",          # 编译/超时/测试失败注入，默认关闭
            "concurrency": int(wf.get("concurrency_limit", 3) or 3),
            "stats": {"dispatched": 0, "retries": 0, "skipped": 0, "human_waits": 0,
                      "approval_returns": 0, "rollbacks": 0},
            "approval_history": [],
            # 逐功能审核：off 不审 / risk 只审高风险 / per_feature 每个实现节点都审
            "review_policy": "off",
            # 评审节点是否接 AI 评审：auto 跟随模型配置 / on 强制（没模型则仅静态检查）/ off
            "ai_review_policy": "auto",
            "review_history": [],
            "agent": self.cfg.get("agent", "mock") if LOCAL_CODE_EXECUTION_ENABLED else "mock",
            "mode": ("llm" if SETTINGS.public()["active"] else "mock")
            if LOCAL_CODE_EXECUTION_ENABLED else "mock",
            "workspace": "",
            "contract": None,
            "contract_errors": [],
            # API 契约自相矛盾时，即使处于 soft 模式也拒绝启动。
            "contract_blocking_errors": [],
            "artifacts": [],
            "recovered": False,
        }
        # 演示模式下"首个 Coder 节点首次失败"的落点（生成的工作流也适用）
        demo_node = None
        for n in wf["nodes"]:
            if n.get("type") == "agent" and n.get("role") == "coder":
                demo_node = n["id"]
                break
        if demo_node is None:
            for n in wf["nodes"]:
                if n.get("type") == "agent":
                    demo_node = n["id"]
                    break
        self.run["demo_node"] = demo_node
        self.run["_archived"] = False
        self.version += 1
        self.cond.notify_all()

    def _ensure_contract(self):
        """旧运行或服务重启恢复时，如缺少契约则补生成并落盘。"""
        if CONTRACT_MODE == "off":
            return
        if self.run.get("contract") or not (self.wf.get("tasks") or []):
            return
        self._prepare_contract()
        if self.run.get("contract") and self.run.get("workspace"):
            try:
                contract_mod.write_contract(
                    self.run["workspace"], self.run["contract"])
            except OSError:
                pass

    def _prepare_contract(self):
        """把工作流定义转换为项目级规范契约，供后续门禁统一使用。"""
        tasks = self.wf.get("tasks") or []
        if CONTRACT_MODE == "off" or not tasks:
            self.run["contract"] = None
            self.run["contract_errors"] = []
            self.run["contract_blocking_errors"] = []
            return
        try:
            frozen = self.wf.get("project_contract")
            if isinstance(frozen, dict):
                data = frozen
                errors = []
                declared = str(frozen.get("contract_hash") or "")
                actual = contract_mod.contract_fingerprint(frozen)
                if declared and declared != actual:
                    errors.append("已冻结契约的内容与 contract_hash 不一致")
            else:
                data = contract_mod.generate_contract(self.wf, freeze=True)
                errors = []
            errors.extend(contract_mod.validate_contract(data, self.wf))
            api_errors = contract_mod.api_contract_errors(data)
        except Exception as exc:
            data = None
            errors = ["契约生成异常：%s" % exc]
            api_errors = []
        if errors:
            self.run["contract"] = None
            self.run["contract_errors"] = errors
            self.run["contract_blocking_errors"] = api_errors
            self._emit("contract.invalid", None,
                       "契约校验未通过，回退旧规则：" + "；".join(errors[:3]))
            return
        self.run["contract"] = data
        self.run["contract_errors"] = []
        self.run["contract_blocking_errors"] = api_errors
        if api_errors:
            self._emit("contract.invalid", None,
                       "API 契约存在冲突/无效项：" + "；".join(api_errors[:3]))
        else:
            self._emit("contract.ready", None,
                       "项目契约已生成：%d 个任务 / %d 条验收"
                       % (len(data.get("tasks") or []),
                          len(data.get("acceptance") or [])))

    def reset(self):
        with self.lock:
            self._stop.set()
            old_run_id = (self.run or {}).get("run_id")
            if old_run_id:
                _prefetch_cancel(old_run_id)
            self._new_run()
            self.state_store.clear()
            self.cond.notify_all()
            return True, "ok"

    def load(self, definition):
        """草稿被重建后同步运行时快照。

        没有这一步时会出现"画布是新图、右栏是旧图"的错位：画布画的是草稿，
        而 /api/state 仍然返回上一次发布的定义，点节点详情会看到别的节点。
        """
        with self.lock:
            if self.run["status"] in ("RUNNING", "PAUSED", "WAITING_HUMAN",
                                      "WAITING_REVIEW", "RECONCILING"):
                return False, "运行进行中，暂不能切换定义"
            self.wf = _clone(definition)
            annotate_parts(self.wf.get("nodes") or [])
            self._new_run()
            self._emit("workflow.loaded", None,
                       "已载入新草稿 · " + str(self.wf.get("name")))
            self.persist()
            self.cond.notify_all()
            return True, "ok"

    def start(self, definition=None, review_policy=None, ai_review_policy=None):
        with self.lock:
            if self.run["status"] in ("RUNNING", "PAUSED", "WAITING_HUMAN",
                                      "WAITING_REVIEW", "RECONCILING"):
                return False, "运行已在进行中（如需放弃当前运行请先重置）"
            if definition is not None:
                self.wf = _clone(definition)     # 运行时冻结版本
                annotate_parts(self.wf.get("nodes") or [])
            old_run_id = (self.run or {}).get("run_id")
            if old_run_id:
                _prefetch_cancel(old_run_id)     # 上一次运行的后台预生成不再需要
            self._new_run()
            if review_policy is not None:
                self.run["review_policy"] = str(review_policy or "off")
            if ai_review_policy is not None:
                self.run["ai_review_policy"] = str(ai_review_policy or "auto")
            self._prepare_contract()
            blocking = self.run.get("contract_blocking_errors") or []
            if blocking:
                message = ("API 契约存在冲突/无效项，即使 soft 模式也拒绝启动：" +
                           "；".join(blocking[:6]))
                self._emit("run.rejected", None, message)
                self.run["status"] = "IDLE"
                self.persist()
                return False, message
            if self.run.get("contract_errors"):
                if CONTRACT_MODE == "strict":
                    message = ("项目契约校验未通过，拒绝启动：" +
                               "；".join(self.run["contract_errors"][:6]))
                    self._emit("run.rejected", None, message)
                    self.run["status"] = "IDLE"
                    self.persist()
                    return False, message
                # 宽松模式：契约只记录，不因契约校验失败阻断完成流程。
                self._emit("contract.warning", None,
                           "契约校验未通过，宽松模式下继续运行：" +
                           "；".join(self.run["contract_errors"][:3]))
            self.run["status"] = "RUNNING"
            self.run["mode"] = ("llm" if SETTINGS.public()["active"] else "mock")
            if not LOCAL_CODE_EXECUTION_ENABLED:
                self.run["mode"] = "mock"
                self.run["agent"] = "mock"
            if LOCAL_CODE_EXECUTION_ENABLED and self.run["mode"] == "llm":
                self._prepare_workspace()
            elif not self.run.get("workspace"):
                # 模拟模式也建工作区：审核要看真实文件，不能等到真实执行才有
                self._prepare_workspace()
            self.run["started_at"] = time.time()
            self._emit("run.started", None, "运行已启动 · 工作流版本 " + str(self.wf.get("version")))
            if self.run["mode"] == "llm":
                self._emit("run.mode", None, "真实模型模式：%s / %s"
                           % (SETTINGS.data.get("provider"), SETTINGS.data.get("model")))
            self._spawn_loop()
            self.persist()
            self.cond.notify_all()
            return True, "ok"

    def _maybe_prefetch(self):
        """代码改由节点执行时生成并落盘，这里不再做后台预生成。"""
        return None

    def _prefetch_snapshot(self):
        return _prefetch_status(self.run.get("run_id") or "")

    def _prepare_workspace(self):
        """每次运行一个隔离工作区：真实模型在这里落盘代码、跑测试。"""
        run_id = self.run.get("run_id") or "RUN"
        path = os.path.join(WORKSPACES_DIR, run_id)
        try:
            os.makedirs(path, exist_ok=True)
            self.run["workspace"] = path
            if self.run.get("contract"):
                try:
                    contract_mod.write_contract(path, self.run["contract"])
                except OSError as exc:
                    self._emit("contract.warning", None,
                               "契约文件写入失败：%s" % exc)
        except OSError as exc:
            self.run["workspace"] = ""
            self.run["mode"] = "mock"
            self._emit("run.warning", None, "工作区创建失败，退回模拟模式：%s" % exc)

    def pause(self):
        with self.lock:
            if self.run["status"] != "RUNNING":
                return False, "当前状态不可暂停"
            self.run["status"] = "PAUSED"
            self._emit("run.paused", None, "人工暂停：停止派发新任务，在途任务继续收敛")
            self.persist()
            self.cond.notify_all()
            return True, "ok"

    def resume(self):
        with self.lock:
            status = self.run["status"]
            if status in ("PAUSED", "WAITING_HUMAN", "WAITING_REVIEW", "RECONCILING"):
                self._ensure_contract()
            if status == "RECONCILING":
                uncertain = [n["id"] for n in self.run["nodes"].values()
                             if n["status"] == "UNCERTAIN"]
                if uncertain:
                    return False, ("仍有 %d 个节点待核对（%s），请先确认/重试/跳过"
                                   % (len(uncertain), "、".join(uncertain)))
                self.run["status"] = "RUNNING"
                self._emit("run.resumed", None, "恢复运行：已完成核对，继续调度")
                self._spawn_loop()
                self.persist()
                self.cond.notify_all()
                return True, "ok"
            if status in ("WAITING_HUMAN", "WAITING_REVIEW"):
                pending = [n for n in self.run["nodes"].values()
                           if n.get("status") == "WAITING_REVIEW"]
                if pending:
                    return False, ("还有 %d 个功能待审核（%s），请先在「待审」里通过或退回"
                                   % (len(pending), "、".join(
                                       str(n.get("name") or n["id"]) for n in pending[:3])))
                self.run["status"] = "RUNNING"
                self._emit("run.resumed", None, "恢复运行：人工处理完毕，继续调度")
                self._spawn_loop()
                self.persist()
                self.cond.notify_all()
                return True, "ok"
            if status != "PAUSED":
                return False, "当前状态不可恢复"
            self.run["status"] = "RUNNING"
            self._emit("run.resumed", None, "运行已恢复")
            self.persist()
            self.cond.notify_all()
            return True, "ok"

    def cancel(self):
        with self.lock:
            if self.run["status"] in ("IDLE", "SUCCESS", "FAILED", "CANCELLED"):
                return False, "当前状态不可取消"
            for nid, n in self.run["nodes"].items():
                # 取消时清掉异步执行标记，迟到结果会被 token 校验丢弃
                n["executing"] = False
                n.pop("exec_token", None)
                n.pop("exec_started", None)
                if n["status"] not in TERMINAL and n["status"] not in (
                        "WAITING_HUMAN", "WAITING_REVIEW"):
                    self._set_status(n, "CANCELLED", "运行被取消")
            self.run["status"] = "CANCELLED"
            self.run["finished_at"] = time.time()
            self._emit("run.cancelled", None, "运行已取消，未开始节点不再派发")
            self._stop.set()
            self.cond.notify_all()
            self._archive()
            return True, "ok"

    # ---------------- 配置与演示注入 ----------------
    def configure(self, speed=None, demo=None, qa_mode=None, fail_mode=None, agent=None):
        with self.lock:
            if agent is not None:
                if agent not in AGENTS:
                    return False, "未知执行器：%s（可用：%s）" % (agent, "、".join(AGENTS))
                self.cfg["agent"] = agent
                self.run["agent"] = agent
                self._emit("agent.switched", None, "执行器切换为 " + agent)
            if speed is not None:
                self.cfg["speed"] = max(0.25, min(8.0, float(speed)))
                self.run["speed"] = self.cfg["speed"]
            if demo is not None:
                self.cfg["demo"] = bool(demo)
                self.run["demo"] = self.cfg["demo"]
            if qa_mode in ("auto", "pass", "fail"):
                self.cfg["qa_mode"] = qa_mode
                self.run["qa_mode"] = qa_mode
            if fail_mode in ("off", "single", "persistent", "timeout", "timeout_persistent",
                             "test", "test_persistent"):
                self.run["fail_mode"] = fail_mode
                if fail_mode != "off":
                    label = {
                        "single": "单次编译失败", "persistent": "持续编译失败",
                        "timeout": "单次超时", "timeout_persistent": "持续超时",
                        "test": "单次测试失败", "test_persistent": "持续测试失败",
                    }.get(fail_mode, fail_mode)
                    self._emit("demo.inject", None, "已开启故障注入（%s）" % label)
            self.persist()
            self.cond.notify_all()
            return True, "ok"

    def inject_failure(self):
        with self.lock:
            self.run["fail_mode"] = "persistent"
            self._emit("demo.inject", None, "已开启持续故障注入：Coder 节点的编译门将持续失败")
            self.persist()
            self.cond.notify_all()
            return True, "ok"

    # ---------------- 人工操作 ----------------
    def approve(self, node_id, decision, comment=""):
        with self.lock:
            n = self.run["nodes"].get(node_id)
            if not n or n["status"] != "WAITING_HUMAN":
                return False, "该节点不在待审批状态"
            if n.get("type") != "approval":
                return False, "该节点不是审核节点"
            if decision not in ("approve", "reject"):
                return False, "未知审核操作：%s" % decision

            if decision == "reject" and n.get("contract_gate"):
                self._terminate_contract_confirmation(n, comment)
                self.persist()
                self.cond.notify_all()
                return True, "ok"

            target = str(n.get("return_to") or "").strip()
            target_node = self.run["nodes"].get(target) if target else None
            if decision == "reject" and target:
                if not target_node:
                    return False, "退回目标节点不存在：%s" % target
                if target == node_id:
                    return False, "审核节点不能退回自身"

            history_entry = {
                "node_id": node_id, "node_name": n.get("name"),
                "decision": "APPROVED" if decision == "approve" else "REJECTED",
                "comment": comment,
                "approver": "值班工程师 · 张工",
                "at": round(self.run["elapsed"], 2),
            }
            if decision == "approve":
                n["gate"]["human"] = "pass"
                n["output"] = {"decision": "APPROVED", "approver": "值班工程师 · 张工",
                               "comment": comment or "审核通过",
                               "signed_at": round(self.run["elapsed"], 2)}
                self.run.setdefault("approval_history", []).append(history_entry)
                n.setdefault("approval_history", []).append(dict(history_entry))
                n["logs"].append("✓ 审核通过，签署人：张工")
                n["return_count"] = 0          # 通过后重新计数：连续退回的上限只统计一次未过审的循环
                self._set_status(n, "SUCCESS", "审核通过")
                self.run["status"] = "RUNNING"
                self._emit("approval.resolved", node_id,
                           "%s：审核通过，流程继续" % (n.get("name") or node_id))
                self._ensure_loop()
            else:
                n["gate"]["human"] = "fail"
                if target:
                    history_entry["return_to"] = target
                    history_entry["return_to_name"] = target_node.get("name")
                    n["return_count"] = int(n.get("return_count") or 0) + 1
                    rounds = n["return_count"]
                    note = (comment or "退回修改").strip()[:500]
                    n["logs"].append("↩ 审核退回：%s；目标 %s %s（第 %d 轮）"
                                     % (note, target,
                                        target_node.get("name") or "", rounds))
                    # 退回意见挂到目标节点：重跑时进上下文与提示词，产物里能看到修订痕迹
                    target_node["rework"] = {"note": note, "round": rounds,
                                             "from": node_id,
                                             "from_name": n.get("name"),
                                             "at": round(self.run["elapsed"], 2)}
                    self.run.setdefault("stats", {}).setdefault("approval_returns", 0)
                    self.run["stats"]["approval_returns"] += 1
                    self.run.setdefault("approval_history", []).append(history_entry)
                    n.setdefault("approval_history", []).append(dict(history_entry))
                    if rounds >= MAX_APPROVAL_RETURNS:
                        # 同一审核连续退回达到上限：结束本次运行，避免无限循环
                        self._terminate_by_returns(n, rounds, note)
                        self.persist()
                        self.cond.notify_all()
                        return True, "ok"
                    reset_ids = self._descendants(target)
                    self._reset_after_return(reset_ids, target, node_id, note)
                    self.run["status"] = "RUNNING"
                    self._emit("approval.returned", node_id,
                               "%s：退回修改（带意见重跑），回到 %s %s（第 %d 轮）"
                               % (n.get("name") or node_id, target,
                                  target_node.get("name") or "", rounds))
                    self._ensure_loop()
                else:
                    n["message"] = "审核退回，当前节点保持等待"
                    n["output"] = {"decision": "REJECTED", "approver": "值班工程师 · 张工",
                                   "comment": comment or "退回修改",
                                   "signed_at": round(self.run["elapsed"], 2)}
                    n["logs"].append("✗ 审核退回：" + (comment or "退回修改"))
                    self.run.setdefault("approval_history", []).append(history_entry)
                    n.setdefault("approval_history", []).append(dict(history_entry))
                    self._emit("approval.resolved", node_id,
                               "%s：审核退回，等待人工处理"
                               % (n.get("name") or node_id))
            self.persist()
            self.cond.notify_all()
            return True, "ok"

    def _terminate_contract_confirmation(self, n, comment=""):
        """项目契约确认门被拒绝：终止本次运行，下游必须等修改后重新规划。"""
        note = (comment or "项目契约未确认").strip()[:500]
        reason = "项目契约未确认：%s；请调整规格或契约后重新规划再运行" % note
        n["gate"]["human"] = "fail"
        n["output"] = {"decision": "REJECTED", "approver": "值班工程师 · 张工",
                       "comment": note, "signed_at": round(self.run["elapsed"], 2)}
        n["message"] = reason
        n["attempts"][-1]["result"] = "failed"
        n["attempts"][-1]["error_code"] = "E-CONTRACT-CONFIRM"
        n["logs"].append("✗ " + reason)
        entry = {
            "node_id": n["id"], "node_name": n.get("name"),
            "decision": "REJECTED", "comment": note,
            "approver": "值班工程师 · 张工", "at": round(self.run["elapsed"], 2),
        }
        self.run.setdefault("approval_history", []).append(entry)
        n.setdefault("approval_history", []).append(dict(entry))
        self._set_status(n, "FAILED", reason)
        for other in self.run["nodes"].values():
            if other["id"] == n["id"]:
                continue
            other["executing"] = False
            other.pop("exec_token", None)
            other.pop("exec_started", None)
            if other["status"] not in ("SUCCESS", "SKIPPED", "FAILED", "CANCELLED"):
                self._set_status(other, "CANCELLED", "项目契约未确认，流程终止")
        for e in self.run["edges"]:
            if e["source"] == n["id"]:
                e["active"] = False
        self.run["status"] = "FAILED"
        self.run["finished_at"] = time.time()
        self.run["failure_reason"] = reason + "，流程已终止"
        self._emit("approval.terminated", n["id"], reason)
        self._emit("run.finished", None, "运行失败结束：%s" % reason)
        self._archive()

    def _terminate_by_gate(self, n, score, expression):
        """质量门判定 FALSE：硬门终止本次运行。

        以前 false 分支会继续走"修复/整改"，流程最终还能成功，看起来像
        "72 分也通过了"。现在不通过就是失败：节点记 FAILED，未完成节点
        取消，运行归档为 FAILED，并写清评分与阈值。
        """
        reason = "质量门「%s」未通过：评分 %d 未满足阈值表达式 %s" % (
            n.get("name") or n["id"], score, expression)
        n["message"] = reason
        n["gate"] = {"review": "fail"}
        n["attempts"][-1]["result"] = "failed"
        n["attempts"][-1]["error_code"] = "E-REVIEW"
        n["logs"].append("✗ %s，流程终止" % reason)
        self._set_status(n, "FAILED", reason)
        for other in self.run["nodes"].values():
            if other["id"] == n["id"]:
                continue
            # 在途执行结果靠 token 失效丢弃，避免终止后又被写回
            other["executing"] = False
            other.pop("exec_token", None)
            other.pop("exec_started", None)
            if other["status"] not in ("SUCCESS", "SKIPPED", "FAILED", "CANCELLED"):
                self._set_status(other, "CANCELLED", "质量门未通过，流程终止")
        for e in self.run["edges"]:
            if e["source"] == n["id"]:
                e["active"] = False
        self.run["status"] = "FAILED"
        self.run["finished_at"] = time.time()
        self.run["failure_reason"] = reason + "，流程已终止"
        self._emit("gate.terminated", n["id"], reason + "，流程终止")
        self._emit("run.finished", None, "运行失败结束：%s" % reason)
        self._archive()

    def _terminate_by_returns(self, n, rounds, note):
        """同一审核连续退回达到上限：把本次运行收尾成失败，避免无限循环。"""
        n["gate"]["human"] = "fail"
        n["output"] = {"decision": "REJECTED", "approver": "值班工程师 · 张工",
                       "comment": note, "return_count": rounds,
                       "signed_at": round(self.run["elapsed"], 2)}
        n["logs"].append("✗ 连续退回 %d 次，流程终止（最后意见：%s）" % (rounds, note))
        self._set_status(n, "SUCCESS", "审核退回超过 %d 次，流程终止" % MAX_APPROVAL_RETURNS)
        for other in self.run["nodes"].values():
            if other["id"] == n["id"]:
                continue
            # 清掉异步执行标记：在途结果会因 token 失效被丢弃
            other["executing"] = False
            other.pop("exec_token", None)
            other.pop("exec_started", None)
            if other["status"] not in ("SUCCESS", "SKIPPED", "FAILED", "CANCELLED"):
                self._set_status(other, "CANCELLED",
                                 "审核连续退回 %d 次，流程终止" % rounds)
        self.run["status"] = "FAILED"
        self.run["finished_at"] = time.time()
        self.run["failure_reason"] = ("审核「%s」连续退回 %d 次，流程已终止"
                                      % (n.get("name") or n["id"], rounds))
        self._emit("approval.terminated", n["id"],
                   "连续退回 %d 次，流程终止（最后意见：%s）" % (rounds, note))
        self._emit("run.finished", None,
                   "运行失败结束：审核连续退回 %d 次" % rounds)
        self._archive()

    def review_test(self, node_id, decision, comment=""):
        """测试代码人工门：通过后执行，带反馈则只重写测试。"""
        with self.lock:
            n = self.run["nodes"].get(node_id)
            if not n or n.get("kind") != "verification":
                return False, "该节点不是测试单元"
            if n.get("status") != "WAITING_REVIEW":
                return False, "测试代码不在待审查状态"
            if decision not in ("approve", "reject"):
                return False, "未知测试审查操作：%s" % decision
            feedback = str(comment or "").strip()
            if decision == "reject" and not feedback:
                return False, "带反馈重试必须填写反馈"
            review = {
                "status": "approved" if decision == "approve" else "rejected",
                "comment": str(comment or ""),
                "at": round(self.run["elapsed"], 2),
            }
            n["test_review"] = review
            if decision == "approve":
                n["test_phase"] = "approved"
                n["test_feedback"] = ""
                n["gate"] = {"format": "pass", "review": "pending", "human": "pass"}
                n["logs"].append("✓ 测试代码审查通过，开始执行 pytest")
                self._set_status(n, "READY", "测试代码已放行，等待执行")
                self._emit("test.reviewed", node_id, "测试代码审查通过，准备执行")
            else:
                n["test_phase"] = "generate"
                n["test_feedback"] = feedback
                n["test_stage"] = ""
                n["uncovered_acceptance"] = []
                n["gate"] = {"format": "pass", "review": "pending", "human": "skip"}
                n["logs"].append("↻ 测试代码退回重写：" + feedback)
                self._set_status(n, "READY", "根据人工反馈重写测试代码")
                self._emit("test.review_retry", node_id,
                           "测试代码退回重写：" + feedback[:160])
            self.run["status"] = "RUNNING"
            self._ensure_loop()
            self.persist()
            self.cond.notify_all()
            return True, "ok"

    def _descendants(self, start):
        """返回 start 及其全部下游节点 ID；用于审核退回后的受控重跑。"""
        seen = {start}
        stack = [start]
        while stack:
            cur = stack.pop()
            for edge in self.run["edges"]:
                if edge.get("source") != cur:
                    continue
                nxt = edge.get("target")
                if nxt in self.run["nodes"] and nxt not in seen:
                    seen.add(nxt)
                    stack.append(nxt)
        return seen

    def _reset_after_return(self, reset_ids, target, approval_id, comment):
        """保留尝试历史，清掉本轮状态与产物，让目标节点可以重新执行。"""
        def node_order(node_id):
            suffix = node_id[1:]
            return (0, int(suffix)) if suffix.isdigit() else (1, node_id)

        for node_id in sorted(reset_ids, key=node_order):
            node = self.run["nodes"].get(node_id)
            if not node:
                continue
            node["executing"] = False
            node.pop("exec_token", None)
            node.pop("exec_started", None)
            node["retry_count"] = 0
            node["gate"] = {}
            node["output"] = None
            node["steps_state"] = []
            node.pop("step_resume", None)
            node.pop("step_fail_step", None)
            node.pop("ai_report", None)      # 重跑后旧评审结论作废，不能拿旧报告放行
            node["test_report"] = None       # 旧测试报告不能被重跑后的审核/汇总继续使用
            node["test_report_path"] = ""
            node["duration"] = 0.0
            node["duration_base"] = 0.0
            node["phase_started_at"] = None
            node["remaining"] = 0.0
            node["started_at"] = None
            node["finished_at"] = None
            node["branch_taken"] = None
            message = ("审核退回后重新执行" if node_id == target
                       else ("等待重新审核" if node_id == approval_id
                             else "等待上游审核退回后的重跑"))
            self._set_status(node, "PENDING", message)
            if node_id in (target, approval_id):
                node.setdefault("logs", []).append(
                    "↩ " + message + "：" + (comment or "退回修改"))
        for edge in self.run["edges"]:
            if edge.get("source") in reset_ids and edge.get("target") in reset_ids:
                edge["active"] = True

    def _workspace_signature(self, n):
        """这一节点落点文件的内容签名。

        人工重试前后如果不改文件，签名不变——这正是“同样的输入再点一次还是同样结果”
        的可观测证据，用它决定能不能继续消耗重试次数。
        """
        ws = self.run.get("workspace") or ""
        paths = []
        task = n.get("task") or {}
        for item in list(task.get("files") or []) + [
                f.get("path") for f in (n.get("files") or []) if isinstance(f, dict)]:
            rel = str(item or "").strip()
            if rel and rel not in paths:
                paths.append(rel)
        digest = hashlib.sha1()
        for rel in sorted(paths)[:24]:
            full = _workspace_path(ws, rel) if ws else None
            text = _read_text(full) if full else ""
            digest.update(rel.encode("utf-8"))
            digest.update((text or "").encode("utf-8"))
        # 换模型/换服务地址也算“输入变了”：此时允许再试一次，
        # 否则改好配置也会被“文件没变”挡在门外。
        try:
            conf = SETTINGS.spec(n.get("ai_id")) if n.get("ai_id") else SETTINGS.data
        except Exception:
            conf = {}
        digest.update(("|%s|%s|%s" % ((conf or {}).get("base_url"),
                                      (conf or {}).get("model"),
                                      (conf or {}).get("temperature"))).encode("utf-8"))
        if not paths:
            return self._artifact_hash(n)
        return digest.hexdigest()[:16]

    @staticmethod
    def _scope_review_context(text, owned_files):
        """去掉返工现场里指向其它任务文件的评审意见。

        一个评审节点可能同时看设计、实现和 API 文件，但退回目标只有一个执行节点。
        如果原样把“必须改 src/api/xxx.py”送给只能写 service.py 的节点，模型会反复
        越权并 blocked；这些意见应由文件所有者处理。
        """
        owned = {str(path).replace("\\", "/").lstrip("./") for path in (owned_files or [])}
        if not owned or not str(text or "").strip():
            return str(text or "")
        path_re = re.compile(r"[A-Za-z0-9_./\\-]+\.(?:py|md|json|js|html|sh)")
        kept = []
        for line in str(text).splitlines():
            clauses = []
            for clause in re.split(r"(?<=[；;。])", line):
                paths = {token.replace("\\", "/").lstrip("./")
                         for token in path_re.findall(clause)}
                if paths - owned:
                    continue
                clauses.append(clause)
            if clauses:
                kept.append("".join(clauses).strip())
        return "\n".join(kept).strip()

    def _retry_evidence(self, n, feedback=""):
        """把上一轮的真实失败现场摘成一段文本，随重跑一起送进 prompt。

        没有这段，重跑等于把逐字相同的 prompt 再发一次，模型只能给出同样的错误答案。
        """
        lines = []
        task = self._task_of(n) or {}
        owned_files = task.get("files") or []
        message = self._scope_review_context(str(n.get("message") or "").strip(), owned_files)
        if message:
            lines.append("失败结论：%s" % message[:400])
        gate = n.get("gate") or {}
        failed_gates = ["%s=%s" % (k, v) for k, v in gate.items() if v == "fail"]
        if failed_gates:
            lines.append("未通过的门：%s" % "、".join(failed_gates))
        output = n.get("output") or {}
        if isinstance(output, dict):
            for key in ("error", "reason", "syntax_error", "failed_tests", "verify_error"):
                value = output.get(key)
                if value:
                    lines.append("%s：%s" % (key, str(value)[:400]))
            failed_items = output.get("failed")
            if isinstance(failed_items, list):
                for item in failed_items[:8]:
                    if isinstance(item, dict) and item.get("error"):
                        lines.append("%s：%s" % (item.get("path") or "?",
                                                 str(item["error"])[:300]))
            uncovered = output.get("uncovered_acceptance") or []
            if uncovered:
                lines.append("未覆盖的验收：%s" % "；".join(
                    str(x)[:120] for x in uncovered[:8]))
            context = test_unit.failure_context(output, self.run.get("workspace") or None,
                                               limit=24)
            if context.strip():
                lines.append("测试失败现场：\n%s" % context.strip()[:1600])
        report_path = str(n.get("test_report_path") or "")
        if report_path and os.path.isfile(report_path):
            try:
                with open(report_path, encoding="utf-8") as handle:
                    report = json.load(handle)
            except (OSError, ValueError):
                report = {}
            if isinstance(report, dict):
                uncovered = report.get("uncovered_acceptance") or []
                if uncovered:
                    lines.append("报告里未覆盖的验收：%s" % "；".join(
                        str(x)[:120] for x in uncovered[:8]))
                summary = report.get("summary") or {}
                if isinstance(summary, dict) and int(summary.get("failed") or 0):
                    lines.append("报告汇总：通过 %s、失败 %s" % (
                        summary.get("passed"), summary.get("failed")))
                tail = str(report.get("output_tail") or "")
                if tail.strip():
                    context = test_unit.failure_context(
                        {"output": tail}, self.run.get("workspace") or None, limit=24)
                    if context.strip():
                        lines.append("测试报告里的失败现场：\n%s" % context.strip()[:1600])
        if n.get("test_feedback"):
            lines.append("上一轮人工对测试代码的意见（必须落实）：%s"
                         % str(n["test_feedback"])[:600])
        # 返工轮可能只会报“没有修改任何目标文件”这类流程性错误；原始失败现场
        # 必须继续保留，否则模型下一次只能看到包装错误，不知道到底要修什么。
        preserved = self._scope_review_context(str(n.get("rework_context") or "").strip(), owned_files)
        if preserved and not any(preserved in line for line in lines):
            lines.append("上一轮返工失败现场（保留，仍须修复）：\n%s"
                         % preserved[:1600])
        history_context = ""
        for record in reversed((n.get("rework_history") or [])[-3:]):
            candidate = self._scope_review_context(str(record.get("context") or "").strip(), owned_files)
            if candidate and candidate not in preserved:
                history_context = candidate
                break
        if history_context:
            lines.append("原始测试失败现场（保留，仍须修复）：\n%s"
                         % history_context[:1600])
        for line in (n.get("logs") or [])[-10:]:
            text = self._scope_review_context(str(line or "").strip(), owned_files)
            if not text:
                continue
            if text.startswith("✗") or text.startswith("↻") and "失败" in text:
                lines.append(text[:300])
        seen, picked = set(), []
        for line in lines:
            if line not in seen:
                seen.add(line)
                picked.append(line)
        if feedback.strip():
            # 人工要求必须放在最前面：后面拼上测试失败的完整现场后总长度会截断到
            # 4000 字，如果附在末尾会被整段裁掉，重跑时模型根本看不到操作者的指示。
            picked.insert(0, "人工本次要求（优先级最高，必须逐条落实）：%s"
                          % feedback.strip()[:1200])
        return "\n".join(picked)[:4000]

    @staticmethod
    def _asks_code_rollback(feedback):
        """人工要求里是否明确说要回到编码/实现环节重试。"""
        text = re.sub(r"\s+", "", str(feedback or ""))
        if not text:
            return False
        if re.search(r"(?:不要|不用|无需|不必|别|勿)(?:再)?(?:回到|回退到|退回|重新)(?:编码|实现|代码|开发)", text):
            return False
        return bool(re.search(
            r"(?:回到|回退到|退回|返回)(?:编码|实现|代码|开发)|重新编码|重写(?:编码|代码|实现)",
            text))

    def _manual_rollback_to_code(self, n, feedback, evidence):
        """把人工要求回到编码环节的测试节点，真正退回其 rollback_to 上游并重跑。"""
        target_id = str(n.get("rollback_to") or "").strip()
        # 人工要求回到编码环节时，失败现场可能只显示测试文件/断言，不显示实现路径。
        # 与自动回退使用同一套按失败测试符号定位 owning task 的逻辑，避免总是
        # 退回默认 rollback_to（例如 M5 测试失败却回退到只能改 API 的节点）。
        owner = self._rollback_target_for_failure(n, evidence)
        if owner and owner.get("id"):
            target_id = str(owner["id"])
        target = self.run["nodes"].get(target_id)
        if not target:
            return False, "该节点没有配置可回退的编码节点"
        scope = self._descendants(target_id)
        if n["id"] not in scope:
            return False, "回退目标 %s 不是当前节点的上游，不能回退" % target_id
        # 取消在途执行；旧 exec_token 失效后，迟到的执行结果不会覆盖新一轮状态。
        for nid in scope:
            item = self.run["nodes"].get(nid)
            if not item:
                continue
            if item.get("executing") and item.get("attempts"):
                last = item["attempts"][-1]
                if last.get("result") == "running":
                    last["result"] = "invalidated"
                    last["ended"] = round(self.run.get("elapsed") or 0.0, 2)
                    last["error_code"] = "E-ROLLBACK"
            item["executing"] = False
            item.pop("exec_token", None)
            item.pop("exec_started", None)
        note = (feedback or "人工要求回到编码环节重试").strip()[:500]
        self._reset_after_return(scope, target_id, "", note)
        for nid in scope:
            item = self.run["nodes"].get(nid)
            if not item:
                continue
            item["rework_context"] = ""
            if item.get("kind") == "verification":
                task = self._task_of(item) or {}
                frozen = bool(task.get("test_frozen")
                              and not task.get("testgen_only"))
                # 冻结测试任务回退编码后仍执行原冻结测试，绝不重新生成测试；
                # 只有非冻结的测试任务才进入 generate 阶段。
                item["test_phase"] = "approved" if frozen else "generate"
                item["test_stage"] = ""
                item["test_gen_retries"] = 0
                item["test_report_path"] = ""
        rounds = int((target.get("rework") or {}).get("round") or 0) + 1
        target["rework"] = {"note": note, "round": rounds, "kind": "manual_rollback",
                            "from": n["id"], "from_name": n.get("name"),
                            "by": "人工", "at": round(self.run.get("elapsed") or 0, 2)}
        target["rework_context"] = ("人工要求从 %s 回到编码环节重试。\n%s"
                                    % (n.get("name") or n["id"], evidence)).strip()[:4000]
        self._propagate_failure_context(
            target, scope, target["rework_context"], "manual_rollback", n["id"], rounds)
        target["message"] = "人工要求回到编码环节，等待重新编码"
        target.pop("format_failure_signature", None)
        target.pop("format_failure_count", None)
        target.pop("contract_failure_signature", None)
        target.pop("contract_failure_count", None)
        target.setdefault("logs", []).append("↩ 人工要求回到编码环节，第 %d 轮" % rounds)
        self._set_status(target, "READY", target["message"])
        n["rework"] = {"note": note,
                       "round": int((n.get("rework") or {}).get("round") or 1) + 1,
                       "kind": "manual_rollback", "from": target_id,
                       "from_name": target.get("name"), "by": "人工",
                       "at": round(self.run.get("elapsed") or 0, 2)}
        n["retry_unchanged"] = 0
        # 熔断计数按失败签名累计，人工回退只重置执行阶段，不能清零历史；
        # 否则同一测试接口错误可以被反复“回退→重试”绕过熔断（N11 曾达 15 次）。
        n.setdefault("logs", []).append("↩ 人工要求回到编码环节：重置 %s 及其下游（失败历史保留）" % target_id)
        self.run["stats"]["rollbacks"] = int(self.run["stats"].get("rollbacks") or 0) + 1
        self._invalidate_preview(str(target.get("task_id") or ""))
        self._invalidate_preview(str(n.get("task_id") or ""))
        self.run["status"] = "RUNNING"
        self._emit("rollback.started", n["id"],
                   "人工要求回到编码环节重试，回到 %s（第 %d 轮）"
                   % (target.get("name") or target_id, rounds))
        self._ensure_loop()
        self.persist()
        self.cond.notify_all()
        return True, "ok"

    def retry_node(self, node_id, feedback="", rollback=False, reuse_tests=False):
        feedback = str(feedback or "").strip()
        if len(feedback) > 2000:
            feedback = feedback[:2000]
        with self.lock:
            if self.run.get("status") in ("SUCCESS", "FAILED", "CANCELLED"):
                return False, "本次运行已经结束，不能重试单个节点；请点击顶部「重新运行」创建新运行"
            n = self.run["nodes"].get(node_id)
            if not n or n["status"] not in ("FAILED", "WAITING_HUMAN", "WAITING_REVIEW",
                                             "UNCERTAIN"):
                return False, "该节点当前不可重试"
            # 人工重试不带现场 = 把同一份 prompt 再发一次，模型只会给出同样的错误。
            # 这里的证据会在重跑时注入 prompt（rework_context），没有证据就不再重试。
            evidence = self._retry_evidence(n, feedback)
            if not evidence.strip() and n["status"] == "UNCERTAIN":
                evidence = ("上次执行结果不确定（UNCERTAIN），没有被任何人确认通过："
                            "请重新执行，并保证输出能被独立验证。")
            if not evidence.strip():
                return False, ("这个节点没有可用的失败现场（没有报错、没有日志、没有测试报告），"
                               "再跑一次也是同样的结果。请先在子步骤里按反馈重写，或换模型后重试。")
            # 人工明确要求“回到编码环节重试”时，不能只在测试节点上原样再跑一次：
            # 测试节点的 rollback_to 指向真正的上游编码节点，必须把那条链路一起退回。
            wants_rollback = bool(rollback) or (
                bool(n.get("rollback_to")) and self._asks_code_rollback(feedback))
            if wants_rollback:
                ok, message = self._manual_rollback_to_code(n, feedback, evidence)
                if ok:
                    return True, message
                if rollback:
                    return False, message
            if n.get("kind") == "verification" and (r"\r\n" in evidence or "\r\n" in evidence):
                # Windows 子进程 stdout 的换行是 \r\n；测试拿原始输出与 \n 全等比较会
                # 稳定失败（RUN-20261214-22D6 的 N12 就是这么卡死的），重试时把平台
                # 约束直接写进返工现场，避免模型反复写同一类断言。
                evidence += ("\n\n【平台提示】Windows 子进程 stdout 的换行是 \\r\\n；"
                             "断言前请用 splitlines()[0] 或 strip() 归一化，"
                             "不要与含 \\n 的字符串直接全等比较。")
            if n.get("status") == "UNCERTAIN":
                # 崩溃恢复后的“无变化”计数不代表模型真的重复失败；显式重试一次。
                n["retry_unchanged"] = 0
            # 人工重试可能刚换过模型/参数；格式熔断必须从这里重新计数。
            n.pop("format_failure_signature", None)
            n.pop("format_failure_count", None)
            n.pop("contract_failure_signature", None)
            n.pop("contract_failure_count", None)
            signature = self._workspace_signature(n)
            changed = bool(signature) and signature != n.get("retry_signature")
            n["retry_signature"] = signature
            n["retry_unchanged"] = 0 if changed else int(n.get("retry_unchanged") or 0) + 1
            if n["retry_unchanged"] >= 2 and n["status"] != "WAITING_HUMAN":
                return False, ("连续 %d 次重试没有任何文件变化（签名 %s），说明模型在同一上下文下"
                               "只会重复上一次的答案。请按反馈重写子步骤、换一个模型，或调整规格后再试。"
                               % (n["retry_unchanged"], signature))
            if n["status"] == "WAITING_HUMAN":
                # 人工挂起是操作者明确介入的节点：允许重试，并把这轮人工介入视为新的开始，
                # 不能拿之前累计的“无变化”计数把按钮永久锁死（N34 就曾被 14 次旧计数挡住）。
                # 回退轮数同理：人工带着反馈重新开始时，若仍沿用已耗尽的回退预算，
                # 节点只会再次白跑一次测试后立刻“回退轮数耗尽”，人工重试等于无效。
                # 历史 rollback_history 仍保留作审计，但给这轮人工介入新的自动回退预算。
                n["retry_unchanged"] = 0
                n["frozen_entrypoint_repairs"] = 0
                # 回退计数是累计审计历史，不能清空；人工介入后只把预算起点前移，
                # 让节点获得新的 max_rollbacks 自动预算。
                n["rollback_budget_floor"] = int(n.get("rollback_count") or 0)
            # 重跑会让下游基于旧产物的结果失效：整段下游一起重置，
            # 否则会出现“上游改了、下游还挂着旧结论”的假成功。
            scope = self._descendants(node_id) - {node_id}
            self._reset_after_return(scope | {node_id}, node_id, "", "人工重跑")
            for did in scope:
                node = self.run["nodes"].get(did)
                if node:
                    node["review_status"] = ""
                    node["logs"].append("↻ 上游重跑，本节点结果失效，等待重新执行")
            if n.get("kind") == "verification":
                if reuse_tests and n.get("test_phase") in ("approved", "complete"):
                    # 人工已就地修好冻结测试（例如本地 pytest 已通过）时，
                    # 只重跑现有测试文件，不能再让 TestGenAgent 覆盖手工修改。
                    n["test_phase"] = "approved"
                    n["test_stage"] = ""
                    n["test_gen_retries"] = 0
                    n.pop("manual_test_regen", None)
                    n.setdefault("logs", []).append(
                        "↻ 人工选择沿用当前冻结测试文件重跑，不重新生成测试")
                else:
                    n["test_phase"] = "generate"
                    n["test_stage"] = ""
                    n["test_gen_retries"] = 0
                    _retry_task = self._task_of(n) or {}
                    if (_retry_task.get("test_frozen")
                            and not _retry_task.get("testgen_only")):
                        # 仅人工“修正后重试”可消费的一次性授权；_start_node 在真正
                        # 调度时会读取并清除它，否则冻结测试会被强制改回 approved。
                        n["manual_test_regen"] = True
                # 人工已经介入并选择“修正后重试”，但失败熔断按签名累计，
                # 不能因为工作区变化或人工重试就清零；同一接口错误再次出现应立即熔断。
            rounds = int((n.get("rework") or {}).get("round") or 1) + 1
            n["rework"] = {"note": feedback, "round": rounds, "kind": "manual_retry",
                           "by": "人工", "at": round(self.run.get("elapsed") or 0, 2)}
            n["rework_context"] = evidence
            n["manual_retries"] = int(n.get("manual_retries") or 0) + 1
            n["retry_count"] = 0
            n["gate"] = {}
            n["message"] = "人工触发重跑"
            n["logs"].append("↻ 人工触发重跑（第 %d 次，携带失败现场 %d 字%s）"
                             % (n["manual_retries"], len(evidence),
                                "，含本次要求" if feedback else ""))
            self._invalidate_preview(str(n.get("task_id") or ""))
            self._set_status(n, "READY", "人工重跑")
            # 恢复期的核对流程保持 RECONCILING，直到显式恢复；普通挂起则直接继续
            if self.run["status"] in ("PAUSED", "WAITING_HUMAN", "WAITING_REVIEW"):
                self.run["status"] = "RUNNING"
                self._ensure_loop()
            self._emit("node.retry", node_id, "人工触发重跑")
            self.persist()
            self.cond.notify_all()
            return True, "ok"

    def _testgen_source_for(self, n):
        """Find the frozen-test generator node that owns this node's tests."""
        files = {str(item).replace("\\", "/") for item in (n.get("test_files") or [])}
        module = str(n.get("module") or "").strip().lower()
        for other in (self.run.get("nodes") or {}).values():
            if other is n:
                continue
            other_task = self._task_of(other) or {}
            if not (other_task.get("testgen_only")
                    and other_task.get("test_frozen")):
                continue
            if other.get("status") not in (
                    "SUCCESS", "WAITING_HUMAN", "BLOCKED", "FAILED"):
                continue
            other_files = {str(item).replace("\\", "/")
                           for item in (other.get("test_files") or [])}
            if files and other_files and files & other_files:
                return other
            if module and str(other.get("module") or "").strip().lower() == module:
                return other
        return None

    def regenerate_frozen_tests(self, node_id):
        """实现完成后作废旧冻结测试并重新生成。

        只重置测试冻结节点、其测试/评审/审核下游，不动已经成功的实现节点。
        旧测试文件与 frozen_tests.json 登记项会先删除，重新生成并再次冻结后
        才恢复“不可静默修改”的约束。
        """
        with self.lock:
            if self.run.get("status") in ("SUCCESS", "FAILED", "CANCELLED"):
                return False, "本次运行已经结束，不能重新生成冻结测试"
            n = self.run["nodes"].get(node_id)
            if not n:
                return False, "节点不存在"
            task = self._task_of(n)
            is_testgen = bool(task.get("testgen_only")
                              or "验收测试冻结" in str(n.get("name") or ""))
            if (not is_testgen or n.get("kind") != "verification"
                    or n.get("test_phase") != "frozen"
                    or n.get("status") not in ("SUCCESS", "WAITING_HUMAN", "BLOCKED", "FAILED")):
                return False, "只有已冻结的验收测试节点可以重新生成"
            module_id = str(task.get("module_id") or "").strip()
            impl_task_ids = {
                t.get("id") for t in (self.run.get("tasks") or [])
                if t.get("kind") == "implementation"
                and str(t.get("module_id") or "").strip() == module_id
            }
            if impl_task_ids and not self._module_implementation_succeeded(n, task):
                return False, "该模块实现尚未全部成功，不能按当前实现重新生成冻结测试"
            workspace = self.run.get("workspace") or ""
            removed = test_unit.discard_task_frozen_tests(workspace, task)
            scope = self._descendants(node_id)
            reset_ids = {node_id}
            for did in scope:
                node = self.run["nodes"].get(did)
                if not node or did == node_id:
                    continue
                if node.get("kind") in ("verification", "review") or node.get("type") == "approval":
                    reset_ids.add(did)
            self._reset_after_return(reset_ids, node_id, "", "重新生成验收测试")
            n["post_impl_refresh"] = True
            n["test_phase"] = "generate"
            n["test_files"] = []
            n["frozen_tests"] = []
            n["test_stage"] = ""
            n["test_report"] = None
            n["test_report_path"] = ""
            n["test_feedback"] = ""
            n["test_gen_retries"] = 0
            n["frozen_entrypoint_repairs"] = 0
            n["test_review"] = {
                "status": "pending",
                "comment": "旧冻结测试已作废，按当前实现重新生成",
                "at": round(self.run.get("elapsed") or 0, 2),
            }
            for did in reset_ids:
                node = self.run["nodes"].get(did)
                if node and did != node_id:
                    node["test_report"] = None
                    node["test_report_path"] = ""
            self._set_status(n, "READY", "重新生成验收测试")
            if self.run["status"] in ("WAITING_HUMAN", "WAITING_REVIEW", "PAUSED"):
                self.run["status"] = "RUNNING"
                self._ensure_loop()
            self._emit("node.regenerate_tests", node_id,
                       "作废旧测试 %d 个，等待按实现重新生成" % len(removed))
            self.persist()
            self.cond.notify_all()
            return True, "已作废 %d 个旧测试并重新生成" % len(removed)

    def skip_node(self, node_id):
        with self.lock:
            if self.run.get("status") in ("SUCCESS", "FAILED", "CANCELLED"):
                return False, "本次运行已经结束，不能跳过单个节点；请点击顶部「重新运行」创建新运行"
            n = self.run["nodes"].get(node_id)
            if not n or n["status"] not in ("FAILED", "WAITING_HUMAN", "WAITING_REVIEW",
                                             "UNCERTAIN"):
                return False, "该节点当前不可跳过"
            self._set_status(n, "SKIPPED", "人工跳过（操作者与理由已记录）")
            self._deactivate_outgoing(node_id)
            if self.run["status"] in ("WAITING_HUMAN", "WAITING_REVIEW"):
                self.run["status"] = "RUNNING"
                self._ensure_loop()
            self.persist()
            self.cond.notify_all()
            return True, "ok"

    def confirm_node(self, node_id):
        """把恢复期 UNCERTAIN 节点核定为成功，**不重复执行**。"""
        with self.lock:
            n = self.run["nodes"].get(node_id)
            if not n or n["status"] != "UNCERTAIN":
                return False, "该节点不在待核对状态"
            if n.get("attempts"):
                n["attempts"][-1]["result"] = "confirmed"
            n["gate"] = n.get("gate") or {}
            n["output"] = n.get("output") or {}
            n["output"]["confirmed"] = True
            n["output"]["note"] = "人工核对确认，未重复执行"
            n["logs"].append("✓ 人工核对确认成功（未重复执行）")
            n["finished_at"] = round(self.run["elapsed"], 2)
            self._set_status(n, "SUCCESS", "人工核对确认成功")
            self._emit("node.confirmed", node_id, "人工核对确认成功，未重复执行")
            self.persist()
            self.cond.notify_all()
            return True, "ok"

    # ---------------- 主循环 ----------------
    def _ensure_loop(self):
        """确保调度线程在跑：从人工等待/暂停恢复时可能已经没有活着的循环了。"""
        if self._thread is None or not self._thread.is_alive():
            self._spawn_loop()

    def _loop(self, ev):
        last = time.time()
        last_ver = -1
        while not ev.is_set():
            time.sleep(0.05)
            now = time.time()
            dt = min(0.2, now - last)
            last = now
            with self.lock:
                if ev.is_set():
                    return
                if self.run["status"] not in ("RUNNING", "PAUSED", "WAITING_HUMAN",
                                              "WAITING_REVIEW"):
                    self._thread = None      # 明确标记循环已结束，便于 _ensure_loop 重新拉起
                    return
                waiting_but_working = (
                    self.run["status"] in ("WAITING_HUMAN", "WAITING_REVIEW")
                    and any(n.get("status") == "RUNNING"
                            for n in self.run["nodes"].values())
                )
                if self.run["status"] == "RUNNING" or waiting_but_working:
                    self.run["elapsed"] += dt
                    self._sync_running_durations()
                # 先收执行结果（工作线程已完成的任务），再推进计时与派发
                self._drain_results()
                self._check_exec_timeouts()
                # 在途任务始终继续收敛（暂停只停止派发，见设计文档 3.2）
                self._advance(dt * self.run["speed"])
                # 等待人工期间也刷新依赖状态，让下游阻断可见
                if self.run["status"] in ("RUNNING", "WAITING_HUMAN", "WAITING_REVIEW"):
                    self._compute_ready()
                # 人工等待只阻断依赖该节点的下游；其它独立分支仍应继续派发。
                # PAUSED 才是全局停止派发。否则并行图中谁先进入待审，整张图就会
                # 随机停在谁那里，看起来像“同一流程每次卡点不同”。
                if self._dispatch_open():
                    self._dispatch()
                self._check_terminal()
                if self.version != last_ver:
                    last_ver = self.version
                    self.cond.notify_all()
                # 运行中状态持续落盘（限频），崩溃后可从最近一次快照恢复
                if now - self._last_persist >= 0.5:
                    self._last_persist = now
                    self.persist()

    def _sync_running_durations(self):
        now = self.run["elapsed"]
        for n in self.run["nodes"].values():
            if n.get("status") != "RUNNING":
                continue
            started = n.get("phase_started_at")
            if started is None:
                continue
            base = float(n.get("duration_base") or 0.0)
            n["duration"] = round(base + max(0.0, now - float(started)), 2)

    def _advance(self, dt):
        for n in self.run["nodes"].values():
            if n["status"] != "RUNNING" or n.get("executing"):
                continue
            n["remaining"] -= dt
            if n["remaining"] <= 0:
                if n["type"] in ("start", "end", "condition"):
                    self._finish(n)          # 纯本地判定，仍在调度线程内
                else:
                    self._begin_agent(n)     # 交给线程池，锁外执行

    def _degraded_review_ready(self, n, deps):
        """方案 B：评审节点在上游已定局（含失败/待人工）时允许降级评审。

        只放宽"评审别人代码"的节点，且依赖不能还在跑（PENDING/READY/RUNNING/
        WAITING_REVIEW 都算未定局）；无 AI 评审配置时保持原有 gating，避免行为漂移。
        """
        if not deps or n.get("degraded_review") is False:
            return False
        if not self._is_code_review_node(n) or not self._ai_review_enabled(n):
            return False
        if not all(d["status"] in REVIEW_SETTLED for d in deps):
            return False
        return any(d["status"] != "SUCCESS" for d in deps)

    def _pending_testgen_for_test(self, n):
        """冻结测试执行节点必须等待同模块的验收测试重新冻结完成。

        regenerate_frozen_tests 会先把冻结节点置为 READY，同时重置下游测试；
        测试节点原来只依赖实现节点，会在新测试落盘前抢跑，读到空的冻结登记并
        误报“测试未冻结”。这里把它挡在同模块 testgen_only 节点未成功之前。
        """
        task = self._task_of(n) or {}
        if (n.get("kind") != "verification" or task.get("testgen_only")
                or not task.get("test_frozen")):
            return []
        module_id = str(task.get("module_id") or "").strip()
        if not module_id:
            return []
        pending = []
        for other in self.run["nodes"].values():
            if other is n:
                continue
            other_task = self._task_of(other) or {}
            if (other.get("kind") != "verification"
                    or not other_task.get("testgen_only")
                    or str(other_task.get("module_id") or "").strip() != module_id):
                continue
            if other.get("status") not in ("SUCCESS", "SKIPPED"):
                pending.append(other)
        return pending

    def _compute_ready(self):
        for n in sorted(self.run["nodes"].values(), key=lambda x: x["id"]):
            # 已阻断的节点：上游恢复后重新参与调度，否则永久卡死
            if n["status"] == "BLOCKED":
                deps = [self.run["nodes"][d] for d in n.get("deps", [])]
                if (any(d["status"] in BLOCKING for d in deps)
                        and not self._degraded_review_ready(n, deps)):
                    continue
                n["status"] = "PENDING"
            if n["status"] != "PENDING":
                continue
            if self._branch_excluded(n):
                self._set_status(n, "SKIPPED", "条件分支未命中，跳过")
                self.run["stats"]["skipped"] += 1
                self._deactivate_outgoing(n["id"])
                continue
            deps = [self.run["nodes"][d] for d in n.get("deps", [])]
            if not deps:
                self._set_status(n, "READY", "无前置依赖")
                continue
            # 方案 B：上游已定局但没全部成功时，评审节点降级运行，不再被阻断
            if self._degraded_review_ready(n, deps):
                n["degraded_review"] = True
                n["runtime_verified"] = False
                self._set_status(
                    n, "READY",
                    "上游未全部成功，以静态降级评审运行（runtime_verified=false）")
                self._emit("gate.result", n["id"], "上游未全部成功，评审降级运行（不做运行时验证）")
                continue
            if any(d["status"] in BLOCKING for d in deps):
                waiting = [d for d in deps if d["status"] in BLOCKING]
                labels = {"WAITING_HUMAN": "待人工", "WAITING_REVIEW": "待审核",
                          "FAILED": "失败", "UNCERTAIN": "待核对",
                          "CANCELLED": "已取消"}
                self._set_status(
                    n, "BLOCKED",
                    "等待上游 %s 处理（%s）"
                    % ("、".join("%s %s" % (d["id"], d.get("name") or "")
                                 for d in waiting),
                       "、".join(labels.get(d["status"], d["status"])
                                 for d in waiting)))
                continue
            if not all(d["status"] in ("SUCCESS", "SKIPPED") for d in deps):
                continue
            pending_testgen = self._pending_testgen_for_test(n)
            if pending_testgen:
                n["message"] = ("等待上游 %s 验收测试冻结"
                                % "、".join("%s %s" % (d["id"], d.get("name") or "")
                                           for d in pending_testgen))
                continue
            if n.get("join") == "any":
                if any(d["status"] == "SUCCESS" for d in deps):
                    self._set_status(n, "READY", "汇聚（any）：至少一条分支成功")
                else:
                    self._set_status(n, "SKIPPED", "汇聚（any）：上游分支全部跳过")
                    self._deactivate_outgoing(n["id"])
                continue
            if all(d["status"] == "SKIPPED" for d in deps):
                self._set_status(n, "SKIPPED", "上游分支全部未命中")
                self._deactivate_outgoing(n["id"])
            else:
                skipped = sum(1 for d in deps if d["status"] == "SKIPPED")
                message = ("依赖全部成功" if skipped == 0 else
                           "依赖已满足（%d 项成功，%d 项已跳过）" %
                           (len(deps) - skipped, skipped))
                self._set_status(n, "READY", message)

    def _dispatch_open(self):
        """运行、待人工和待评审都允许派发不受阻断的独立分支。"""
        return self.run.get("status") in ("RUNNING", "WAITING_HUMAN", "WAITING_REVIEW")

    CODE_WRITE_KINDS = CODE_WRITE_TASK_KINDS

    def _node_kind(self, n):
        task = self._task_of(n) or {}
        return str(task.get("kind") or n.get("kind") or "").strip()

    def _node_write_paths(self, n):
        """这个节点会写工作区里的哪些代码/交付文件（用于文件所有权互斥）。"""
        kind = self._node_kind(n)
        if kind not in self.CODE_WRITE_KINDS:
            return set()
        task = self._task_of(n) or {}
        paths = set()
        for raw in list(task.get("files") or []) + [
                step.get("file") for step in (task.get("steps") or [])
                if isinstance(step, dict)]:
            rel = str(raw or "").replace("\\", "/").strip()
            if not rel:
                continue
            while rel.startswith("./"):
                rel = rel[2:]
            rel = rel.rstrip("/")
            if rel:
                paths.add(rel)
        return paths

    @staticmethod
    def _write_paths_overlap(one, two):
        """按文件或目录前缀判断写域是否重叠。"""
        for left in one or ():
            for right in two or ():
                if left == right:
                    return True
                if left.startswith(right + "/") or right.startswith(left + "/"):
                    return True
        return False

    def _is_reading_node(self, n):
        """会读取活工作区做验收/评审的节点：测试执行、评审。

        测试生成只写 staging，不读活代码做断言；测试执行与评审必须等代码
        写者全部停下，否则会评到/跑到写到一半的文件。
        """
        kind = self._node_kind(n)
        if kind == "review" or self._is_code_review_node(n):
            return True
        if kind == "verification":
            task = self._task_of(n) or {}
            frozen = bool(task.get("test_frozen")
                          and not task.get("testgen_only"))
            if frozen or str(n.get("test_phase") or "") == "approved":
                return True
        return False

    def _dispatch_blocked_by_workspace(self, n, running_nodes):
        """同一工作区文件只允许一个写者；读测试/评审与写者互斥。"""
        mine = self._node_write_paths(n)
        reading = self._is_reading_node(n)
        for other in running_nodes:
            theirs = self._node_write_paths(other)
            other_reading = self._is_reading_node(other)
            if reading and theirs:
                return other["id"]
            if other_reading and mine:
                return other["id"]
            if mine and theirs and self._write_paths_overlap(mine, theirs):
                return other["id"]
        return ""

    def _dispatch(self):
        running_nodes = [n for n in self.run["nodes"].values()
                         if n["status"] == "RUNNING"]
        ready = sorted([n for n in self.run["nodes"].values() if n["status"] == "READY"],
                       key=lambda n: n["id"])
        for n in ready:
            if len(running_nodes) >= self.run["concurrency"]:
                break
            owner = self._dispatch_blocked_by_workspace(n, running_nodes)
            if owner:
                # 同一文件的多个实现任务必须串行；写入节点执行期间也不启动
                # 测试执行/评审，保证它们看到的是一个完整、稳定的候选版本。
                n["waiting_for_file"] = owner
                continue
            n.pop("waiting_for_file", None)
            self._start_node(n)
            running_nodes.append(n)

    def _start_node(self, n):
        # 新一次尝试：清掉上一轮可能残留的异步执行标记，否则该节点永远不会再被推进
        n["executing"] = False
        n.pop("exec_token", None)
        n.pop("exec_started", None)
        # 测试/集成节点开始新一轮前，根目录的 test_report.json 是上一轮/上一个节点的
        # 产物。Agent 会直接 read_file 它，如果不清掉就会把旧失败或旧通过当成自己的
        # 结果；节点真正的历史报告仍保存在 .autflow/reports/<node>.json，不会被删。
        if n.get("kind") in ("verification", "integration"):
            ws_dir = str(self.run.get("workspace") or "")
            if ws_dir:
                try:
                    stale = os.path.join(ws_dir, test_unit.REPORT_NAME)
                    if os.path.isfile(stale):
                        os.remove(stale)
                except OSError:
                    pass
        if n.get("kind") == "verification":
            task = self._task_of(n) or {}
            if task.get("test_frozen") and not task.get("testgen_only"):
                if n.pop("manual_test_regen", False):
                    # 人工点击“修正后重试”是显式授权：retry_node 已把本轮设为
                    # generate 并带上反馈，这里不能再用冻结保护把它覆盖成直接
                    # 执行旧断言。本轮生成结束后仍会重新冻结，冻结约束不解除。
                    n.setdefault("logs", []).append(
                        "↻ 人工修正后重试：允许按反馈重新生成冻结测试，生成后重新冻结")
                else:
                    # 自动流转只能执行已冻结的测试，不能进入 TestGenAgent 重新
                    # 生成并覆盖工作区里的冻结文件。旧运行恢复时也按任务定义纠正。
                    # 只有人工“修正后重试”才会带着一次性的 manual_test_regen 标记
                    # 走到上面的重新生成分支。
                    n["test_phase"] = "approved"
                    n["test_review"] = {
                        "status": "approved",
                        "comment": "测试已冻结，直接执行已冻结测试",
                        "at": round(self.run.get("elapsed") or 0, 2),
                    }
        n["attempts"].append({"attempt": len(n["attempts"]) + 1,
                              "started": round(self.run["elapsed"], 2), "result": "running"})
        n["duration_base"] = round(float(n.get("duration") or 0.0), 2)
        n["phase_started_at"] = round(self.run["elapsed"], 3)
        n["finished_at"] = None
        self.run["stats"]["dispatched"] += 1
        if n["type"] == "approval":
            n["started_at"] = round(self.run["elapsed"], 2)
            target = n.get("return_to")
            target_text = ("；退回后回到 " + target) if target else "；未配置自动退回目标"
            self._set_status(n, "WAITING_HUMAN", "等待人工审核" + target_text)
            self.run["stats"]["human_waits"] += 1
            self.run["status"] = "WAITING_HUMAN"
            n["logs"].append("⏸ 流程挂起：等待人工审核" + target_text)
            self._emit("approval.requested", n["id"],
                       "%s：等待人工审核%s" % (n.get("name") or n["id"], target_text))
            return
        base = ROLE_META.get(n.get("role", "system"), ROLE_META["system"])["base_sec"]
        if n["type"] == "condition":
            base = 1.0
        jitter = 0.85 + (hash(n["id"] + str(len(n["attempts"]))) % 30) / 100.0
        n["remaining"] = max(0.6, base * jitter)
        n["started_at"] = round(self.run["elapsed"], 2)
        n["message"] = {
            "architect": "正在生成接口与数据模型", "coder": "正在生成代码与测试",
            "qa": "正在执行校验与评审", "system": "系统处理中",
        }.get(n.get("role"), "执行中")
        if n.get("kind") == "verification":
            n["message"] = ("正在执行已审查的测试" if n.get("test_phase") == "approved"
                            else "正在生成测试代码到 staging")
        self._set_status(n, "RUNNING", n["message"])
        n["logs"].append("→ 装配上下文：" + ("、".join(n.get("deps", [])) or "用户原始需求"))
        if n.get("kind") == "verification":
            n["logs"].append("→ 调用 Test%sAgent" %
                             ("Runner" if n.get("test_phase") == "approved" else "Gen"))
        else:
            n["logs"].append("→ 调用角色 Agent：" + ROLE_META.get(
                n.get("role", "system"), ROLE_META["system"])["label"])

    # ---------------- 完成与门禁 ----------------
    def _finish(self, n):
        """start / end / condition 三类节点在调度线程内直接结算。"""
        n["finished_at"] = round(self.run["elapsed"], 2)
        n["attempts"][-1]["ended"] = round(self.run["elapsed"], 2)

        if n["type"] == "start":
            n["output"] = {"input": self.run.get("requirement") or "为系统实现用户名密码登录",
                           "source": "user"}
            n["gate"] = {"format": "pass"}
            return self._succeed(n, "需求已接收")

        if n["type"] == "end":
            n["output"] = {"delivered": True, "artifacts": 4}
            n["gate"] = {}
            return self._succeed(n, "全部节点完成，交付物已归档")

        if n["type"] == "condition":
            return self._evaluate_condition(n)

        # 其它类型（agent 等）走异步路径；正常不会走到这里
        return self._begin_agent(n)

    # ---------------- Agent 异步执行 ----------------
    def _ai_for(self, n):
        """节点指派 > 分组指派 > 第一个可用 AI。"""
        known = {a.get("id") for a in (SETTINGS.data.get("ais") or [])}
        ai = (n.get("ai") or "").strip()
        if ai in known:
            return ai
        part = (n.get("part") or "").strip()
        mapping = SETTINGS.data.get("part_ais") or {}
        mapped = (mapping.get(part) or "").strip()
        if mapped in known:
            return mapped
        return SETTINGS.default_ai_id()

    def _agent_kind(self, n):
        """决定这一次节点由谁执行。

        * 显式指定 agent=mock（默认）→ 本地确定性模拟，无密钥也能完整跑通；
        * 显式指定 agent=llm → 走真实模型（编码/设计/测试/评审用带工具的 ToolAgent）；
        * 用户保存配置并启用真实模型时，配置写入时会把 agent 切成 llm。
        """
        task = self._task_of(n)
        kind = str(task.get("kind") or n.get("kind") or "")
        # 设计节点走结构化设计 Agent，不走通用 ToolAgent 的逐次 write_file
        # 调用：模板级架构节点不会抢写源码，模块设计节点由平台把结构化结果
        # 落成设计文档，避免模型反复提交空路径/空正文。
        if kind == "design" or (not task and _is_design_node(n)):
            explicitly_llm = (LOCAL_CODE_EXECUTION_ENABLED
                              and self.cfg.get("agent") == "llm")
            if SETTINGS.public().get("active") or self._ai_for(n) or explicitly_llm:
                return "design"
            return "mock"
        # 验证节点必须先进入 TestGen/TestRunner 生命周期；即使其关联任务元数据
        # 误标为 review，或运行时打开了 AI 评审，也不能把“已放行的测试执行”
        # 改道到代码评审器。否则评审器的普通 review-v1 输出会被误当成
        # test-v1，最终因 test_report_path 为空而熔断到人工处理。
        is_verification = (n.get("kind") == "verification" or kind == "verification")
        if is_verification:
            configured = bool(SETTINGS.public().get("active"))
            if not LOCAL_CODE_EXECUTION_ENABLED:
                return "tool" if configured else "mock"
            forced = self.cfg.get("agent") or "mock"
            if forced != "mock" or self._ai_for(n):
                return "tool"
            return "mock"
        # 评审节点：先把上游真实代码读出来做「可行性 + 质量」评审，再交人工审核
        if self._is_code_review_node(n) and self._ai_review_enabled(n):
            return "review"
        configured = bool(SETTINGS.public().get("active"))
        code_node = (kind in self.CODE_KINDS or n.get("role") == "coder") and bool(task.get("files"))
        if not LOCAL_CODE_EXECUTION_ENABLED:
            if kind == "verification":
                # 测试单元必须由 TestGenAgent 真生成、TestRunnerAgent 真执行；
                # mock 只会产出 assert True，既不能审也不能跑。没配模型才退回 mock。
                return "tool" if configured else "mock"
            # 模拟执行：代码节点也要真的生成文件并落盘，否则审核没有代码可看
            if code_node and configured:
                return "codegen"
            if self._ai_for(n):
                return "tool" if n.get("role") in ("coder", "architect", "tester",
                                                   "reviewer") else "llm"
            return "mock"
        forced = self.cfg.get("agent") or "mock"
        if forced == "mock":
            if self._ai_for(n):
                if _is_design_node(n):
                    return "design"
                return "tool" if n.get("role") in ("coder", "architect", "tester",
                                                   "reviewer") else "llm"
            return "mock"
        if _is_design_node(n):
            return "design"
        if n.get("role") in ("coder", "architect", "tester", "reviewer"):
            return "tool"
        return "llm"

    def _module_implementation_succeeded(self, n, task):
        """该任务所属模块的实现节点全部成功了吗？

        `post_impl_refresh` 的含义是“实现已经存在，按真实导出重写旧冻结测试”。
        它不能因为一次重新生成测试而被永久置真：模块实现还没完成时，测试
        生成器必须继续看到设计 public_api，否则预实现测试会被“当前实现未导出”
        挡死，形成死循环。
        """
        module_id = str(task.get("module_id") or "").strip()
        if not module_id:
            return False
        impl_task_ids = {
            t.get("id") for t in (self.run.get("tasks") or [])
            if t.get("kind") == "implementation"
            and str(t.get("module_id") or "").strip() == module_id
        }
        if not impl_task_ids:
            return False
        statuses = {}
        for item in (self.run.get("nodes") or {}).values():
            tid = item.get("task_id")
            if tid in impl_task_ids:
                statuses[tid] = item.get("status")
        return all(statuses.get(tid) == "SUCCESS" for tid in impl_task_ids)

    def _task_of(self, n):
        tid = n.get("task_id")
        for t in (self.run.get("tasks") or []):
            if t.get("id") == tid:
                task = _clone(t)
                if n.get("post_impl_refresh") and self._module_implementation_succeeded(n, task):
                    task["post_impl_refresh"] = True
                    # 旧契约里的公开入口可能来自过时的风格假设；实现已存在时，
                    # 让测试生成器直接读实际导出接口，而不是继续被错误清单锁死。
                    task["public_api"] = []
                return task
        return {}

    def _upstream_summaries(self, n):
        """把上游产物摘要带给下游：真实执行时下游需要知道前一步干了什么。"""
        out = []
        for dep in (n.get("deps") or [])[:6]:
            src = self.run["nodes"].get(dep)
            if not src or not src.get("output"):
                continue
            output = src["output"] or {}
            out.append({"name": src.get("name"),
                        "summary": output.get("summary") or output.get("design_notes")
                        or ("%s 个文件" % len(output.get("files") or []))})
        return out

    def _begin_agent(self, n):
        """把一次 Agent 执行交给线程池，结果由调度线程回收。

        调用方必须持有引擎锁；这里只做快照与提交。真正的 agent.run 在线程池里跑，
        不占用 self.lock —— 慢的 LLM 请求不会堵住 /api/state、SSE 和编辑接口。
        """
        self._exec_seq += 1
        token = self._exec_seq
        n["executing"] = True
        n["exec_token"] = token
        n["exec_started"] = self.run["elapsed"]
        n["exec_activity_at"] = n["exec_started"]
        if self._is_code_review_node(n) and not n.get("timeout"):
            # 一次评审要把上游代码读完再过一遍模型，不能按默认 60s 判超时
            n["timeout"] = REVIEW_TIMEOUT_DEFAULT
        spec = (self.run.get("definition") or {}).get("spec_snapshot") or {}
        ctx = {
            "node": _clone(n),
            "requirement": self.run.get("requirement", ""),
            "timeout": n.get("timeout"),
            "deps": list(n.get("deps") or []),
            "tasks": self.run.get("tasks") or [],
            "contract": self.run.get("contract"),
            "attempt": len(n.get("attempts") or []),
            # 故障注入有副作用（单次模式会自行关闭），每次尝试只求值一次
            "fault": self._injected_failure(n),
            "agent": self._agent_kind(n),
            "ai_id": self._ai_for(n),
            "task": self._task_of(n),
            "spec": spec,
            "workspace": self.run.get("workspace") or "",
            "upstream": self._upstream_summaries(n),
            "rework": _clone(n.get("rework") or {}),
            "test_phase": n.get("test_phase") or "",
            "test_stage": n.get("test_stage") or "",
            "test_files": list(n.get("test_files") or []),
            "test_timeout": n.get("test_timeout"),
            "test_feedback": n.get("test_feedback") or "",
            "test_report_path": n.get("test_report_path") or "",
            "rework_context": "\n\n".join(
                item for item in (n.get("test_feedback") or "",
                                  n.get("rework_context") or "") if item
            ),
            "step_resume": n.get("step_resume"),
            "steps_state": _clone(n.get("steps_state") or []),
            "exec_token": token,
        }
        # 单文件链的实现节点共享同一个 notes.py：基础节点已经产出可启动的
        # 入口后，ToolAgent 看到目标文件存在且能启动就会直接 finish，导致后续
        # 模块节点“成功但一行未改”。每个模块必须真实写入本模块内容。
        _agent_task = ctx.get("task") or {}
        if (bool(_agent_task.get("requires_runnable_entry"))
                and str(_agent_task.get("kind") or "") in self.CODE_WRITE_KINDS):
            ctx["must_modify"] = True
        if ctx["agent"] == "tool" and str((ctx.get("task") or {}).get("kind") or "") == "verification":
            try:
                conf = SETTINGS.spec(ctx.get("ai_id")) if ctx.get("ai_id") else SETTINGS.data
            except Exception:
                conf = SETTINGS.data
            self._agent_log(n["id"], "→ [%s] TestGenAgent routed to model: %s"
                            % (n["id"], (conf or {}).get("model") or "?"))
        self._pool.submit(self._run_agent, n["id"], token, ctx)

    def _agent_log(self, node_id, message, token=None):
        """工作线程只往队列里塞日志，落盘统一在调度线程做（避免并发写节点状态）。

        日志同时是“节点还活着”的活动信号：调用模型/跑命令前先写一条日志，
        调度线程收到后刷新该次执行的最近活动时间，避免把正常的多步编码误杀。
        token 用于丢弃已取消/超时/重试的旧执行留下的日志。
        """
        node = (self.run.get("nodes") or {}).get(node_id) or {}
        self._log_q.put((node_id, token if token is not None
                         else node.get("exec_token"), message))

    # ---------------- 子步骤执行（步骤级运行，失败只回退对应子步骤） ----------------
    def _use_steps_execution(self, ctx):
        """是否按子步骤执行。

        编码阶段不再按流程片段拆步骤：一个编码节点=一次完整文件交付，由
        ToolAgent 在自己的循环里“写→跑→读错→改”完成。只有测试生成仍保留
        按验收条款逐用例生成的子步骤（用户明确允许单独保留）。
        """
        node = ctx.get("node") or {}
        task = ctx.get("task") or {}
        kind = str(task.get("kind") or node.get("kind") or "").strip()
        if kind != "verification":
            return False
        if str(ctx.get("test_phase") or "") == "approved":
            return False
        if ctx.get("step_resume") is not None:
            return True
        if str(ctx.get("rework_context") or "").strip():
            return False
        return not (ctx.get("rework") or {}).get("note")

    def _test_step_plan(self, task):
        """拆出测试任务的用例子步骤与最后的“运行测试”子步骤。"""
        steps = [s for s in (task.get("steps") or []) if isinstance(s, dict)]
        case_steps = [(i, s) for i, s in enumerate(steps)
                      if str(s.get("acceptance_id") or "").strip()]
        run_index = next((i for i, s in enumerate(steps)
                          if not str(s.get("acceptance_id") or "").strip()), None)
        return steps, case_steps, run_index

    def _coding_step_task(self, task, step, index, total):
        """把整节点任务收窄成一个子步骤任务（落点文件、做法、验收照搬）。"""
        narrowed = _clone(task)
        step_file = str(step.get("file") or "").replace("\\", "/").strip()
        title = str(step.get("title") or "").strip()
        what = str(task.get("what") or task.get("title") or "").strip()
        narrowed["steps"] = [step]
        narrowed["what"] = "%s（子步骤 %d/%d）：%s" % (
            what or "实现", index + 1, total, title or what)
        extra_what = str(step.get("what") or "").strip()
        if extra_what:
            narrowed["what"] += " —— " + extra_what
        how = str(step.get("how") or "").strip()
        if how:
            narrowed["how"] = how
        symbols = [str(x) for x in (step.get("symbols") or []) if str(x).strip()]
        if symbols:
            narrowed["how"] = (str(narrowed.get("how") or "") +
                               "；本子步骤涉及的符号：" + "、".join(symbols)).strip("；")
        assertion = str(step.get("assertion") or step.get("done_when") or "").strip()
        if assertion:
            narrowed["acceptance"] = [assertion]
        task_files = [str(p).replace("\\", "/").strip()
                      for p in (task.get("files") or []) if str(p).strip()]
        if step_file:
            narrowed["step_target"] = step_file
            narrowed["files"] = task_files if task_files else [step_file]
            note = "本子步骤主目标文件：%s" % step_file
            siblings = [p for p in task_files if p != step_file]
            if siblings:
                note += "；同一任务声明的其他文件（%s）也可在本步骤内修改" % "、".join(
                    siblings[:8])
            narrowed["how"] = (str(narrowed.get("how") or "") + "；" + note).strip("；")
        return narrowed, step_file

    def _synthetic_file_steps(self, task_files):
        """把没有显式子步骤的多文件实现任务按文件拆成聚焦子步骤。

        任务文件顺序往往把 service 放在 models 前；这里按“数据模型 → 业务逻辑
        → API/路由 → 应用入口”的常见依赖顺序排，但仍保留同任务其他文件可写，
        避免依赖尚未写出的模块时误伤。每个子步骤只强调一个主目标，减少模型
        一次把多个大文件全部重写导致的接口漂移。
        """
        files = []
        for rel in task_files or []:
            normalized = str(rel).replace("\\", "/").strip()
            if normalized and normalized not in files:
                files.append(normalized)
        if len(files) < 2:
            return []

        def rank(rel):
            low = rel.lower()
            stem = low.rsplit("/", 1)[-1].rsplit(".", 1)[0]
            if any(key in stem for key in ("model", "schema", "entity", "dataclass")):
                return 0
            if any(key in stem for key in ("service", "repository", "repo", "store",
                                           "database", "db", "domain", "logic")):
                return 1
            if any(key in stem for key in ("api", "route", "routes", "handler",
                                           "controller", "endpoint")):
                return 2
            if stem in ("app", "main", "server") or "assembly" in stem:
                return 3
            return 2

        ordered = sorted(files, key=lambda rel: (rank(rel), files.index(rel)))
        return [{
            "title": "实现 %s" % rel,
            "file": rel,
            "symbols": [],
            "what": "完成 %s 中与本任务相关的实现（子步骤只聚焦该文件）" % rel,
            "how": ("只以 %s 为主目标，先核对相关模块的真实导出接口，再实现或最小修改；"
                    "不要一次重写多个文件。" % rel),
            "assertion": "文件 %s 已实现且语法合法" % rel,
        } for rel in ordered]

    def _verify_step_artifacts(self, ws, targets):
        """子步骤声称完成后，按工作区实际内容核验产物，不轻信模型自报。"""
        for rel in targets or []:
            rel = str(rel or "").replace("\\", "/").strip()
            if not rel:
                continue
            try:
                info = ws.read(rel)
            except Exception:
                return "未写出目标文件：%s" % rel
            error = tool_agent.code_artifact_error(rel, info.get("content") or "")
            if error:
                return "%s：%s" % (rel, error)
        return ""

    def _run_tool_coding_in_steps(self, ctx, ws, agent_settings, allowed_files):
        node = ctx.get("node") or {}
        task = ctx.get("task") or {}
        steps = [s for s in (task.get("steps") or []) if isinstance(s, dict)]
        raw_resume = ctx.get("step_resume")
        resume = raw_resume if isinstance(raw_resume, int) and raw_resume >= 0 else 0
        resume = max(0, min(resume, len(steps) - 1))
        feedback = str(ctx.get("rework_context") or "").strip()
        prior = list(ctx.get("steps_state") or [])
        state = []
        files = []
        for i in range(resume):
            old = prior[i] if i < len(prior) and isinstance(prior[i], dict) else {}
            old_files = [str(p).replace("\\", "/") for p in (old.get("files") or [])]
            for rel in old_files:
                if rel not in files:
                    files.append(rel)
            state.append({
                "index": i,
                "title": str(steps[i].get("title") or ""),
                "file": str(steps[i].get("file") or ""),
                "files": list(old_files),
                "status": "done",
                "summary": str(old.get("summary") or ""),
                "feedback": "",
                "feedback_history": [],
            })
        loc = 0
        summaries = []
        for index in range(resume, len(steps)):
            step = steps[index]
            narrowed, step_file = self._coding_step_task(task, step, index, len(steps))
            if allowed_files is None:
                allowed_set = {step_file} if step_file else set()
                step_allowed = sorted(allowed_set) if allowed_set else None
            else:
                allowed_set = set(allowed_files)
                if step_file and step_file not in allowed_set:
                    self._agent_log(node["id"],
                                    "子步骤目标 %s 不在契约允许写入范围内" % step_file)
                step_allowed = sorted(allowed_set)
            step_ctx = dict(ctx)
            step_ctx["task"] = narrowed
            step_ctx["step"] = step
            step_ctx["rework_context"] = feedback if index == resume else ""
            if index != resume:
                step_ctx["rework"] = {}
                step_ctx["test_feedback"] = ""
            self._agent_log(node["id"], "→ 子步骤 %d/%d 开始：%s"
                            % (index + 1, len(steps), step.get("title") or ""))
            agent = tool_agent.ToolAgent(
                LLM, agent_settings, ws, ai_id=ctx.get("ai_id"),
                log=(lambda m, _nid=node["id"], _i=index + 1, _total=len(steps):
                     self._agent_log(_nid, "[子步骤 %d/%d] %s" % (_i, _total, m))),
                allowed_files=step_allowed,
            )
            try:
                raw = agent.run(node, step_ctx)
            except Exception as exc:
                raw = {"ok": False,
                       "error": make_error("E-AGENT", "执行器异常：%s" % exc)}
            out = raw.get("output") or {}
            step_files = [str(p).replace("\\", "/") for p in (out.get("files") or [])]
            if not step_files and step_file:
                step_files = [step_file]
            if raw.get("ok"):
                verify_error = self._verify_step_artifacts(
                    ws, [step_file] if step_file else step_files)
                if verify_error:
                    raw = {"ok": False,
                           "error": make_error("E-AGENT",
                                               "子步骤产物校验未通过：%s" % verify_error)}
                    out = {}
                    step_files = []
            if raw.get("ok"):
                state.append({
                    "index": index,
                    "title": str(step.get("title") or ""),
                    "file": step_file or (step_files[0] if step_files else ""),
                    "files": step_files,
                    "status": "done",
                    "summary": str(out.get("summary") or "")[:400],
                    "feedback": "",
                    "feedback_history": [],
                })
                for rel in step_files:
                    if rel not in files:
                        files.append(rel)
                try:
                    loc += int(out.get("loc") or 0)
                except (TypeError, ValueError):
                    pass
                if out.get("summary"):
                    summaries.append(str(out["summary"]))
                self._agent_log(node["id"], "✓ 子步骤 %d/%d 完成：%s"
                                % (index + 1, len(steps), step.get("title") or ""))
                continue
            err = raw.get("error") or {}
            reason = "子步骤 %d/%d「%s」失败：%s" % (
                index + 1, len(steps), step.get("title") or "",
                err.get("reason") or "执行失败")
            state.append({
                "index": index,
                "title": str(step.get("title") or ""),
                "file": step_file or (step_files[0] if step_files else ""),
                "status": "failed",
                "error": str(err.get("reason") or "")[:600],
                "summary": "",
                "feedback": "",
                "feedback_history": [],
            })
            output = {
                "artifact": "code-result-v1", "loc": loc, "files": files,
                "steps": state, "failed": [index], "step_failed": True,
                "failed_step": index, "summary": reason,
            }
            error = make_error(err.get("code") or "E-AGENT", reason)
            # 子步骤失败时只重试该子步骤；不受 E-AGENT 默认不可重试的限制
            error["retryable"] = error.get("code") not in ("E-QUOTA",)
            return AgentResult.failure(error, output)
        return AgentResult.success({
            "artifact": "code-result-v1", "loc": loc, "files": files,
            "steps": state, "failed": [],
            "summary": "；".join(summaries)[:1200],
        })

    def _acceptance_id_from_failure(self, output, tail=""):
        """从失败报告/失败现场里推断是哪条 AC 挂了。"""
        output = output or {}
        report = output.get("test_report") or {}
        for case in (report.get("cases") or []) if isinstance(report, dict) else []:
            if isinstance(case, dict) and case.get("status") == "failed":
                ids = case.get("acceptance_ids") or (
                    [case.get("acceptance_id")] if case.get("acceptance_id") else [])
                for aid in ids:
                    if str(aid or "").strip():
                        return str(aid).strip()
        for aid in output.get("uncovered_acceptance") or []:
            if str(aid or "").strip():
                return str(aid).strip()
        texts = [str(tail or "")]
        if isinstance(report, dict):
            texts.extend(str(report.get(key) or "")
                         for key in ("failure_signature", "output_tail"))
        texts.extend([str(output.get("output_tail") or ""),
                      str(output.get("summary") or "")])
        blob = "\n".join(texts)
        match = re.search(r"AC[-_ ]?(\d+)", blob, re.I)
        if match:
            return "AC-%d" % int(match.group(1))
        match = re.search(r"test_ac(\d+)", blob, re.I)
        if match:
            return "AC-%d" % int(match.group(1))
        return ""

    def _test_failure_step_index(self, n, output, tail=""):
        output = output or {}
        if output.get("step_failed") and isinstance(output.get("failed_step"), int):
            return output["failed_step"]
        task = self._task_of(n)
        steps = [s for s in (task.get("steps") or []) if isinstance(s, dict)]
        if not steps:
            return None
        aid = self._acceptance_id_from_failure(output, tail)
        if not aid:
            return None
        for i, step in enumerate(steps):
            if str(step.get("acceptance_id") or "").strip() == aid:
                return i
        return None

    def _impl_step_for_failure(self, n, tail=""):
        """测试失败回退实现节点时，尝试定位到最相关的实现子步骤。"""
        task = self._task_of(n)
        steps = [s for s in (task.get("steps") or []) if isinstance(s, dict)]
        blob = str(tail or "")
        if not steps or not blob:
            return None
        best, best_score = None, 0
        for i, step in enumerate(steps):
            score = 0
            rel = str(step.get("file") or "").replace("\\", "/").strip()
            if rel and rel in blob:
                score += 3
            elif rel and os.path.basename(rel) in blob:
                score += 1
            for sym in step.get("symbols") or []:
                name = re.sub(r"[^A-Za-z0-9_]", " ", str(sym or "")).split()
                for token in name:
                    if len(token) >= 3 and token in blob:
                        score += 2
                        break
            if score > best_score:
                best, best_score = i, score
        return best if best_score > 0 else None

    def _test_step_case_file(self, task, step, aid, index):
        """每个验收子步骤写自己的测试文件，避免模型反复携带/重写整份旧测试。"""
        declared = [str(p).replace("\\", "/").strip()
                    for p in (task.get("files") or []) if str(p).strip()]
        base = ""
        for path in declared:
            name = os.path.basename(path)
            if path.startswith("tests/") or "test" in name.lower():
                base = path
                break
        if not base:
            hints = str(task.get("module_id") or "") + " " + " ".join(
                str(x) for x in (task.get("acceptance_sources") or []))
            match = re.search(r"(?:^|/)m(\d+)(?:/|$)", hints.lower())
            base = ("tests/test_m%s.py" % match.group(1)
                    if match else "tests/test_unit.py")
        slug = re.sub(r"[^0-9a-z]+", "", str(aid or "").lower())
        if slug.startswith("ac"):
            slug = slug[2:]
        slug = slug or str(index + 1)
        folder, name = os.path.split(base)
        if name.endswith(".py"):
            stem = name[:-3]
            if not stem.startswith("test_"):
                stem = "test_" + stem
            stem = re.sub(r"_ac\d+$", "", stem)
            name = "%s_ac%s.py" % (stem, slug)
        elif re.search(r"\.(?:test|spec)\.(?:js|mjs|cjs)$", name, re.I):
            ext = re.search(r"\.((?:test|spec)\.(?:js|mjs|cjs))$", name, re.I).group(1)
            stem = re.sub(r"\.(?:test|spec)\.(?:js|mjs|cjs)$", "", name, flags=re.I)
            name = "%s.ac%s.%s" % (stem, slug, ext)
        return (folder + "/" if folder else "") + name

    def _run_test_gen_steps(self, node, ctx, ws, agent_settings, generator):
        task = ctx.get("task") or {}
        steps, case_steps, _run_index = self._test_step_plan(task)
        specs = test_unit.acceptance_spec(task or node)
        by_id = {item["id"]: item for item in specs}
        stage = test_unit.stage_dir(ws.root, node.get("id"), 1)
        raw_resume = ctx.get("step_resume")
        if raw_resume is None:
            # 全新一轮：staging 从工作区最新源码重建，避免沿用上一轮旧用例
            shutil.rmtree(stage, ignore_errors=True)
        resume = raw_resume if isinstance(raw_resume, int) and raw_resume >= 0 else 0
        feedback = str(ctx.get("rework_context") or "").strip()
        prior = list(ctx.get("steps_state") or [])
        state = []
        step_files = {}
        for i, step in enumerate(steps):
            old = prior[i] if i < len(prior) and isinstance(prior[i], dict) else {}
            aid = str(step.get("acceptance_id") or "").strip()
            target_file = (self._test_step_case_file(task, step, aid, i)
                           if aid else str(step.get("file") or ""))
            step_files[i] = target_file
            state.append({
                "index": i,
                "title": str(step.get("title") or ""),
                "file": target_file,
                "acceptance_id": aid,
                "status": "done" if i < resume else "pending",
                "attempts": int(old.get("attempts") or 0),
                "summary": str(old.get("summary") or ""),
                "error": "",
            })
        first_feedback = True
        for index, step in case_steps:
            if index < resume:
                continue
            aid = str(step.get("acceptance_id") or "").strip()
            criterion = by_id.get(aid)
            entry = state[index]
            entry["status"] = "running"
            entry["attempts"] = int(entry.get("attempts") or 0) + 1
            target_file = step_files.get(index) or str(step.get("file") or "")
            step_task = _clone(task)
            step_task["files"] = [target_file]
            step_ctx = dict(ctx)
            step_ctx["task"] = step_task
            step_ctx["step_mode"] = True
            step_ctx["step"] = step
            step_ctx["test_target_file"] = target_file
            step_ctx["must_modify"] = True
            step_ctx["criteria_override"] = [criterion] if criterion else specs[:1]
            step_ctx["stage_override"] = stage
            step_ctx["step_note"] = (
                "只写 %s 里对应 %s 的用例（不要修改其它测试文件）：%s（判定：%s）" % (
                    target_file, aid or "当前条款",
                    step.get("how") or "", step.get("assertion") or ""))
            step_ctx["attempt"] = entry["attempts"]
            step_ctx["rework_context"] = feedback if first_feedback else ""
            first_feedback = False
            self._agent_log(node["id"], "→ 测试子步骤 %d/%d 开始：%s"
                            % (index + 1, len(steps), step.get("title") or ""))
            try:
                raw = generator.run(node, step_ctx)
            except Exception as exc:
                raw = {"ok": False,
                       "error": make_error("FAILED_TEST", "测试单元异常：%s" % exc)}
            if raw.get("ok"):
                out = raw.get("output") or {}
                entry["status"] = "done"
                entry["summary"] = str(out.get("summary") or "")
                entry["error"] = ""
                entry["files"] = list(out.get("test_files") or [])
                self._agent_log(node["id"], "✓ 测试子步骤 %d/%d 完成：%s"
                                % (index + 1, len(steps), step.get("title") or ""))
                continue
            err = raw.get("error") or {}
            reason = "测试子步骤 %d/%d「%s」失败：%s" % (
                index + 1, len(steps), step.get("title") or "",
                err.get("reason") or "测试生成失败")
            entry["status"] = "failed"
            entry["error"] = str(err.get("reason") or "")[:600]
            output = dict(raw.get("output") or {})
            output.update({
                "artifact": "test-v1", "steps": state, "step_failed": True,
                "failed_step": index, "failed_acceptance_id": aid,
                "summary": reason, "test_stage": stage,
            })
            return AgentResult.failure(
                make_error(err.get("code") or "FAILED_TEST", reason), output)
        assembled = test_unit.assemble_stage(
            ctx.get("workspace") or ws.root, stage, task, node, criteria=specs,
            all_tasks=ctx.get("tasks") or [])
        if not assembled.get("ok"):
            err = assembled.get("error") or {}
            output = dict(assembled.get("output") or {})
            failed_index = self._test_failure_step_index(
                node, output, str(err.get("reason") or ""))
            if failed_index is not None and 0 <= failed_index < len(state):
                state[failed_index]["status"] = "failed"
                state[failed_index]["error"] = str(err.get("reason") or "")[:600]
                output.update({
                    "steps": state, "step_failed": True,
                    "failed_step": failed_index,
                    "failed_acceptance_id": state[failed_index].get("acceptance_id") or "",
                })
            return AgentResult.failure(
                make_error(err.get("code") or "FAILED_TEST",
                           err.get("reason") or "测试生成失败"), output)
        output = dict(assembled.get("output") or {})
        output["steps"] = state
        output["test_stage"] = stage
        scope_failure = self._contract_test_scope_failure(node, ctx, output)
        if scope_failure is not None:
            return scope_failure
        return AgentResult.success(output)

    def _contract_scope_for_node(self, node, ctx):
        """返回当前节点对应的契约与任务级测试范围；soft 模式也用于测试守卫。"""
        contract_data = ctx.get("contract") or self.run.get("contract")
        if not contract_data:
            return None
        ctask = ctx.get("contract_task") or contract_mod.task_for_node(
            contract_data, node, ctx.get("task"))
        if not ctask:
            return None
        return contract_data, ctask

    def _contract_test_scope_failure(self, node, ctx, output):
        """测试产物越过契约范围时，返回可被测试自愈逻辑识别的失败结果。"""
        contract = self._contract_scope_for_node(node, ctx)
        if not contract:
            return None
        contract_data, ctask = contract
        root = ctx.get("workspace") or (self.run.get("workspace") or "")
        files = (output or {}).get("test_files") or []
        # 测试生成先落在 staging，此时工作区里还没有这些文件；范围检查必须
        # 读取 staging 中的真实内容，否则会把正常生成的测试误报成“无法解析”。
        source_root = (output or {}).get("test_stage") or root
        problems = contract_mod.scope_problems(source_root, files, contract_data, ctask)
        if not problems:
            return None
        task = ctx.get("task") or {}
        reason = "契约测试范围冲突：" + "；".join(problems)
        report = test_unit.build_report(
            task, [], collect_errors=1, error_code="FAILED_TEST",
            extra={"failure_owner": "test",
                   "failure_signature": "contract test scope violation",
                   "output_tail": reason, "test_repairable": True})
        report_path = test_unit.write_report(
            root, report, ctx.get("test_stage"), node)
        out = dict(output or {})
        out.update({
            "artifact": "test-v1", "passed": 0, "total": 0,
            "files": [], "test_files": list(files),
            "test_stage": ctx.get("test_stage") or "",
            "test_report": report, "test_report_path": report_path,
            "output_tail": reason, "error_code": "FAILED_TEST",
        })
        return AgentResult.failure(make_error("FAILED_TEST", reason), out)

    def _run_tool_agent(self, ctx):
        node = ctx["node"]
        token = ctx.get("exec_token")

        def _log(message):
            self._agent_log(node["id"], message, token)

        ws_dir = ctx.get("workspace") or ""
        if not ws_dir:
            return AgentResult.failure(make_error("E-AGENT", "没有可用的运行工作区"))
        contract_data = ctx.get("contract") or self.run.get("contract")
        contract_task_all = contract_mod.task_for_node(
            contract_data, node, ctx.get("task"))
        contract_task = contract_task_all
        if contract_task is not None and CONTRACT_MODE != "strict":
            # 宽松模式：契约不作为任务/写入/启动门禁，但测试范围仍交给测试生成器，
            # 否则模块级任务会继续生成依赖 src.app 的测试。
            contract_task = None
        if contract_task_all is not None:
            ctx = dict(ctx)
            ctx["test_scope"] = dict(contract_task_all.get("test_scope") or {})
            # 宽松模式不启用写入门禁，但测试验收与子步骤仍要按契约收敛；
            # 否则模块级测试任务会继续按原 steps 生成启动服务/HTTP 的越界测试。
            if contract_task is not None or node.get("kind") == "verification":
                ctx["task"] = contract_mod.scoped_task(
                    ctx.get("task") or {}, contract_data, contract_task_all)
        if contract_data:
            ctx = dict(ctx)
            ctx["contract"] = contract_data
            if contract_task is not None:
                ctx["contract_task"] = contract_task
        ws = tool_agent.Workspace(ws_dir).ensure()
        try:
            agent_settings = (SETTINGS.spec(ctx.get("ai_id"))
                              if ctx.get("ai_id") else SETTINGS.data)
        except Exception:
            agent_settings = SETTINGS.data
        if node.get("kind") == "verification":
            try:
                if node.get("test_phase") == "approved":
                    _task = ctx.get("task") or {}
                    _files = [str(item) for item in (_task.get("files") or [])]
                    _scope = test_unit.test_module_scope_problems(
                        ws.root, _files, str(_task.get("module_id") or "").strip(),
                        test_unit.module_implementation_files(
                            _task, ctx.get("tasks")))
                    if _scope:
                        _failure = (
                            "ImportError: 冻结测试引用了本模块之外的实现文件，属于"
                            "测试生成错误，可按模块边界重写测试。\n" + "\n".join(_scope))
                        _report = test_unit.build_report(
                            _task, [], collect_errors=1, error_code="FAILED_TEST",
                            extra={"failure_owner": "test",
                                   "failure_signature": "test import outside module scope",
                                   "output_tail": _failure,
                                   "test_repairable": True})
                        _stage = str(ctx.get("test_stage") or "").strip()
                        _report_path = test_unit.write_report(
                            ws.root, _report, _stage, node)
                        self._agent_log(node["id"], "✗ " + _failure)
                        return AgentResult.failure(
                            make_error("FAILED_TEST", _failure),
                            {"artifact": "test-v1", "passed": 0, "total": 0,
                             "files": [], "test_files": _files,
                             "test_report": _report,
                             "test_report_path": _report_path,
                             "output_tail": _failure,
                             "error_code": "FAILED_TEST"})
                    _frozen_tests = test_unit.frozen_task_files(ws.root, _task)
                    if not _frozen_tests:
                        _frozen_tests = [
                            str(item) for item in
                            (node.get("test_files") or _task.get("files") or [])
                            if os.path.isfile(os.path.join(ws.root, str(item).replace("\\", "/")))
                        ]
                    _frozen_scope = self._contract_test_scope_failure(
                        node, ctx, {"test_files": _frozen_tests, "test_stage": ""})
                    if _frozen_scope is not None:
                        return _frozen_scope
                    runner = test_unit.TestRunnerAgent(
                        ws.root, log=lambda m: _log(m))
                    run_ctx = dict(ctx)
                    candidate = self._latest_code_candidate(node)
                    if candidate:
                        run_ctx["candidate"] = candidate
                        self._agent_log(node["id"], "测试使用候选 %s（%s）"
                                        % (candidate.get("id"),
                                           str(candidate.get("hash") or "")[:12]))
                    raw = runner.run(node, run_ctx)
                else:
                    generator = test_unit.TestGenAgent(
                        LLM, agent_settings, ws.root,
                        ai_id=ctx.get("ai_id"),
                        log=lambda m: _log(m))
                    _, case_steps, _ = self._test_step_plan(ctx.get("task") or {})
                    if case_steps and self._use_steps_execution(ctx):
                        return self._run_test_gen_steps(node, ctx, ws, agent_settings,
                                                        generator)
                    raw = generator.run(node, ctx)
            except Exception as exc:
                return AgentResult.failure(make_error(
                    "FAILED_TEST", "测试单元异常：%s" % exc))
            if raw.get("ok"):
                scope_failure = self._contract_test_scope_failure(
                    node, ctx, raw.get("output") or {})
                if scope_failure is not None:
                    return scope_failure
                return AgentResult.success(raw.get("output") or {})
            err = raw.get("error") or {}
            return AgentResult(
                False,
                output=raw.get("output") or {},
                error=make_error(
                    err.get("code") or "FAILED_TEST",
                    err.get("reason") or "测试单元执行失败"),
            )
        if node.get("kind") == "review":
            try:
                review_ctx = dict(ctx)
                for dep in node.get("deps") or []:
                    source = self.run["nodes"].get(dep) or {}
                    path = (source.get("output") or {}).get("test_report_path")
                    if path:
                        review_ctx["test_report_path"] = path
                        break
                if not review_ctx.get("test_report_path"):
                    broken = ["%s 未成功（%s）" % (
                        (self.run["nodes"].get(x) or {}).get("name") or x,
                        (self.run["nodes"].get(x) or {}).get("status"))
                        for x in (node.get("deps") or [])
                        if (self.run["nodes"].get(x) or {}).get("status") != "SUCCESS"]
                    if broken:
                        # 方案 B：没有可执行的测试报告，也不把评审节点卡死——
                        # 给一份明确标注"运行时未验证"的静态结论，交人工拍板。
                        reasons = "；".join(broken)
                        self._agent_log(
                            node["id"],
                            "上游未全部成功：%s，降级为静态评审（runtime_verified=false）"
                            % reasons)
                        report = review_agent.static_only_report(
                            {"files": [],
                             "acceptance": [
                                 {"text": str(text).strip()}
                                 for text in ((self._task_of(node) or {}).get("acceptance") or [])
                                 if str(text).strip()]},
                            "上游未全部成功，本次只有静态结论（运行时未验证）")
                        report.update({"degraded": True, "runtime_verified": False,
                                       "degraded_reasons": broken})
                        report["verdict"] = "warn"
                        report["score"] = min(int(report.get("score") or 0), 60)
                        report["blocking"] = list(report.get("blocking") or []) + [
                            "运行时未验证：" + r for r in broken]
                        report["artifact"] = str(node.get("out_schema") or "verify-v1")
                        if report["artifact"] == "verify-v1":
                            report["merged"] = False
                        self._agent_log(node["id"], "✓ %s"
                                        % review_agent.digest(report, 2))
                        return AgentResult.success(report)
                reviewer = test_unit.TestReviewAgent(ws.root)
                raw = reviewer.run(node, review_ctx)
            except Exception as exc:
                return AgentResult.failure(make_error(
                    "E-REVIEW", "评审读取结构化报告失败：%s" % exc))
            if raw.get("ok"):
                return AgentResult.success(raw.get("output") or {})
            err = raw.get("error") or {}
            return AgentResult(
                False,
                output=raw.get("output") or {},
                error=make_error(
                    err.get("code") or "E-REVIEW",
                    err.get("reason") or "结构化测试报告未通过"),
            )
        task = ctx.get("task") or {}
        if str(task.get("module_id") or "").strip():
            required_api = test_unit.task_public_api_prompt_entries(ws.root, task)
            if required_api:
                task = dict(task)
                task["_required_public_api"] = required_api
                ctx = dict(ctx)
                ctx["task"] = task
        task_files = [str(path).replace("\\", "/").strip()
                      for path in (task.get("files") or []) if str(path).strip()]
        # 任务声明了落点时，ToolAgent 只能写这些文件；集成任务同样受声明
        # 文件约束，避免它在工作区里乱写探针/占位文件；只有完全没有文件
        # 清单的模板级集成节点才放开写权限，保留最小联调修复能力。
        if contract_task is not None:
            allowed_files = [str(path).replace("\\", "/").strip()
                             for path in (contract_task.get("allowed_write") or [])
                             if str(path).strip()]
        else:
            allowed_files = task_files if task_files else None
            if (node.get("kind") or task.get("kind")) == "integration":
                # 无契约的旧模板才保留“集成可修全工作区”的兜底行为。
                allowed_files = None
        task_steps = [s for s in (task.get("steps") or []) if isinstance(s, dict)]
        if (not task_steps and len(task_files) >= 2 and allowed_files is not None
                and contract_task is None
                and self._node_kind(node) in ("implementation", "api", "data",
                                              "contract", "assembly")):
            synthetic_steps = self._synthetic_file_steps(task_files)
            if len(synthetic_steps) >= 2:
                split_task = _clone(task)
                split_task["steps"] = synthetic_steps
                split_ctx = dict(ctx)
                split_ctx["task"] = split_task
                self._agent_log(node["id"],
                                "多文件实现任务按文件拆分为 %d 个聚焦子步骤执行"
                                % len(synthetic_steps))
                return self._run_tool_coding_in_steps(
                    split_ctx, ws, agent_settings, allowed_files)
        if len(task_steps) >= 2 and self._use_steps_execution(ctx):
            return self._run_tool_coding_in_steps(ctx, ws, agent_settings, allowed_files)
        node_kind = self._node_kind(node)
        readonly_prefixes = None
        test_allowlist = None
        if node_kind in ("implementation", "api", "data", "assembly", "contract"):
            # foundation 的任务目标就是创建 tests/__init__.py 与 smoke 骨架；
            # 其余实现节点只能读测试，不能改验收文件来修绿。
            readonly_prefixes = ("tests/",)
        elif node_kind == "integration":
            readonly_prefixes = ("tests/",)
            test_allowlist = (set(allowed_files or []) if contract_task is not None
                              else set(task_files))
        agent = tool_agent.ToolAgent(
            LLM, agent_settings, ws, ai_id=ctx.get("ai_id"),
            log=lambda m: _log(m),
            allowed_files=allowed_files,
            readonly_prefixes=readonly_prefixes,
            test_write_allowlist=test_allowlist,
        )
        try:
            raw = agent.run(node, ctx)
        except Exception as exc:
            return AgentResult.failure(make_error("E-AGENT", "执行器异常：%s" % exc))
        if raw.get("ok"):
            if contract_task is not None:
                problems = contract_mod.source_violations(
                    ws.root, contract_data, contract_task)
                if problems:
                    return AgentResult.failure(
                        make_error("E-FORMAT", "契约写入门禁：" + "；".join(problems[:6])),
                        raw.get("output") or {})
            return AgentResult.success(raw.get("output") or {})
        err = raw.get("error") or {}
        return AgentResult.failure(
            make_error(err.get("code") or "E-AGENT", err.get("reason") or "执行失败"),
            raw.get("output") or {})

    def _run_design_task(self, ctx):
        """结构化执行模块设计任务，并由平台写出非空、可追溯的设计文档。"""
        node = ctx.get("node") or {}
        task = ctx.get("task") or {}
        result = AGENTS["design"].run(node, ctx)
        if not result.ok:
            return result
        output = dict(result.output or {})
        contract = ctx.get("contract") or self.run.get("contract") or {}
        api_contract = contract.get("api_contract") or {}
        if api_contract.get("routes") or api_contract.get("models"):
            conflicts = contract_mod.design_contract_conflicts(
                output, contract,
                module_id=task.get("module_id") or node.get("module"))
            if conflicts:
                output["contract_conflicts"] = conflicts
                reason = "设计与冻结验收契约冲突：" + "；".join(conflicts[:6])
                self._agent_log(node.get("id"), "✗ " + reason)
                return AgentResult.failure(
                    make_error("DESIGN_CONTRACT_CONFLICT", reason), output)
        files = [str(path).replace("\\", "/").strip()
                 for path in (task.get("files") or []) if str(path).strip()]
        if files:
            body = ["# %s" % (task.get("title") or node.get("name") or "模块设计"), ""]
            if task.get("what"):
                body.extend(["## 设计目标", str(task.get("what")), ""])
            if task.get("how"):
                body.extend(["## 设计要求", str(task.get("how")), ""])
            acceptance = [str(item).strip() for item in (task.get("acceptance") or [])
                          if str(item).strip()]
            if acceptance:
                body.append("## 验收条款")
                body.extend("- %s" % item for item in acceptance)
                body.append("")
            body.extend(["## 结构化设计结果", "```json",
                         json.dumps(output, ensure_ascii=False, indent=2), "```", ""])
            document = "\n".join(body)
            workspace = ctx.get("workspace") or ""
            written = []
            for rel in files:
                target = _workspace_path(workspace, rel)
                if not target:
                    return AgentResult.failure(make_error(
                        "E-AGENT", "设计文档路径无效：%s" % rel))
                if not _write_text(target, document):
                    return AgentResult.failure(make_error(
                        "E-AGENT", "设计文档写入失败：%s" % rel))
                written.append(rel)
            output["files"] = written
            output["loc"] = len(document.splitlines())
            output["summary"] = "已生成 %d 份模块设计文档" % len(written)
            self._agent_log(node.get("id"), "✓ 结构化设计文档已写入：%s"
                            % "、".join(written))
            module_id = str(task.get("module_id") or node.get("module") or "").strip().lower()
            if module_id:
                manifest_path = _workspace_path(
                    workspace, ".autflow/interface-manifest.json")
                manifest = {"version": 1, "modules": {}}
                if manifest_path and os.path.isfile(manifest_path):
                    try:
                        loaded = json.loads(_read_text(manifest_path) or "{}")
                        if isinstance(loaded, dict) and isinstance(loaded.get("modules"), dict):
                            manifest = loaded
                            manifest.setdefault("modules", {})
                    except (ValueError, TypeError):
                        manifest = {"version": 1, "modules": {}}
                manifest["version"] = 1
                manifest["modules"][module_id] = {
                    "title": task.get("title") or node.get("name") or module_id,
                    "files": written,
                    "public_api": [str(item).strip() for item in (output.get("public_api") or [])
                                   if str(item).strip()],
                    "endpoints": output.get("endpoints") or [],
                }
                if not manifest_path or not _write_text(
                        manifest_path, json.dumps(manifest, ensure_ascii=False, indent=2)):
                    return AgentResult.failure(make_error(
                        "E-AGENT", "模块接口清单写入失败：%s" % module_id), output)
        return AgentResult.success(output)

    def _code_symbol_index(self, ws_dir):
        """工作区里已定义的符号 → 文件，用于自动补 import。

        依赖目录/缓存目录不算项目源码：把 .venv 里的 setattr 当成“本项目的符号”
        会补出 `from .venv.Lib.site-packages... import setattr` 这种非法 import。
        """
        index = {}
        skip = {".venv", "venv", "env", "node_modules", "__pycache__", ".git",
                ".autflow", "site-packages", "dist", "build", ".mypy_cache",
                ".pytest_cache", ".idea", ".vscode"}
        for root, dirs, names in os.walk(ws_dir):
            dirs[:] = [d for d in dirs if d not in skip and not d.startswith(".")]
            for name in names:
                if not name.endswith(".py"):
                    continue
                path = os.path.join(root, name)
                rel = os.path.relpath(path, ws_dir).replace("\\", "/")
                text = _read_text(path) or ""
                try:
                    found = symbol_index.split_symbols(text, name).get("symbols") or []
                except Exception:
                    found = []
                for sym in found:
                    # 只能把模块顶层的可导入符号放进索引；类方法（如
                    # BookRepository.list/all/state）不能当成模块级函数补 import。
                    if not sym.get("name"):
                        continue
                    if sym.get("parent") or int(sym.get("depth") or 0) > 0:
                        continue
                    index.setdefault(str(sym["name"]), rel)
        return index

    def _generate_snippet(self, node, task, step, rel, sym_index, ai_id, prior,
                          feedback=""):
        """生成一段代码并补 import、做语法自检；返回 (片段, 错误)。"""
        snippet, error = "", ""
        feedback = str(feedback or "").strip()
        for attempt in range(2):
            try:
                snippet = _generate_step_code(
                    task, step, rel, ai_id, prior=prior, mode="snippet",
                    workspace=self.run.get("workspace"),
                    previous="" if attempt == 0 else snippet,
                    feedback=feedback if attempt == 0 else
                    "上一次这段代码写进文件后语法检查失败：%s。请修正后重新输出。" % error,
                    temperature=(0.5 if feedback and attempt == 0 else 0.2))
            except llm_client.LLMNotConfigured:
                raise
            except Exception as exc:
                return "", str(exc)[:200]
            snippet = _auto_import(snippet, rel, sym_index)
            error = _syntax_error(rel, _append_snippet(prior, snippet))
            if not error:
                return snippet, ""
        return "", error or "没有产出"

    def _stage_step(self, node, task, steps, i, ai_id):
        """只把第 i 步写进 staging（不碰工作区），返回 (entry, rel, 错误)。"""
        step = steps[i]
        rel = step["_file"]
        run_id = self.run.get("run_id") or ""
        stage = _staging_path(run_id, rel)
        if not stage:
            return None, rel, "路径越界"
        prior = _read_text(stage) or ""
        root = os.path.dirname(os.path.dirname(stage))
        self._agent_log(node["id"], "→ 子步骤 %d/%d：%s（先放 staging，等待审核）"
                        % (i + 1, len(steps), step.get("title") or rel))
        snippet, error = self._generate_snippet(
            node, task, step, rel, self._code_symbol_index(root), ai_id, prior,
            feedback=(node.get("rework_context") or "") if i == 0 else "")
        if not snippet:
            return None, rel, error
        if not _write_text(stage, _append_snippet(prior, snippet)):
            return None, rel, "staging 写入失败"
        base_lines = len(prior.splitlines())
        start = 1 if base_lines == 0 else base_lines + 3
        end = start + len(snippet.strip("\n").splitlines()) - 1
        entry = {"index": i, "title": step.get("title") or "", "file": rel,
                 "status": "draft", "start": start, "end": end,
                 "lines": end - start + 1, "code": snippet,
                 "feedback": "", "feedback_history": []}
        # 行号以"这一文件当前拼到哪"为准
        for later in (node.get("steps_state") or [])[i:]:
            if later.get("file") == rel:
                delta = end - start + 1
                later["start"] = later.get("start", 1)
        return entry, rel, ""

    def _assemble_steps(self, n, rel, approved_only=False):
        """把节点里这个文件的各子步骤拼起来；approved_only 时只拼已通过的。"""
        parts, cursor = [], 1
        for item in (n.get("steps_state") or []):
            if item.get("file") != rel:
                continue
            text = str(item.get("code") or "").strip("\n")
            if not text:
                continue
            if approved_only and item.get("status") != "approved":
                continue
            item["start"] = cursor
            item["end"] = cursor + len(text.splitlines()) - 1
            item["lines"] = len(text.splitlines())
            parts.append(text)
            cursor = item["end"] + 3
        return "\n\n\n".join(parts)

    def _commit_steps(self, n, rel):
        """把已通过的步骤写进物理文件（工作区），并同步 files/loc。"""
        run_id = self.run.get("run_id") or ""
        ws_dir = (self.run.get("workspace") or "")
        target = _workspace_path(ws_dir, rel) if ws_dir else ""
        if not target:
            return False
        text = self._assemble_steps(n, rel, approved_only=True)
        old = _read_text(target) or ""
        if old and old != text:
            snap = _history_version_path(run_id, 1, rel)
            if snap:
                _write_text(snap, old)
        if not _write_text(target, text):
            return False
        files = [str(f) for f in ((n.get("output") or {}).get("files") or []) if str(f).strip()]
        if text and rel not in files:
            files.append(rel)
        if not text:
            files = [f for f in files if f != rel]
        n["output"] = dict(n.get("output") or {})
        n["output"]["files"] = files
        n["output"]["loc"] = sum(len(str(x.get("code") or "").splitlines())
                                 for x in (n.get("steps_state") or [])
                                 if x.get("status") == "approved")
        self._materialize(n)
        return True

    def _run_codegen_step(self, ctx):
        """逐步审核模式：先只生成第 1 步到 staging，等人工通过后再生成下一步。"""
        node = ctx["node"]
        task = ctx.get("task") or {}
        files = [str(f) for f in (task.get("files") or []) if str(f).strip()]
        steps = [dict(s) for s in (task.get("steps") or []) if isinstance(s, dict)]
        if not steps:
            steps = [{"title": task.get("title") or "", "file": files[0]}]
        for step in steps:
            rel = str(step.get("file") or "").strip()
            step["_file"] = rel if rel in files else files[0]
        node["steps_plan"] = [{"title": s.get("title") or "", "file": s["_file"],
                               "symbols": s.get("symbols") or [],
                               "assertion": s.get("assertion") or ""} for s in steps]
        try:
            entry, rel, error = self._stage_step(node, task, steps, 0, ctx.get("ai_id") or None)
        except llm_client.LLMNotConfigured:
            return AgentResult.failure(make_error(
                "E-AGENT", "还没配置模型，无法生成代码：在右上角「模型」填好 base_url 与 API Key"))
        if not entry:
            return AgentResult.failure(make_error("E-FORMAT", "代码生成失败：%s" % (error or "没有产出")))
        self._agent_log(node["id"], "✓ 第 1/%d 步已生成，等待人工审核" % len(steps))
        return AgentResult.success({
            "artifact": "code-result-v1",
            "loc": entry["lines"],
            "files": [rel] if entry.get("code") else [],
            "steps": [entry],
            "failed": [],
            "pending_step": 0,
        })

    def _run_codegen(self, ctx):
        """旧版纯 LLM 编码执行器：按文件整份读写，不再逐片段追加。

        真实执行默认走 ToolAgent；此路径仍保留给未配置工具执行的兼容模式，
        语义必须同样是“读当前全文 → 生成完整文件 → 写回”，否则会丢代码。
        """
        node = ctx["node"]
        task = ctx.get("task") or {}
        ws_dir = ctx.get("workspace") or ""
        ai_id = ctx.get("ai_id") or None
        files = [str(f) for f in (task.get("files") or []) if str(f).strip()]
        if not ws_dir:
            return AgentResult.failure(make_error("E-AGENT", "没有可用的运行工作区"))
        if not files:
            return AgentResult.failure(make_error("E-AGENT", "这个任务没有登记落点文件"))
        raw_steps = [dict(s) for s in (task.get("steps") or []) if isinstance(s, dict)]
        if not raw_steps:
            # 没有拆子步骤的任务必须覆盖全部声明文件，不能只生成第一个文件
            # （否则多文件实现任务会在交付前静态检查中缺依赖并转人工）。
            raw_steps = [{"title": task.get("title") or "", "file": rel}
                         for rel in files]
        # 编码不再按流程片段逐个生成/追加：按文件分组，一次生成该任务对每个
        # 文件的完整内容。共享文件以当前完整内容为基线做读改写，模块实现
        # 由依赖串行，避免后写者清空先写者。
        grouped = {}
        for step in raw_steps:
            rel = str(step.get("file") or "").strip()
            grouped.setdefault(rel if rel in files else files[0], []).append(step)
        steps = []
        for rel, group in grouped.items():
            steps.append({
                "title": "；".join(str(s.get("title") or "") for s in group if s.get("title"))
                         or (task.get("title") or rel),
                "how": "；".join(str(s.get("how") or "") for s in group if s.get("how")),
                "done_when": "；".join(str(s.get("assertion") or s.get("done_when") or "")
                                       for s in group if s.get("assertion") or s.get("done_when")),
                "symbols": [sym for s in group for sym in (s.get("symbols") or [])],
                "file": rel,
                "_file": rel,
            })

        index = self._code_symbol_index(ws_dir)
        state, written, failed, loc = [], [], [], 0
        rework = ctx.get("rework") or {}
        round_no = rework.get("round") or 1
        # 人工重跑：必须把失败现场和本次要求真正送进 prompt，并换一个采样温度，
        # 否则同一份 prompt 只会拿到同一份输出（这就是“一直人工重试”的根因）。
        retry_context = str(ctx.get("rework_context") or "").strip()
        fresh = (rework.get("kind") == "manual_retry")
        design_context = ""
        if task.get("module"):
            module_slug = _module_slug({
                "id": task.get("module_id"), "name": task.get("module")})
            design_path = _workspace_path(
                ws_dir, "docs/design-%s.md" % module_slug)
            if design_path:
                design_context = _read_text(design_path) or ""
        for i, step in enumerate(steps):
            rel = step["_file"]
            target = _workspace_path(ws_dir, rel)
            if not target:
                failed.append({"index": i, "path": rel, "error": "路径越界"})
                continue
            base = _read_text(target) or ""
            self._agent_log(node["id"], "→ 读取 %s 当前全文并一次性重写（%d/%d）"
                            % (rel, i + 1, len(steps)))
            snippet, error = "", ""
            for attempt in range(2):
                try:
                    snippet = _generate_step_code(
                        task, step, rel, ai_id, prior=base, mode="file",
                        workspace=self.run.get("workspace"),
                        design_context=design_context,
                        previous="" if attempt == 0 else snippet,
                        feedback=retry_context if attempt == 0 else
                        "上一次合并后的源码检查失败（可能是语法或模块初始化错误）：%s。请修正后重新输出。"
                        % error,
                        temperature=(0.55 if fresh and attempt == 0 else 0.2))
                except llm_client.LLMNotConfigured:
                    return AgentResult.failure(make_error(
                        "E-AGENT", "还没配置模型，无法生成代码：在右上角「模型」填好 base_url 与 API Key"))
                except Exception as exc:
                    error = str(exc)[:200]
                    snippet = ""
                    break
                snippet = _auto_import(snippet, rel, index)
                # 整文件交付：模型输出必须覆盖目标文件的完整内容，不再追加。
                merged = snippet
                error = _syntax_error(rel, merged)
                if error:
                    # 只报“第 1 行：invalid syntax”没法定位：把首行和出错行的原文一起带出来，
                    # 一眼能看出模型写的是散文、JS 注释、带单位的中文字面量还是非法 import。
                    lines = (merged or "").splitlines()
                    head = ((snippet or "").strip().splitlines() or [""])[0][:80]
                    hit = re.search(r"第\s*(\d+)\s*行", error)
                    detail = ""
                    if hit:
                        no = int(hit.group(1))
                        if 1 <= no <= len(lines):
                            detail = "，出错行：%s" % lines[no - 1].strip()[:80]
                    error = "%s（产出首行：%s%s）" % (error, head, detail)
                    self._agent_log(node["id"], "· 语法检查未通过：%s%s" % (head, detail))
                if (not error and task.get("project_type") == "frontend_static"
                        and rel.replace("\\", "/").startswith("src/modules/")
                        and rel.lower().endswith((".js", ".mjs"))):
                    error = _javascript_module_runtime_error(target, merged)
                if (not error and task.get("project_type") == "frontend_static"
                        and re.search(r"(?i)\b(?:fastapi|flask|django|sqlalchemy)\b|"
                                      r"(?:^|/)src/api/|\.py\b", merged)):
                    error = "技术栈不一致：纯前端任务不得生成 Python/FastAPI 后端代码"
                if not error:
                    break
            else:
                snippet = ""
            if not snippet or error:
                failed.append({"index": i, "path": rel, "error": error or "没有产出"})
                self._agent_log(node["id"], "✗ %s：%s" % (step.get("title") or rel, error or "没有产出"))
                continue
            # 与上一次逐字相同 = 同一上下文下的重复答案，再写一遍只是浪费一次重试。
            # 先换整文件重写（不同 prompt、不同温度），仍然相同就明确升级，不再假装重试。
            digest = hashlib.sha1(snippet.encode("utf-8")).hexdigest()
            stall_key = (self.run.get("run_id") or "", node["id"], i)
            previous_digest = self._step_digests.get(stall_key)
            if previous_digest and digest == previous_digest:
                current_text = _read_text(target) or ""
                if snippet == current_text:
                    self._agent_log(node["id"], "· 本步骤生成内容与当前文件一致，无需改动，继续")
                    self._step_digests[stall_key] = digest
                    continue
                self._agent_log(node["id"], "· 本步骤输出与上次逐字相同，改为整文件重写")
                try:
                    snippet = _generate_step_code(
                        task, step, rel, ai_id, prior="", mode="file",
                        workspace=self.run.get("workspace"),
                        design_context=design_context,
                        previous=snippet,
                        feedback="上一次的输出被判定为无效（与失败那一轮逐字相同）。"
                                 "不要重复同样的写法，换一种实现思路，并直接给出整个文件的完整源码。"
                                 + (("\n失败现场与人工要求（必须落实）：\n" + retry_context)
                                    if retry_context else ""),
                        temperature=0.8)
                except Exception as exc:
                    snippet, error = "", str(exc)[:200]
                snippet = _auto_import(snippet, rel, index) if snippet else ""
                if snippet and not error:
                    error = _syntax_error(rel, snippet)
                if error or not snippet:
                    failed.append({"index": i, "path": rel, "error": error or "重写没有产出"})
                    self._agent_log(node["id"], "✗ %s：%s" % (
                        step.get("title") or rel, error or "重写没有产出"))
                    continue
                digest = hashlib.sha1(snippet.encode("utf-8")).hexdigest() if snippet else ""
                base = ""      # 整文件重写：不追加到旧内容后面
                if not snippet or digest == previous_digest:
                    return AgentResult.failure(make_error(
                        "E-STALL",
                        "子步骤 %d（%s）连续重试仍输出逐字相同的代码：模型在当前上下文下"
                        "已经给不出新实现。请换一个模型，或把该子步骤拆得更小后再试"
                        % (i + 1, rel),
                        gate={"format": "fail", "compile": "skip",
                              "review": "skip", "human": "skip"}))
            self._step_digests[stall_key] = digest
            old = _read_text(target) or ""
            if old:
                snap = _history_version_path(self.run.get("run_id") or "", round_no, rel)
                if snap:
                    _write_text(snap, old)
            # 整文件交付：模型输出就是目标文件的完整内容，不能再追加到旧内容后面。
            merged = snippet
            if not _write_text(target, merged):
                failed.append({"index": i, "path": rel, "error": "写入失败"})
                continue
            start = 1
            end = len(snippet.strip("\n").splitlines())
            state.append({"index": i, "title": step.get("title") or "",
                          "file": rel, "status": "draft", "start": start, "end": end,
                          "lines": end - start + 1, "code": snippet,
                          "feedback": "", "feedback_history": []})
            loc += end - start + 1
            if rel not in written:
                written.append(rel)
            for sym in (symbol_index.split_symbols(snippet, rel).get("symbols") or []):
                if sym.get("name"):
                    index.setdefault(str(sym["name"]), rel)
            self._agent_log(node["id"], "✓ 子步骤 %d 已写入 %s（第 %d-%d 行）"
                            % (i + 1, rel, start, end))
        if not state:
            why = failed[0]["error"] if failed else "没有产出"
            return AgentResult.failure(make_error("E-FORMAT", "代码生成失败：%s" % why))
        if failed:
            why = "；".join("%s：%s" % (item.get("path"), item.get("error"))
                            for item in failed[:4])
            return AgentResult.failure(make_error(
                "E-FORMAT", "实现任务有 %d 个子步骤未完成，拒绝把部分代码标为成功：%s"
                % (len(failed), why)))
        return AgentResult.success({
            "artifact": "code-result-v1",
            "loc": loc,
            "files": written,
            "steps": state,
            "failed": failed,
        })
    def _run_agent(self, node_id, token, ctx):
        """线程池工作线程：只执行，不改引擎状态，结果丢进队列。"""
        contract_data = ctx.get("contract") or self.run.get("contract") or {}
        ctask = (contract_mod.task_for_node(
            contract_data, ctx["node"], ctx.get("task")) if contract_data else None)
        if ctask:
            # 合同是任务的权威来源；软模式下也不能让旧运行里的 task.files /
            # task.acceptance 继续覆盖已冻结契约，否则种子任务会继续写根目录别名。
            ctx = dict(ctx)
            ctx["contract"] = contract_data
            ctx["contract_task"] = ctask
            ctx["task"] = contract_mod.scoped_task(
                ctx.get("task") or {}, contract_data, ctask)
        try:
            if ctx.get("fault"):
                result = AgentResult.failure(ctx["fault"])
            elif ctx.get("agent") == "review":
                result = self._run_ai_review(ctx)
            elif ctx["node"].get("kind") == "verification" and ctx.get("agent") != "tool":
                result = self._mock_test_unit(ctx)
            elif ctx.get("agent") == "design" and ctx.get("task"):
                result = self._run_design_task(ctx)
            elif ctx.get("agent") == "tool":
                result = self._run_tool_agent(ctx)
            elif ctx.get("agent") == "codegen":
                result = self._run_codegen(ctx)
            else:
                agent = AGENTS.get(ctx.get("agent") or "mock") or AGENTS["mock"]
                result = agent.run(ctx["node"], ctx)
            if not isinstance(result, AgentResult):
                result = AgentResult.failure(
                    make_error("E-AGENT", "执行器返回了非法结果类型"))
            if (isinstance(result, AgentResult) and result.ok
                    and str(ctx["node"].get("out_schema") or "") == "prd-v1"):
                conflicts = contract_mod.prd_contract_conflicts(
                    result.output or {}, ctx.get("contract"))
                if conflicts:
                    reason = ("PRD/验收与冻结契约冲突：" +
                              "；".join(conflicts[:6]))
                    result = AgentResult.failure(
                        make_error("PRD_CONTRACT_CONFLICT", reason),
                        dict(result.output or {}))
            if (isinstance(result, AgentResult) and result.ok
                    and self._node_kind(ctx["node"]) in (
                        "implementation", "api", "data", "assembly", "contract")):
                ws_dir = (ctx.get("workspace") or self.run.get("workspace") or "")
                task = ctx.get("task") or self._task_of(ctx["node"]) or {}
                if ws_dir and str(task.get("module_id") or "").strip():
                    missing_api = test_unit.design_public_api_problems(ws_dir, task)
                    undeclared_calls = test_unit.implementation_public_api_call_problems(
                        ws_dir, task)
                    if missing_api or undeclared_calls:
                        parts = []
                        if missing_api:
                            parts.append("实现未落地设计 public_api："
                                         + "；".join(missing_api[:8]))
                        if undeclared_calls:
                            parts.append("接口层调用了设计未声明的入口："
                                         + "；".join(undeclared_calls[:8]))
                        reason = ("；".join(parts) +
                                  "。请补齐这些导出的函数/类/异常/常量，并让接口层只调用"
                                  "设计公开入口后重新完成；"
                                  "不要通过删改设计或测试来绕过。")
                        result = AgentResult.failure(
                            make_error("E-FORMAT", reason),
                            dict(result.output or {}))
                smoke_task = ctx.get("task") or self._task_of(ctx["node"]) or {}
                if (isinstance(result, AgentResult) and result.ok and ws_dir
                        and str(smoke_task.get("part") or "") == "integrate"):
                    smoke = test_unit.startup_smoke_problems(
                        ws_dir, smoke_task,
                        self.run.get("contract") or ctx.get("contract") or {})
                    if smoke:
                        reason = ("启动冒烟未通过：%s。请按契约补齐可导入的应用入口、"
                                  "启动命令与启动脚本后重新完成；不要删除入口或改写契约绕过。"
                                  % "；".join(smoke[:6]))
                        result = AgentResult.failure(
                            make_error("E-FORMAT", reason),
                            dict(result.output or {}))
                if (isinstance(result, AgentResult) and result.ok and ws_dir
                        and str(smoke_task.get("part") or "") == "integrate"):
                    frontend = contract_mod.frontend_contract_problems(
                        ws_dir, self.run.get("contract") or ctx.get("contract") or {})
                    if frontend:
                        reason = ("静态前端未满足契约必填字段：%s。请在 static 前端的表单和"
                                  "请求体中补齐这些字段，字段名与契约验收一致；不要通过改契约"
                                  "或降低验收绕过。" % "；".join(frontend[:6]))
                        result = AgentResult.failure(
                            make_error("E-FORMAT", reason),
                            dict(result.output or {}))
            if (isinstance(result, AgentResult) and result.ok
                    and self._node_kind(ctx["node"]) in (
                        "implementation", "api", "data", "assembly", "contract",
                        "foundation")):
                ws_dir = (ctx.get("workspace") or self.run.get("workspace") or "")
                seed_task = ctx.get("task") or self._task_of(ctx["node"]) or {}
                if ws_dir and str(seed_task.get("part") or "") == "seed":
                    seed_problems = contract_mod.seed_data_problems(
                        ws_dir, self.run.get("contract") or ctx.get("contract") or {})
                    if seed_problems:
                        reason = ("固定数据不符合规格契约：%s。请按规格固定数据重新生成 "
                                  "data 目录下的 JSON 文件，不要修改契约或减少验收。"
                                  % "；".join(seed_problems[:8]))
                        result = AgentResult.failure(
                            make_error("E-FORMAT", reason),
                            dict(result.output or {}))
        except Exception as exc:                    # 执行器异常不应拖垮调度线程
            result = AgentResult.failure(
                make_error("E-AGENT", "执行器异常：%s" % exc))
        self._results.put((node_id, token, result))

    def _mock_test_unit(self, ctx):
        """模拟模式也保留“生成/审查/执行”的可观察状态，不伪造工具执行。"""
        node = ctx["node"]
        task = ctx.get("task") or node
        criteria = test_unit.acceptance_spec(task)
        phase = node.get("test_phase") or "generate"
        if phase != "approved":
            files = [str(path) for path in (task.get("files") or []) if str(path).endswith(".py")]
            if not files:
                files = ["tests/test_%s.py" % re.sub(
                    r"[^a-z0-9]+", "_", str(task.get("module") or "unit").lower()).strip("_")]
            cases = []
            for index, item in enumerate(criteria, 1):
                cases.append({
                    "acceptance_id": item["id"],
                    "case_id": "test_ac%d_mock" % index,
                    "file": files[0],
                })
            code = "\n".join(
                ["# acceptance: %s" % item["id"]
                 + "\ndef test_ac%d_mock():\n    assert True\n" % index
                 for index, item in enumerate(criteria, 1)]
            ) or "def test_mock_smoke():\n    assert True\n"
            # 模拟模式也要落 staging：结构一致，后续环境预检/报告链路才有对象可扫
            stage_rel = ""
            workspace = ctx.get("workspace") or ""
            if workspace:
                try:
                    stage_path = test_unit.stage_dir(
                        workspace, node.get("id"), int(ctx.get("attempt") or 0) + 1)
                    target = os.path.join(stage_path, *files[0].replace("\\", "/").split("/"))
                    os.makedirs(os.path.dirname(target), exist_ok=True)
                    with open(target, "w", encoding="utf-8", newline="\n") as stream:
                        stream.write(code)
                    stage_rel = os.path.relpath(
                        stage_path, os.path.abspath(workspace)).replace("\\", "/")
                    self._agent_log(node.get("id"), "文件已写入 staging 路径：%s" % target)
                except Exception as exc:
                    self._agent_log(node.get("id"), "⚠ 写 staging 失败：%s" % exc)
            return AgentResult.success({
                "artifact": "test-v1",
                "summary": "模拟生成 %d 条占位测试（未执行真实产品，不代表验收通过）"
                           % len(cases),
                "passed": 0,
                "total": len(cases),
                "mock": True,
                "runtime_verified": False,
                "files": [],
                "test_files": files,
                "test_stage": stage_rel,
                "staged_code": [{"path": files[0], "code": code}],
                "acceptance_map": {files[0]: [
                    {"case_id": item["case_id"],
                     "acceptance_ids": [item["acceptance_id"]],
                     "line": 2 + (index * 3)}
                    for index, item in enumerate(cases)
                ]},
                "acceptance": criteria,
                "uncovered_acceptance": [],
                "generation_notes": "模拟模式：代码仅用于审查界面演示，审批后才生成测试报告",
            })
        cases = []
        for index, item in enumerate(criteria, 1):
            cases.append({
                "id": "test_ac%d_mock" % index,
                "case_id": "test_ac%d_mock" % index,
                "acceptance_id": item["id"],
                # 模拟执行没有跑任何真实测试：不写入 passed，避免把占位结果
                # 算成验收覆盖或真实 pytest 通过。
                "status": "skipped",
                "file": str((task.get("files") or ["tests/test_unit.py"])[0]),
                "detail": "模拟模式：未执行真实测试，结果仅供界面演示",
            })
        report = test_unit.build_report(
            task, cases,
            extra={"execution": {
                "kind": "mock", "runner": "mock", "mock": True,
                "demo": False, "real_tests": False,
                "runtime_verified": False, "executed_cases": 0,
            }})
        report_path = ""
        workspace = ctx.get("workspace") or ""
        if workspace:
            try:
                test_unit.write_report(workspace, report, node={"id": node.get("id")})
                report_path = test_unit.report_path(workspace, {"id": node.get("id")})
                self._agent_log(node.get("id"), "结构化报告：" + report_path)
            except Exception as exc:
                self._agent_log(node.get("id"), "⚠ 写测试报告失败：%s" % exc)
        return AgentResult.success({
            "artifact": "test-v1",
            "summary": "模拟模式：未执行真实测试（%d 条验收待真实验证）" % len(cases),
            "passed": 0,
            "total": len(cases),
            "failed": 0,
            "skipped": len(cases),
            "collect_errors": 0,
            "mock": True,
            "runtime_verified": False,
            "files": [],
            "test_files": ctx.get("test_files") or [],
            "test_report": report,
            "test_report_path": report_path,
            "uncovered_acceptance": [item["id"] for item in criteria],
            "error_code": "",
        })

    def _drain_results(self):
        """调度线程回收结果；过期结果（已取消/超时/重试）按 token 丢弃。"""
        # 先把工作线程攒下的执行日志并入节点（工具调用的每一步都能在界面上看到）
        while True:
            try:
                entry = self._log_q.get_nowait()
            except queue.Empty:
                break
            if len(entry) == 3:
                node_id, token, message = entry
            else:
                node_id, message = entry
                token = None
            node = self.run["nodes"].get(node_id)
            if node is not None:
                if token is not None and node.get("exec_token") != token:
                    continue  # 已取消/超时/重试的旧执行留下的日志
                node.setdefault("logs", []).append(message)
                if node.get("executing"):
                    node["exec_activity_at"] = self.run["elapsed"]
        while True:
            try:
                node_id, token, result = self._results.get_nowait()
            except queue.Empty:
                return
            n = self.run["nodes"].get(node_id)
            if not n or not n.get("executing") or n.get("exec_token") != token:
                continue
            n["executing"] = False
            n.pop("exec_token", None)
            n.pop("exec_started", None)
            n.pop("exec_activity_at", None)
            if n["status"] != "RUNNING":
                continue
            self._sync_running_durations()
            n["finished_at"] = round(self.run["elapsed"], 2)
            n["attempts"][-1]["ended"] = round(self.run["elapsed"], 2)
            self._apply_agent_result(n, result)

    def _exec_time_limit(self, n):
        """节点执行看门狗时限（秒）。

        测试节点分阶段：生成阶段模型要写整份测试，耗时远大于跑测试；
        此时套 test_timeout（默认 60s）会把正常生成杀掉。执行已审核测试
        （test_phase=approved）才是真正的跑测试，用 test_timeout。
        """
        if n.get("kind") == "verification":
            limit = float(n.get("test_timeout") or 60) + 5
            if (n.get("test_phase") or "") == "generate":
                limit = max(limit, float(n.get("timeout") or GEN_TIMEOUT_DEFAULT))
            return limit
        return float(
            n.get("timeout")
            or SETTINGS.data.get("timeout")
            or EXEC_TIMEOUT_DEFAULT
        )

    def _check_exec_timeouts(self):
        """按节点 timeout 判超时；线程杀不掉，但迟到结果会因 token 失效被丢弃。"""
        now = self.run["elapsed"]
        for n in list(self.run["nodes"].values()):
            if not n.get("executing"):
                continue
            limit = self._exec_time_limit(n)
            started = n.get("exec_started") or 0.0
            activity = n.get("exec_activity_at") or started
            total = now - started
            idle = now - activity
            if n.get("kind") == "verification":
                exceeded = total > limit
                shown = limit
            else:
                # 编码/评审 Agent 的 timeout 是“单次模型调用/命令”的期限，不是整个
                # 节点的总预算：一次编码要多次调用模型并跑测试，按总时长杀会反复误杀
                # 正常执行。这里改成“最近有进展”的看门狗，并保留总时长硬上限。
                idle_limit = limit + 15.0
                # 180 秒是单次模型调用上限，一次编码可能连续调用多次模型并跑测试；
                # 总硬上限给足余量，真正兜底的是“最近无进展”的看门狗。
                hard_limit = max(limit * 6.0, limit + 600.0)
                exceeded = idle > idle_limit or total > hard_limit
                shown = hard_limit if total > hard_limit else idle_limit
            if not exceeded:
                continue
            n["executing"] = False
            n.pop("exec_token", None)
            n.pop("exec_started", None)
            n.pop("exec_activity_at", None)
            self._sync_running_durations()
            code = "FAILED_TIMEOUT" if n.get("kind") == "verification" else "E-TIMEOUT"
            error = make_error(code, "节点执行超过 %s 秒时限" % int(shown),
                               gate={"format": "skip", "compile": "skip", "review": "skip"})
            n["attempts"][-1]["result"] = "failed"
            n["attempts"][-1]["error_code"] = code
            n["gate"] = dict(error["gate"])
            self._emit("gate.result", n["id"], "%s 未通过（%s）" % (error["label"], error["code"]))
            if n.get("kind") == "verification":
                n["logs"].append("✗ 执行超时：超过 %s 秒" % int(limit))
            elif idle > idle_limit and total <= hard_limit:
                n["logs"].append("✗ 执行超时：超过 %s 秒没有新的进展" % int(idle_limit))
            else:
                n["logs"].append("✗ 执行超时：超过 %s 秒总时限" % int(hard_limit))
            if n.get("kind") == "verification":
                self._handle_test_failure(n, AgentResult.failure(error))
            else:
                self._fail(n, error)

    def _record_artifacts(self, n, output):
        """把节点真正落盘的文件登记到运行产物表，供界面查看与验收。"""
        output = output or {}
        files = output.get("files") or []
        ws_dir = self.run.get("workspace") or ""
        known = {a["path"]: a for a in (self.run.get("artifacts") or [])}
        for rel in files[:40]:
            full = os.path.join(ws_dir, str(rel).replace("/", os.sep)) if ws_dir else ""
            size = 0
            try:
                size = os.path.getsize(full) if full else 0
            except OSError:
                size = 0
            known[str(rel)] = {"path": str(rel), "bytes": size,
                               "node": n["id"], "task_id": n.get("task_id")}
        self.run["artifacts"] = sorted(known.values(), key=lambda a: a["path"])
        if files:
            self._emit("artifact.saved", n["id"], "产出 %d 个文件：%s"
                       % (len(files), "、".join(str(f) for f in files[:4])))
        if isinstance(output.get("passed"), int) and isinstance(output.get("total"), int):
            self._emit("test.result", n["id"], "测试 %d/%d 通过（%s）"
                       % (output["passed"], output["total"],
                          output.get("command") or "pytest"))
            failed = int(output.get("failed") or 0)
            n["logs"].append(
                "测试结果：%d/%d 通过%s · %s"
                % (output["passed"], output["total"],
                   ("（失败 %d）" % failed) if failed else "",
                   output.get("command") or ""))
            if output.get("output_tail"):
                n["logs"].append("测试输出尾部：" + str(output["output_tail"])[-600:])

    def _apply_agent_result(self, n, result):
        """把执行器结果落成节点状态：schema 校验 → 门禁 → 成功/失败迁移。"""
        role = n.get("role")

        if n.get("kind") == "verification" and n.get("test_phase") != "approved":
            if isinstance(result.output, dict) and isinstance(result.output.get("steps"), list):
                if result.output.get("steps"):
                    n["steps_state"] = result.output["steps"]
            if not result.ok:
                return self._handle_test_failure(n, result)
            passed, why = check_output_schema(n.get("out_schema"), result.output)
            if not passed:
                return self._handle_test_failure(
                    n, AgentResult.failure(make_error("FAILED_TEST", why)))
            output = result.output or {}
            n["output"] = output

            # 模拟模式只会生成 assert True 占位，绝不能当成已冻结的真实验收测试。
            if output.get("mock") or output.get("simulation"):
                n["test_phase"] = "mock"
                n["test_stage"] = output.get("test_stage") or ""
                n["test_files"] = list(output.get("test_files") or [])
                n["test_review"] = {
                    "status": "mock",
                    "comment": "模拟模式仅生成占位测试，未冻结、未执行真实测试",
                    "at": round(self.run.get("elapsed") or 0, 2),
                }
                n["gate"] = {"format": "pass", "compile": "skip",
                             "review": "skip", "human": "skip"}
                n["logs"].append("⚠ 模拟模式生成的占位测试不会冻结，也不代表验收通过")
                return self._succeed(n, "模拟测试生成（未冻结占位测试）")

            # 实现前冻结验收测试：把 staging 测试落到工作区并记录哈希，后续实现
            # 节点和回归节点只能读取它，不能修改断言迁就实现。
            if (self._task_of(n) or {}).get("testgen_only"):
                ws = self.run.get("workspace") or ""
                stage = str(output.get("test_stage") or "").strip()
                try:
                    if not ws or not stage or not os.path.isdir(stage):
                        raise ValueError("测试生成结果缺少可用的 staging")
                    frozen = test_unit.freeze_test_files(ws, stage, n)
                except (OSError, ValueError) as exc:
                    error = make_error(
                        "FAILED_TEST", "验收测试冻结失败：%s" % exc,
                        gate={"format": "pass", "compile": "skip",
                              "review": "fail", "human": "skip"})
                    error["retryable"] = False
                    self._mark_run_step(n, "failed", "验收测试冻结失败")
                    return self._handle_test_failure(n, AgentResult.failure(error))
                n["test_files"] = [item["path"] for item in frozen["files"]]
                n["frozen_tests"] = frozen["files"]
                n["test_phase"] = "frozen"
                # 冻结节点只负责生成测试，不能残留上一轮真实执行的失败报告。
                n["test_report"] = None
                n["test_report_path"] = ""
                n["test_review"] = {
                    "status": "frozen",
                    "comment": "验收测试已按规格冻结，后续实现不得改测试",
                    "at": round(self.run.get("elapsed") or 0, 2),
                }
                n["gate"] = {"format": "pass", "compile": "skip",
                             "review": "pass", "human": "skip"}
                n["attempts"][-1]["result"] = "success"
                self._mark_run_step(n, "done", "验收测试已冻结 %d 个文件" % len(frozen["files"]))
                n["logs"].append("✓ 验收测试已冻结：%s"
                                 % "、".join(item["path"] for item in frozen["files"]))
                return self._succeed(n, "验收测试已冻结")

            n["test_phase"] = "review"
            n["test_stage"] = output.get("test_stage") or ""
            n["test_report"] = None
            n["test_report_path"] = ""
            n["test_files"] = list(output.get("test_files") or [])
            n["uncovered_acceptance"] = list(output.get("uncovered_acceptance") or [])
            n["test_review"] = {"status": "pending", "comment": "", "at": None}
            n["gate"] = {"format": "pass", "compile": "skip",
                         "review": "pending", "human": "pending"}
            n["attempts"][-1]["result"] = "waiting_review"

            # 方案 A：生成后先在 staging 里真实执行一次。自测全绿就直接放行
            # （人工仍可打回重审）；自测红灯直接按测试失败处理去重写，
            # 不再把坏测试送进人工审查队列。模拟器的 assert True 占位测试
            # 不能当真实自测证据，绝不能自动放行。
            is_mock_tests = bool(output.get("mock") or output.get("simulation"))
            if is_mock_tests:
                n["logs"].append("⚠ 当前是模拟测试（assert True 占位），未验证任何真实产品行为")
                n["test_review"] = {"status": "pending",
                                    "comment": "模拟占位测试，不代表验收通过",
                                    "at": None}
            if self._auto_approve_setting() and not is_mock_tests:
                selftest = self._selftest_tests(n, output)
                if selftest is not None and selftest.get("ok"):
                    out = selftest.get("output") or {}
                    n["output"] = out
                    n["test_stage"] = out.get("test_stage") or n.get("test_stage")
                    self._store_test_result(n, out)
                    n["test_review"] = {
                        "status": "auto",
                        "comment": "staging 自测通过（%d/%d），自动放行"
                                   % (out.get("passed") or 0, out.get("total") or 0),
                        "at": round(self.run["elapsed"], 2),
                    }
                    n["gate"] = {"format": "pass", "compile": "skip",
                                 "review": "pass", "human": "auto"}
                    n["attempts"][-1]["result"] = "success"
                    self._mark_run_step(n, "done", "自测 %d/%d 通过" % (
                        out.get("passed") or 0, out.get("total") or 0))
                    n["logs"].append("✓ 自测通过（%d/%d），自动通过；可在详情里打回重审"
                                     % (out.get("passed") or 0, out.get("total") or 0))
                    self._emit("test.auto_approved", n["id"],
                               "自测 %d/%d 通过，自动放行"
                               % (out.get("passed") or 0, out.get("total") or 0))
                    return self._succeed(n, "测试自测通过并自动放行")
                if selftest is not None:
                    error = selftest.get("error") or {}
                    self._mark_run_step(n, "failed", "自测未通过：%s" % (
                        error.get("reason") or "测试自测未通过"))
                    return self._handle_test_failure(n, AgentResult.failure(
                        make_error(
                            error.get("code") or "FAILED_TEST",
                            error.get("reason") or "测试自测未通过",
                            gate={"format": "pass", "compile": "skip",
                                  "review": "fail", "human": "skip"}),
                        selftest.get("output")))
            n["logs"].append("→ 测试代码已写入 staging，等待人工审查")
            if n["uncovered_acceptance"]:
                n["logs"].append("⚠ 有未验证的验收条款：" +
                                 "、".join(n["uncovered_acceptance"]))
            self._set_status(n, "WAITING_REVIEW", "测试代码待审查")
            self.run["status"] = "WAITING_REVIEW"
            self._emit("test.review_requested", n["id"],
                       "%s：测试代码已生成，等待人工审查" % (n.get("name") or n["id"]))
            return

        if n.get("kind") == "verification" and n.get("test_phase") == "approved":
            if not result.ok:
                self._mark_run_step(n, "failed", "测试执行未通过")
                return self._handle_test_failure(n, result)
            output = result.output or {}
            passed, why = check_output_schema(n.get("out_schema"), output)
            if not passed:
                self._mark_run_step(n, "failed", "测试输出格式校验未通过")
                return self._handle_test_failure(
                    n, AgentResult.failure(make_error("FAILED_TEST", why)))
            report_path = str(output.get("test_report_path") or "").strip()
            if not report_path or not os.path.isfile(report_path):
                # 执行器自称成功但拿不出报告 = 假绿，下游评审会读到空
                error = make_error(
                    "FAILED_REPORT_MISSING",
                    "测试执行结束但没有产出结构化报告（test_report_path=%s）"
                    % (report_path or "空"),
                    gate={"format": "pass", "compile": "skip",
                          "review": "fail", "human": "skip"})
                error["retryable"] = False
                self._mark_run_step(n, "failed", "没有产出结构化测试报告")
                return self._handle_test_failure(n, AgentResult.failure(error))
            self._store_test_result(n, output)
            # 冻结测试任务直接进入执行阶段，不会经过“生成阶段”那次 output 写入；
            # 这里补记执行结果，否则节点 SUCCESS 却 output=None，下游评审读到空。
            n["output"] = output
            report = output.get("test_report") or n.get("test_report") or {}
            execution = report.get("execution") or {}
            if (output.get("mock") or execution.get("kind") == "mock"
                    or not report.get("runtime_verified")):
                if output.get("mock") or execution.get("kind") == "mock":
                    n["test_phase"] = "mock"
                    n["test_review"] = {
                        "status": "mock",
                        "comment": "模拟模式未执行真实测试，不代表验收通过",
                        "at": round(self.run.get("elapsed") or 0, 2),
                    }
                    n["logs"].append("⚠ 模拟测试未执行真实 pytest/node，报告按未验证处理")
                    n["gate"] = {"format": "pass", "compile": "skip",
                                 "review": "skip", "human": "skip"}
                    return self._succeed(n, "模拟测试（未验证，不代表验收通过）")
                error = make_error(
                    "FAILED_TEST",
                    "测试报告不是真实执行结果（runtime_verified=false），拒绝作为通过证据",
                    gate={"format": "pass", "compile": "skip",
                          "review": "fail", "human": "skip"})
                error["retryable"] = False
                self._mark_run_step(n, "failed", "报告不是真实测试执行结果")
                return self._handle_test_failure(n, AgentResult.failure(error, output))
            self._mark_run_step(n, "done", "测试执行 %s/%s 通过" % (
                output.get("passed") or 0, output.get("total") or 0))

        # Python 实现节点在交付成功前做一次本地接口静态检查，避免把
        # api 调用了不存在的 service 方法等问题拖到后续评审才暴露。
        # 仅扫描当前实现节点登记的文件，不触碰项目其它功能或文件。
        if result.ok and role == "coder":
            output = result.output or {}
            files = [str(path) for path in (output.get("files") or [])]
            workspace = self.run.get("workspace") or ""
            created = _ensure_python_packages(workspace, files) if workspace else []
            if created:
                self._agent_log(n.get("id"), "→ 自动补齐包标记：%s" % "、".join(created[:6]))
                output.setdefault("files", [])
                output["files"] = sorted(set(list(output.get("files") or []) + created))
            python_files = [path for path in files if path.lower().endswith(".py")]
            if workspace and python_files:
                import_scan = test_unit._missing_python_source_imports(
                    workspace, python_files)
                problems = (import_scan.get("test") or []) + (
                    import_scan.get("implementation") or [])
                unsafe = test_unit._unsafe_python_patterns(workspace, python_files)
                problems.extend(unsafe)
                if problems:
                    reason = "实现交付前静态检查未通过：" + "；".join(problems[:8])
                    self._agent_log(n.get("id"), "✗ " + reason)
                    result = AgentResult.failure(make_error(
                        "E-FORMAT", reason,
                        gate={"format": "pass", "compile": "fail",
                              "review": "skip", "human": "skip"}))

        if result.ok:
            passed, why = check_output_schema(n.get("out_schema"), result.output)
            if not passed:
                result = AgentResult.failure(make_error(
                    "E-FORMAT", why,
                    gate={"format": "fail", "compile": "skip", "review": "skip", "human": "skip"}))

        if result.ok:
            n["gate"] = {"format": "pass", "compile": "pass" if role == "coder" else "skip",
                         "review": "pass" if role in ("qa", "tester", "reviewer") else "skip",
                         "human": "skip"}
            n["output"] = result.output
            # 只有真正走了 AI 评审（review_agent 产出的报告）才算"AI 评审结论"；
            # 模拟执行器的占位产物不冒充评审报告，也不会触发人工关口
            ai_review_output = (self._is_code_review_node(n)
                                and str((result.output or {}).get("kind") or "")
                                == "ai-code-review")
            if ai_review_output:
                # 评审结论单独存一份：前端报告面板、证据接口、退回意见都读它
                n["ai_report"] = _clone(result.output)
                n["runtime_verified"] = bool(
                    (result.output or {}).get("runtime_verified", True))
                n["degraded_review"] = bool((result.output or {}).get("degraded"))
                verdict = str((result.output or {}).get("verdict") or "").lower()
                n["gate"] = {"format": "pass", "compile": "skip",
                             "review": "pass" if verdict == "pass" else "fail",
                             "human": "skip"}
                n["logs"].append("AI 评审结论：%s（%s 分）"
                                 % (verdict or "unknown",
                                    (result.output or {}).get("score")))
            n["attempts"][-1]["result"] = "success"
            n["logs"].append("✓ 输出通过 schema 校验（%s）" % n.get("out_schema", "default"))
            self._record_artifacts(n, result.output)
            if ai_review_output:
                report = n.get("ai_report") or {}
                self._emit("gate.result", n["id"], "AI 评审：%s"
                           % review_agent.digest(report, 2))
            else:
                self._emit("gate.result", n["id"], "格式门 / 编译门 / 评审门 全部通过")
            return self._succeed(n, "评审报告已产出，等待人工审核" if ai_review_output
                                 else "完成并通过质量门")

        error = result.error or make_error("E-AGENT", "执行器返回未知错误")
        # 集成节点（N44）以前落入通用 `_fail`，绕过 `_handle_test_failure`
        # 的集成测试修复/报告落盘/AC 归因逻辑；测试失败必须先走专用入口。
        if (n.get("kind") == "integration"
                and error.get("code") == "E-TEST-FAIL"):
            return self._handle_test_failure(n, result)
        failed_output = result.output or {}
        if isinstance(failed_output, dict) and failed_output.get("step_failed"):
            n["steps_state"] = failed_output.get("steps") or n.get("steps_state") or []
            n["step_resume"] = failed_output.get("failed_step")
            n["rework_context"] = str(error.get("reason") or "")
            if n.get("step_fail_step") != failed_output.get("failed_step"):
                # 换了一个子步骤失败时重新给该步骤独立的重试预算
                n["retry_count"] = 0
            n["step_fail_step"] = failed_output.get("failed_step")
            if error.get("code") not in ("E-QUOTA", "E-STALL"):
                error["retryable"] = True
        elif error.get("retryable"):
            # 非子步骤失败（如 E-FORMAT 静态检查/schema 门）也要把失败原因带进
            # 下一次重试：否则重试时 rework_required=False，工具选择会直接强制
            # finish，模型什么都不改，门禁原样再失败。
            reason_text = str(error.get("reason") or "").strip()
            if reason_text:
                n["rework_context"] = reason_text
                n["step_resume"] = None
        n["output"] = result.output or None
        n["attempts"][-1]["result"] = "failed"
        n["attempts"][-1]["error_code"] = error["code"]
        n["gate"] = dict(error.get("gate") or {})
        self._emit("gate.result", n["id"], "%s 未通过（%s）" % (error["label"], error["code"]))
        n["logs"].append("✗ %s 未通过：%s" % (error["label"], error["reason"]))
        return self._fail(n, error, result.output)

    def _auto_approve_setting(self):
        """方案 A 开关：默认开启；settings.json 写 test_auto_approve=false 可关闭。"""
        try:
            data = getattr(SETTINGS, "data", {}) or {}
            return bool(data.get("test_auto_approve", True))
        except Exception:
            return True

    def _selftest_tests(self, n, output):
        """生成后在 staging 里真实执行一次测试（方案 A 的自测）。

        自测通过：执行结果直接作为该节点正式结果，跳过人工审查（人工仍可打回）；
        自测失败：把 _materialize 临时写进工作区的测试文件恢复到自测前，
        交给 _handle_test_failure 走“重写测试/回退实现”的既有路径；
        自测本身异常（找不到 staging、执行器崩溃）：返回 None 退回人工审查，
        不能让自测把节点直接判死。
        """
        workspace = self.run.get("workspace") or ""
        stage = str(output.get("test_stage") or "")
        files = [str(item) for item in (output.get("test_files") or [])]
        if not workspace or not stage or not files:
            return None
        snapshot = test_unit._snapshot_test_files(workspace, files)
        self._agent_log(n["id"], "测试已生成，先在 staging 里真实执行一次（自测）")
        try:
            result = test_unit.execute_test_unit(
                workspace, stage, n, n.get("task") or {},
                timeout=n.get("test_timeout"))
        except Exception as exc:
            test_unit._restore_test_files(workspace, snapshot)
            n["logs"].append("自测执行异常（%s），转人工审查" % exc)
            return None
        out = result.get("output") or {}
        passed = int(out.get("passed") or 0)
        total = int(out.get("total") or 0)
        n["selftest"] = {
            "ok": bool(result.get("ok")),
            "passed": passed,
            "total": total,
            "error_code": str((result.get("error") or {}).get("code") or ""),
            "duration_ms": int(out.get("duration_ms") or 0),
            "at": round(self.run["elapsed"], 2),
        }
        if result.get("ok"):
            n["logs"].append("· 自测结果：%d/%d 通过" % (passed, total))
        else:
            test_unit._restore_test_files(workspace, snapshot)
            n["logs"].append(
                "· 自测未通过（%s）：%d/%d 通过，测试文件已从工作区撤回，"
                "进入重写/回退流程" % (n["selftest"]["error_code"] or "FAILED_TEST",
                                    passed, total))
        return result

    def _store_test_result(self, n, output):
        n["test_phase"] = "complete"
        env = output.get("env") or {}
        installed = env.get("installed") or []
        if installed:
            n["logs"].append("→ 已在工作区 .venv 自动安装：%s" % "、".join(installed))
        skipped = env.get("skipped") or []
        if skipped:
            n["logs"].append("→ .venv 里已存在，跳过安装：%s" % "、".join(skipped))
        if env.get("requirements"):
            n["logs"].append("→ 依赖记录：%s" % env["requirements"])
        n["test_files"] = list(output.get("test_files") or n.get("test_files") or [])
        n["test_report"] = output.get("test_report") or {}
        n["tested_candidate"] = output.get("candidate") or (
            n.get("test_report") or {}).get("candidate") or {}
        n["test_report_path"] = output.get("test_report_path") or ""
        n["uncovered_acceptance"] = list(output.get("uncovered_acceptance") or [])
        files = set(str(item) for item in (output.get("files") or []))
        files.update(n["test_files"])
        report_path = n.get("test_report_path") or ""
        workspace = self.run.get("workspace") or ""
        if report_path and workspace:
            try:
                rel = os.path.relpath(report_path, workspace)
                if not rel.startswith(".."):
                    files.add(rel.replace("\\", "/"))
            except ValueError:
                pass
        output["files"] = sorted(files)
        self._record_artifacts(n, output)

    def _mark_run_step(self, n, status, detail=""):
        """更新测试任务里最后一个“运行测试”子步骤的进度状态。"""
        state = n.get("steps_state")
        if not isinstance(state, list):
            return
        changed = False
        for item in state:
            if not isinstance(item, dict):
                continue
            if not str(item.get("acceptance_id") or "").strip():
                item["status"] = status
                if detail:
                    item["summary"] = str(detail)[:400]
                changed = True
        if changed:
            n["steps_state"] = state

    _FAILURE_PATH_RE = re.compile(
        r"(?<![\w/])((?:[A-Za-z0-9_.\-]+[\\/])*[A-Za-z0-9_.\-]+"
        r"\.(?:py|pyw|js|mjs|cjs|ts|tsx|jsx|json|html|css|sql|md|txt|yml|yaml|toml))")

    def _ancestor_nodes(self, n):
        """按依赖边向上收集祖先节点（近的在前），用于定位真正负责的实现节点。"""
        nodes = self.run.get("nodes") or {}
        seen, order, queue = set(), [], list(n.get("deps") or [])
        while queue:
            nid = queue.pop(0)
            if nid in seen or nid not in nodes:
                continue
            seen.add(nid)
            node = nodes[nid]
            order.append(node)
            queue.extend(node.get("deps") or [])
        return order

    def _node_owned_paths(self, node):
        """一个节点声明/产出过的文件路径（来自任务 files/steps 与节点产物）。"""
        task = self._task_of(node)
        paths = []
        for item in task.get("files") or []:
            if str(item or "").strip():
                paths.append(str(item).replace("\\", "/"))
        for step in task.get("steps") or []:
            if isinstance(step, dict) and str(step.get("file") or "").strip():
                paths.append(str(step["file"]).replace("\\", "/"))
        output = node.get("output")
        if isinstance(output, dict):
            for item in output.get("files") or []:
                path = item.get("path") if isinstance(item, dict) else item
                if str(path or "").strip():
                    paths.append(str(path).replace("\\", "/"))
        return paths

    def _rollback_owner_from_test_symbols(self, n, tail):
        """按失败测试函数实际引用的模块，定位对应的实现任务。

        pytest 的断言/返回值错误往往只显示测试文件行号（例如测试调用
        ``m5_service.checkin`` 后在测试里取字段失败），traceback 里不会出现
        实现文件路径。此时仅按文件路径匹配会落到 test 节点的默认 rollback_to
        （通常是 API 实现节点），反复修改并不拥有该 service 的节点。这里从
        失败测试函数的 import 别名与调用族解析它引用的真实模块文件，再与
        祖先实现节点声明的文件比对，把返工送回真正负责该模块的节点。
        """
        ws = self.run.get("workspace") or ""
        if not ws:
            return None
        failed = re.findall(
            r"(?m)^(?:FAILED|ERROR)\s+([^\s:]+\.py)::([\w\-]+)",
            str(tail or ""))
        if not failed:
            return None
        files = []
        for rel, _name in failed:
            if rel not in files:
                files.append(rel)
        names = {name for _rel, name in failed}
        candidates = [node for node in self._ancestor_nodes(n)
                      if node.get("kind") in ("implementation", "foundation")]
        if not candidates:
            return None

        def dotted(node):
            if isinstance(node, ast.Name):
                return [node.id]
            if isinstance(node, ast.Attribute):
                base = dotted(node.value)
                return base + [node.attr] if base else None
            return None

        def resolve_module(module):
            parts = [part for part in str(module or "").split(".") if part]
            for end in range(len(parts), 0, -1):
                base = "/".join(parts[:end])
                for rel_path in (base + ".py", base + "/__init__.py"):
                    if os.path.isfile(os.path.join(ws, *rel_path.split("/"))):
                        return rel_path
            return None

        referenced = set()
        for rel in files:
            path = os.path.join(ws, *rel.replace("\\", "/").split("/"))
            try:
                with open(path, encoding="utf-8") as stream:
                    tree = ast.parse(stream.read(), filename=rel)
            except (OSError, SyntaxError, UnicodeError):
                continue
            aliases = {}
            for item in ast.walk(tree):
                if isinstance(item, ast.ImportFrom):
                    for alias in item.names:
                        if alias.name == "*":
                            continue
                        aliases[alias.asname or alias.name] = (
                            (item.module + "." if item.module else "")
                            + alias.name)
                elif isinstance(item, ast.Import):
                    for alias in item.names:
                        if alias.asname:
                            aliases[alias.asname] = alias.name
                        else:
                            top = alias.name.split(".")[0]
                            aliases[top] = top
            funcs = {item.name: item for item in tree.body
                     if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef))}
            selected = [funcs[name] for name in names if name in funcs]
            if not selected:
                selected = [func for name, func in funcs.items()
                            if name.startswith("test")]
            for func in selected:
                for item in ast.walk(func):
                    parts = dotted(item)
                    if not parts or parts[0] not in aliases:
                        continue
                    module = aliases[parts[0]]
                    if len(parts) > 1:
                        module = module + "." + ".".join(parts[1:])
                    resolved = resolve_module(module)
                    if resolved:
                        referenced.add(resolved.lower())
        if not referenced:
            return None
        best, best_score = None, 0
        for candidate in candidates:
            owned = {item.lower().lstrip("./")
                     for item in self._node_owned_paths(candidate)}
            score = len(referenced & owned)
            if score > best_score:
                best, best_score = candidate, score
        return best

    def _rollback_owner_from_failed_acceptances(self, n, tail):
        """按失败测试名中的 AC 编号查找真正实现该类验收的模块节点。

        集成节点只拥有 tests/test_integration.py，断言失败（尤其是走 HTTP 的
        行为错误）在 traceback 中不会出现实现文件路径，也无法用测试导入符号
        定位模块。验收条款本身已经记录了 implemented_by_task_id，测试名
        又通常带 AC 编号（如 test_ac_m4_01_...），因此优先用这条确定性的
        规格→任务映射选择回退模块，而不是退回到装配节点反复重写外壳。
        """
        ws = self.run.get("workspace") or ""
        if not ws:
            return None
        failed = re.findall(
            r"(?m)^(?:FAILED|ERROR)\s+([^\s:]+\.py)::([\w\-]+)",
            str(tail or ""))
        if not failed:
            return None
        ac_ids = set()
        for _rel, name in failed:
            for match in re.finditer(
                    r"(?i)(?:^|_)ac_([a-z0-9]+)_(\d+)", name):
                ac_ids.add("AC-%s-%02d" % (match.group(1).upper(),
                                           int(match.group(2))))
        if not ac_ids:
            return None
        try:
            contract_data = contract_mod.load_contract(ws)
        except Exception:
            contract_data = None
        if not isinstance(contract_data, dict):
            return None
        tasks_by_id = {str(task.get("task_id") or task.get("id") or ""): task
                       for task in (contract_data.get("tasks") or [])
                       if isinstance(task, dict)}
        acceptance_by_id = {str(item.get("acceptance_id") or "").upper(): item
                            for item in (contract_data.get("acceptance") or [])
                            if isinstance(item, dict)}
        counts = {}
        for ac_id in ac_ids:
            item = acceptance_by_id.get(ac_id) or {}
            task_id = str(item.get("implemented_by_task_id") or "")
            if not task_id:
                continue
            counts[task_id] = counts.get(task_id, 0) + 1
        if not counts:
            return None
        ancestors = [node for node in self._ancestor_nodes(n)
                     if node.get("kind") in ("implementation", "foundation")]
        if not ancestors:
            return None
        for task_id in sorted(counts, key=lambda key: (-counts[key], key)):
            for node in ancestors:
                if str(node.get("task_id") or "") != task_id:
                    continue
                task = tasks_by_id.get(task_id) or {}
                if str(task.get("module_id") or ""):
                    return node
        return None

    def _rollback_target_for_failure(self, n, tail):
        """按失败现场出现的文件路径回退到真正负责它的实现/骨架节点。

        失败可能发生在测试节点，也可能发生在更下游的复核/集成节点；
        优先在 n 的祖先里找声明了该文件的实现节点，再退回声明的 rollback_to，
        最后取最近的实现节点。这样单文件项目/多实现节点项目都能落对人。
        """
        nodes = self.run.get("nodes") or {}
        text = str(tail or "")
        mentioned = {m.group(1).replace("\\", "/").lower()
                     for m in self._FAILURE_PATH_RE.finditer(text)}
        candidates = [node for node in self._ancestor_nodes(n)
                      if node.get("kind") in ("implementation", "foundation")]
        if mentioned:
            for node in candidates:
                for path in self._node_owned_paths(node):
                    low = path.lower().lstrip("./")
                    if low in mentioned or any(
                            item.endswith("/" + low) or item == low
                            for item in mentioned):
                        return node
        symbol_owner = self._rollback_owner_from_test_symbols(n, tail)
        if symbol_owner is not None:
            return symbol_owner
        acceptance_owner = self._rollback_owner_from_failed_acceptances(n, tail)
        if acceptance_owner is not None:
            return acceptance_owner
        mapped = nodes.get(n.get("rollback_to"))
        if mapped and mapped.get("kind") in ("implementation", "foundation"):
            return mapped
        for node in candidates:
            if node.get("kind") == "implementation":
                return node
        return candidates[0] if candidates else None

    def _propagate_failure_context(self, target, affected, context_text,
                                   kind, source_id, round_no=0):
        """把失败现场同步给同一模块的所有实现节点。

        回退通常重置整个下游链路，但只有回退目标自己拿到失败上下文时，
        同模块的 API 适配层/服务层虽然会重跑，却看不到真正失败的断言；
        重新生成的结果往往还是同一份，流程继续来回拉扯。这里按任务的
        module_id 做一次窄范围传播，只影响被重置的同模块实现节点。
        """
        module_id = str((self._task_of(target) or {}).get("module_id") or "")
        if not module_id or not context_text:
            return []
        delivered = []
        for node_id in sorted(affected):
            item = self.run["nodes"].get(node_id)
            if not item or item is target:
                continue
            if item.get("kind") not in ("implementation", "foundation"):
                continue
            task = self._task_of(item) or {}
            if str(task.get("module_id") or "") != module_id:
                continue
            item["rework_context"] = context_text
            item["rework"] = {
                "note": context_text[:200],
                "round": round_no,
                "kind": kind,
                "by": source_id,
                "at": round(self.run.get("elapsed") or 0.0, 2),
            }
            delivered.append(node_id)
        return delivered

    def _reset_rollback_nodes(self, target_id, test_node):
        """把回退目标及其全部下游重置为 PENDING，保留上游已完成结果。

        与 `_controlled_rollback` 相同的清理，但测试节点单独处理，
        避免同一轮里两边重复记状态。返回受影响的节点 id 集合。
        """
        affected = self._rollback_scope(target_id)
        affected.add(test_node["id"])
        for node_id in affected:
            item = self.run["nodes"].get(node_id)
            if not item:
                continue
            if item.get("executing") and item.get("attempts"):
                attempt = item["attempts"][-1]
                if attempt.get("result") == "running":
                    attempt["result"] = "invalidated"
                    attempt["ended"] = round(self.run.get("elapsed") or 0.0, 2)
                    attempt["error_code"] = "E-ROLLBACK"
            item["executing"] = False
            item.pop("exec_token", None)
            item.pop("exec_started", None)
            item["retry_count"] = 0
            item["gate"] = {}
            item["output"] = None
            item["remaining"] = 0.0
            item["steps_state"] = []
            item.pop("step_resume", None)
            item.pop("step_fail_step", None)
            item["started_at"] = None
            item["finished_at"] = None
            item["branch_taken"] = None
            if node_id != test_node["id"]:
                item["logs"] = item.get("logs") or []
                message = ("测试失败，回退后等待重新编码" if node_id == target_id
                           else "上游实现回退，等待重新执行")
                self._set_status(item, "PENDING", message)
        for edge in self.run.get("edges") or []:
            if edge.get("source") in affected:
                edge["active"] = True
        self.run["artifacts"] = [a for a in (self.run.get("artifacts") or [])
                                 if a.get("node") not in affected]
        return affected

    def _store_failed_test_output(self, n, output, error, run_id, attempt_no):
        """测试失败时先保存报告再回退/熔断。

        集成节点的测试命令由 ToolAgent 直接执行，失败 output 往往只有
        output_tail/通过数，没有 test_report；而回退会清空节点 output。
        不先在这里落盘，节点、人工重试和回退目标都只剩“退出码 1”。
        """
        if not isinstance(output, dict):
            return
        report = output.get("test_report")
        if not isinstance(report, dict) or not report:
            tail = str(output.get("output_tail") or output.get("output") or "")
            if not tail:
                return
            parsed = tool_agent.parse_test_output(tail)
            passed = int(output.get("passed") or parsed.get("passed") or 0)
            total = int(output.get("total") or parsed.get("total") or 0)
            cases = []
            seen = set()
            for line in tail.splitlines():
                match = re.match(
                    r"^(FAILED|ERROR)\s+(\S+)(?:\s+-\s+.*)?$", line.strip())
                if not match:
                    continue
                case_id = match.group(2)
                if case_id in seen:
                    continue
                seen.add(case_id)
                cases.append({
                    "case_id": case_id,
                    "file": case_id.split("::", 1)[0],
                    "status": "failed" if match.group(1) == "FAILED" else "error",
                })
            if not total and cases:
                total = len(cases)
            failed = max(0, total - passed)
            if total and not failed and cases:
                failed = len(cases)
            report = {
                "artifact": "test-v1",
                "run_id": run_id,
                "node_id": n.get("id"),
                "attempt": attempt_no,
                "summary": {"passed": passed, "failed": failed,
                            "skipped": 0, "collect_errors": 0},
                "cases": cases,
                "coverage": [],
                "uncovered_acceptance": [],
                "manual_pending": [],
                "command": str(output.get("command") or ""),
                "output_tail": tail[-8000:],
                "runtime_verified": True,
                "execution": {"kind": "real", "runner": "pytest",
                              "real_tests": True, "runtime_verified": True,
                              "mock": False, "demo": False,
                              "executed_cases": total},
                "error_code": str(error.get("code") or "FAILED_TEST"),
                "failure_signature": test_unit.normalize_signature(
                    tail, error.get("reason") or "测试未通过"),
            }
            output["test_report"] = report
            try:
                path = test_unit.write_report(
                    str(self.run.get("workspace") or ""), report, node=n)
                output["test_report_path"] = path
            except Exception:
                pass
        self._store_test_result(n, output)

    def _persist_node_report(self, n, report):
        """把本轮最终报告同步到节点字段并写盘。

        失败归因/测试自愈会继续修改 failure_owner、test_repairable 等字段，
        只更新 output 里的副本会让节点和报告文件停在旧归属。
        """
        if not isinstance(report, dict) or not report:
            return
        n["test_report"] = report
        try:
            n["test_report_path"] = test_unit.write_report(
                str(self.run.get("workspace") or ""), report, node=n)
        except Exception:
            pass

    def _handle_test_failure(self, n, result):
        error = result.error or make_error("FAILED_TEST", "测试单元执行失败")
        output = result.output or {}
        contract_data = (self.run.get("contract")
                         if CONTRACT_MODE == "strict" else None)
        ctask = (contract_mod.task_for_node(contract_data, n, self._task_of(n))
                 if contract_data else None)
        run_id = str(self.run.get("run_id") or "")
        attempt_no = len(n.get("attempts") or [])
        if isinstance(output, dict) and isinstance(output.get("test_report"), dict):
            output["test_report"].setdefault("run_id", run_id)
            output["test_report"].setdefault("node_id", n.get("id"))
            output["test_report"].setdefault("attempt", attempt_no)
        if isinstance(output, dict) and isinstance(output.get("steps"), list):
            if output.get("steps"):
                n["steps_state"] = output["steps"]
        # 集成测试节点自己刚写出的测试文件不是冻结验收契约。若失败是测试自己的
        # 接口假设/导入/语法错误，先让集成节点带失败现场重写测试，不能直接回退
        # 实现——否则 implementation 会被迫迎合测试臆造的方法，且 N44 永远没有
        # 机会修正自己的夹具。真正的实现缺陷仍走下面的 decision/rollback。
        integration_test_repair = False
        if n.get("kind") == "integration" and error.get("code") == "E-TEST-FAIL":
            early_report = output.get("test_report") if isinstance(output, dict) else None
            if not isinstance(early_report, dict):
                early_report = {}
            early_owner = str(early_report.get("failure_owner") or "")
            if early_owner != "implementation":
                early_parts = [test_unit.failure_context(output, self.run.get("workspace"))]
                early_parts.append(str((output or {}).get("output_tail") or ""))
                early_tail = "\n".join(part for part in early_parts if part)
                early_diag = test_unit.diagnose_failure(
                    error.get("code"), early_tail,
                    error.get("reason") or "", early_report)
                collection_or_fixture_error = bool(
                    re.search(r"(?m)^ERROR\s+tests/", early_tail))
                if (early_owner == "test" or collection_or_fixture_error
                        or str(early_diag.get("class") or "") in (
                            "INTERFACE_MISMATCH", "IMPORT_CONTRACT", "SYNTAX_ERROR",
                            "NO_TESTS", "TRUNCATED_OUTPUT")):
                    integration_test_repair = True
        # 演示/场景注入的 E-TEST-FAIL 代表验收未通过，应回退到失败文件真正的
        # 负责节点，而不是一律回退到声明装配节点；不能像普通测试执行错误一样
        # 送 TestGenAgent 重写。
        rollback_tail = (test_unit.failure_context(output, self.run.get("workspace"))
                         or str(error.get("reason") or "测试未通过"))
        # failure_context 有时只有断言片段，没有 pytest 的 FAILED 摘要；把本轮
        # 报告中的失败用例名补进去，失败回退才能按 test_ac_mX_NN 精确找到模块。
        rollback_report = (output.get("test_report")
                           if isinstance(output, dict) and isinstance(
                               output.get("test_report"), dict) else {})
        failed_names = []
        _task = self._task_of(n) or {}
        default_test_file = ""
        for _path in (_task.get("files") or []):
            text = str(_path or "").replace("\\", "/")
            if text.endswith(".py"):
                default_test_file = text
                break
        if not default_test_file and str(n.get("kind") or "") == "integration":
            default_test_file = "tests/test_integration.py"
        for case in (rollback_report.get("cases") or []):
            if not isinstance(case, dict):
                continue
            if str(case.get("status") or "").lower() not in ("failed", "error"):
                continue
            case_id = str(case.get("case_id") or case.get("name") or "")
            file_name = str(case.get("file") or "").replace("\\", "/")
            if not file_name:
                file_name = default_test_file
            if case_id and "::" not in case_id and file_name:
                failed_names.append("FAILED %s::%s" % (file_name, case_id))
        if failed_names:
            extra_names = [line for line in failed_names
                           if line not in rollback_tail]
            if extra_names:
                rollback_tail = (rollback_tail + "\n"
                                 + "\n".join(extra_names)).strip()
        # 集成测试自身的基础设施/夹具错误（service fixture 与固定端口重复启动、
        # Windows 直接调 bash）不是实现缺陷。先让集成节点带失败现场修复测试，
        # 否则会错误回退 M5/M6 实现，陷入“实现反复迎合错误测试”的循环。
        if (not integration_test_repair
                and str(n.get("kind") or "") == "integration"
                and str(error.get("code") or "") == "E-TEST-FAIL"):
            infra_problems = test_unit.integration_test_infrastructure_problems(
                self.run.get("workspace"), failed_names)
            if infra_problems:
                integration_test_repair = True
                infra_note = ("集成测试基础设施问题（需由集成测试节点先修复，"
                              "不要把实现回退给模块）：\n"
                              + "\n".join("- " + item for item in infra_problems))
                if isinstance(output, dict):
                    output["output_tail"] = (
                        str(output.get("output_tail") or "") + "\n"
                        + infra_note).strip()
                if isinstance(output, dict) and isinstance(
                        output.get("test_report"), dict):
                    output["test_report"]["failure_owner"] = "test"
                    output["test_report"]["test_repairable"] = True
                    output["test_report"]["test_repair_reason"] = (
                        "integration_test_infrastructure")
                rollback_tail = (rollback_tail + "\n" + infra_note).strip()
                n.setdefault("logs", []).append("· " + infra_note)
        # 集成测试还可能包含验收条款之外的补充测试（如种子数据自检）。
        # 它们失败时没有任何 AC 可以映射到实现任务，旧逻辑会兜底回退到
        # 装配节点，导致“测试/测试数据写错、装配反复重写”的死循环。
        # 如果一个失败用例都映射不到实现验收，先让集成节点带着完整失败
        # 现场修自己的测试；真正有 AC 归属的实现缺陷仍走回退。
        if (not integration_test_repair and str(n.get("kind") or "") == "integration"
                and str(error.get("code") or "") == "E-TEST-FAIL"):
            failed_test_names = re.findall(
                r"(?m)^(?:FAILED|ERROR)\s+\S+\.py::([\w\-]+)", rollback_tail)
            has_acceptance_name = any(
                re.search(r"(?i)(?:^|_)ac_[a-z0-9]+_\d+", name)
                for name in failed_test_names)
            if failed_test_names and not has_acceptance_name:
                integration_test_repair = True
        rollback_target = self._rollback_target_for_failure(n, rollback_tail)
        # 回退/测试自愈都会清空 n.output；先把失败报告与统计挂到节点并落盘，
        # 否则“测试失败但没有报告”会让重试证据、人工诊断和下游审核全是空的。
        self._store_failed_test_output(n, output, error, run_id, attempt_no)
        if not integration_test_repair and self._controlled_rollback(
                n, error, output, rollback_target):
            return
        code = error.get("code") or "FAILED_TEST"
        reason = error.get("reason") or "测试单元执行失败"
        # 带上工作区：失败现场会附带失败测试源码片段，实现节点返工时
        # 才能看到测试到底断言了什么，而不是只凭报错尾部整篇重生成。
        tail = test_unit.failure_context(output, self.run.get("workspace"))
        if not tail and code in ("FAILED_IMPORT", "FAILED_ASSERTION"):
            # 有些失败只带 reason（例如实现代码导入失败），没有 pytest 输出。
            tail = reason
        # TestGenAgent 没有产出合格测试时，本轮 output 里没有 test_report；
        # 不能沿用上一轮旧报告（那可能是冻结测试失败）来判定归属或冻结状态。
        testgen_failure = bool(
            code == "FAILED_TEST"
            and not output.get("test_report")
            and str(output.get("artifact") or "") == "test-v1"
            and (str(output.get("steps") or "").isdigit()
                 or "TestGenAgent" in reason
                 or "没有写入任何测试文件" in reason
                 or "没有生成合格" in reason
                 or "测试子步骤" in reason))
        report = output.get("test_report")
        if not report and not testgen_failure:
            old_report = n.get("test_report") or {}
            report = (old_report if contract_mod.fresh_report(
                old_report, run_id, str(n.get("id") or ""), attempt_no) else {})
        if not isinstance(report, dict):
            report = {}
        if integration_test_repair:
            report = dict(report)
            report.setdefault("artifact", "test-v1")
            report.setdefault("run_id", run_id)
            report.setdefault("node_id", n.get("id"))
            report.setdefault("attempt", attempt_no)
            report["failure_owner"] = "test"
            report["test_repairable"] = True
            report["test_repair_reason"] = "integration_test_interface"
            sig_text = (test_unit.failure_context(output, self.run.get("workspace"))
                        or (output or {}).get("output_tail") or "")
            report["failure_signature"] = str(
                report.get("failure_signature")
                or test_unit.normalize_signature(sig_text, error.get("reason") or ""))
            if isinstance(output, dict):
                output["test_report"] = report
        owner = "test" if testgen_failure else str(report.get("failure_owner") or "")
        category = (contract_mod.classify_failure(report, code)
                    if contract_data else "")
        if contract_data and not owner:
            if category == "TEST_ERROR":
                owner = "test"
            elif category == "IMPLEMENTATION_ERROR":
                owner = "implementation"
        _task = self._task_of(n) or {}
        if contract_data and owner == "test":
            # 冻结测试断言 HTTP 成功状态码时，traceback 往往只有测试帧；
            # 若期望值正是本模块路由在契约里声明的成功状态，而实现返回了
            # 另一个 2xx，应按契约归因实现，而不是把正确测试判成测试错误。
            status_evidence = contract_mod.contract_status_attribution(
                report, _task, contract_data)
            if status_evidence:
                owner = "implementation"
                report = dict(report)
                report["failure_owner"] = "implementation"
                report["owner_uncertain"] = False
                report["attribution"] = "contract_status"
                report["contract_status_assertion"] = status_evidence
                if isinstance(output, dict):
                    output["test_report"] = report
                n["logs"].append(
                    "· 契约状态断言归因：%s %s 期望 %s，实现返回 %s"
                    % ("/".join(status_evidence.get("methods") or []),
                       status_evidence.get("path"),
                       status_evidence.get("expected_status"),
                       status_evidence.get("actual_status")))
        retry_policy = ((ctask or {}).get("retry_policy") or {}) if contract_data else {}
        auto_limit = retry_policy.get("max_auto_retries")
        auto_limit = int(auto_limit) if auto_limit is not None else None
        same_limit = retry_policy.get("max_same_signature_attempts")
        same_limit = int(same_limit) if same_limit is not None else 3
        signature = test_unit.normalize_signature(
            report.get("failure_signature") or tail or reason, reason)
        diag = test_unit.diagnose_failure(code, tail, reason, report)
        # 冻结测试是只读契约。只有实现前、尚未冻结的测试生成任务还能按真实
        # 接口重写；冻结后的任务无论入口猜错还是测试自身有错，都不自动重写。
        frozen_locked = bool(_task.get("test_frozen")
                             and not _task.get("testgen_only"))
        # Frozen tests remain read-only during ordinary assertion failures, but
        # an import of a handler that the module never exposed is a test
        # generation error. Invalidate that frozen test node once and regenerate
        # from the implementation's real API, without rewriting implementation.
        if (frozen_locked and owner == "test"
                and test_unit.is_entrypoint_failure_repairable(
                    code, signature, "\n".join([tail, reason]))):
            source = self._testgen_source_for(n)
            if source is not None:
                repairs = int(source.get("frozen_entrypoint_repairs") or 0)
                if repairs < 1:
                    source_id = str(source.get("id") or "")
                    ok, why = self.regenerate_frozen_tests(source_id)
                    if ok:
                        source = self.run["nodes"].get(source_id) or source
                        source["frozen_entrypoint_repairs"] = repairs + 1
                        source.setdefault("logs", []).append(
                            "↻ 冻结测试与实现接口不匹配，已按当前实现重新生成（自动 %d/1）"
                            % (repairs + 1))
                        n["failure_route"] = {
                            "action": "regenerate_tests",
                            "reason": "frozen_interface_mismatch",
                            "owner": "test",
                            "category": category,
                            "signature": signature,
                            "message": "冻结测试与实现接口不匹配，按真实实现重新生成测试",
                            "at": round(self.run.get("elapsed") or 0, 2),
                        }
                        self._emit("test.regenerated", source_id,
                                   "冻结测试与实现接口不匹配，已自动作废并按实现重新生成")
                        self.persist()
                        return
        # 冻结验收测试如果是“猜错了公开入口/启动脚本”（例如测试假设模块暴露
        # app/client/create_app，而真实实现暴露 handler 或 create_api），属于
        # 测试生成错误，只在测试尚未冻结时按真实接口重写并重新冻结；不能
        # 永远卡在人工，也不能在冻结后反复改测试制造死循环。
        if (not frozen_locked and owner == "test"
                and not report.get("test_repairable")
                and test_unit.is_entrypoint_failure_repairable(
                    code, signature, "\n".join([tail, reason]))):
            report = dict(report)
            report["test_repairable"] = True
            report["test_repair_reason"] = "entrypoint_mismatch"
            if isinstance(output, dict) and isinstance(output.get("test_report"), dict):
                output["test_report"] = report
            n["logs"].append(
                "↻ 冻结测试入口假设与真实接口不一致，允许按真实接口重写并重新冻结")
        n["diagnosis"] = diag
        n["attempts"][-1]["diagnosis"] = diag
        if category:
            n["attempts"][-1]["failure_category"] = category
            n["logs"].append("· 契约失败分类：" + category)
        history = n.setdefault("failure_owner_history", [])
        history.append({
            "owner": owner or "unknown",
            "category": category,
            "error_code": code,
            "signature": signature,
            "at": round(self.run["elapsed"], 2),
        })
        n["attempts"][-1]["result"] = "failed"
        n["attempts"][-1]["error_code"] = code
        n["gate"] = {"format": "pass", "compile": "skip",
                     "review": "fail", "human": "skip"}
        n["output"] = output
        n["message"] = "%s：%s" % (diag["title"], signature)
        n["logs"].append("· 问题类型：%s（%s）" % (diag["title"], diag["class"]))
        if diag.get("evidence"):
            n["logs"].append("· 证据：" + diag["evidence"])
        n["logs"].append("· 建议：" + diag["advice"])
        n["logs"].append("✗ %s：%s" % (
            AGENT_ERR.get(code, {}).get("label", code), signature))
        if n.get("test_report_path"):
            n["logs"].append("结构化报告：" + n["test_report_path"])
        self._emit("test.failed", n["id"], "%s：%s" % (code, signature))

        owner_uncertain = bool(report.get("owner_uncertain"))
        # 冻结测试不再有任何自动重写路径；保留函数参数以兼容旧调用方。
        frozen_repairable = False
        entrypoint_repair = False
        rollback_target = self._rollback_target_for_failure(n, rollback_tail or tail)
        rollback_limit = int(test_unit.DEFAULT_MAX_ROLLBACKS
                             if n.get("max_rollbacks") is None
                             else n.get("max_rollbacks"))
        if auto_limit is not None:
            rollback_limit = min(rollback_limit, auto_limit)
        test_limit = auto_limit if auto_limit is not None else 2
        self._persist_node_report(n, report)
        # 人工重试不抹掉累计回退历史，只把预算起点前移；策略判断使用本轮
        # 人工介入之后的回退次数。
        budget_floor = int(n.get("rollback_budget_floor") or 0)
        rollback_used = max(0, int(n.get("rollback_count") or 0) - budget_floor)
        decision = failure_policy.decide_test_failure(
            error_code=code,
            category=category,
            owner=owner,
            owner_uncertain=owner_uncertain,
            frozen_locked=frozen_locked,
            frozen_repairable=frozen_repairable,
            entrypoint_repair=entrypoint_repair,
            diag_class=str(diag.get("class") or ""),
            diag_title=str(diag.get("title") or ""),
            signature=signature,
            history=history,
            same_limit=same_limit,
            test_retries=int(n.get("test_gen_retries") or 0),
            test_limit=test_limit,
            rollbacks=rollback_used,
            rollback_limit=rollback_limit,
            rollback_target=str((rollback_target or {}).get("id") or ""),
            frozen_repairs=int(n.get("frozen_entrypoint_repairs") or 0),
        )
        n["failure_route"] = {
            "action": decision.get("action"),
            "reason": decision.get("reason"),
            "owner": decision.get("owner") or owner or "unknown",
            "category": category,
            "signature": signature,
            "same_count": decision.get("same_count", 0),
            "message": decision.get("message") or "",
            "at": round(self.run.get("elapsed") or 0, 2),
        }

        if decision.get("action") == "human":
            reason_code = str(decision.get("reason") or "")
            message = str(decision.get("message") or n.get("message")
                          or "需要人工处理")
            if reason_code != "environment":
                n["message"] = message
                n["logs"].append(("✗ " if decision.get("circuit") else "? ")
                                 + message)
            if reason_code not in ("environment", "rollback_limit",
                                   "no_rollback_target") and decision.get("gate"):
                n["gate"] = decision["gate"]
            if decision.get("restore_approved") and frozen_locked:
                n["test_phase"] = "approved"
            if decision.get("test_retries") is not None:
                n["test_gen_retries"] = int(decision["test_retries"])
            if decision.get("rollbacks") is not None:
                n["rollback_count"] = budget_floor + int(decision["rollbacks"])
            n.pop("frozen_repair_pending", None)
            self._set_status(n, "WAITING_HUMAN",
                             message if reason_code != "environment"
                             else n.get("message") or message)
            self.run["status"] = "WAITING_HUMAN"
            if decision.get("circuit"):
                event = "test.circuit_open"
            elif reason_code == "frozen_unattributable":
                event = "test.frozen_review"
            else:
                event = "human.escalated"
            self._emit(event, n["id"], message)
            return

        if decision.get("action") == "test_rewrite":
            retries = int(decision.get("test_retries") or 0)
            n["test_gen_retries"] = retries
            n["rework_context"] = tail
            n.setdefault("test_gen_history", []).append({
                "count": retries,
                "error_code": code,
                "signature": signature,
                "context": tail,
                "at": round(self.run.get("elapsed") or 0, 2),
            })
            step_index = self._test_failure_step_index(n, output, tail)
            if step_index is not None:
                n["step_resume"] = step_index
                n["step_fail_step"] = step_index
            else:
                n.pop("step_resume", None)
                n.pop("step_fail_step", None)
            n["test_phase"] = "generate"
            n["test_stage"] = ""
            n["test_review"] = {
                "status": "retry", "comment": signature,
                "at": round(self.run.get("elapsed") or 0, 2),
            }
            n["logs"].append(
                "↻ 只退回 TestGenAgent 重写测试（%d/%d），错误签名：%s"
                % (retries, test_limit, signature))
            self._set_status(n, "PENDING", "等待按失败现场重写测试")
            self._emit("test.rework", n["id"],
                       "测试代码错误，只重写测试并携带真实失败现场：" + signature)
            return

        rollbacks = int(decision.get("rollbacks") or 0)
        n["rollback_count"] = budget_floor + rollbacks
        record = {
            "count": rollbacks,
            "error_code": code,
            "reason": reason,
            "owner": decision.get("owner") or owner or "implementation",
            "signature": signature,
            "context": tail,
            "at": round(self.run.get("elapsed") or 0, 2),
        }
        n.setdefault("rework_history", []).append(record)
        target = rollback_target
        if target is None:
            message = "断言失败但找不到可回退的实现节点"
            n["message"] = message
            n["logs"].append("? " + message)
            self._set_status(n, "WAITING_HUMAN", message)
            self.run["status"] = "WAITING_HUMAN"
            self._emit("human.escalated", n["id"], message)
            return
        target["rework_context"] = tail
        impl_step = self._impl_step_for_failure(target, tail)
        saved_steps_state = (list(target.get("steps_state") or [])
                             if impl_step is not None else [])
        self._reset_rollback_nodes(target["id"], n)
        if impl_step is not None:
            target["step_resume"] = impl_step
            target["step_fail_step"] = None
            target["steps_state"] = saved_steps_state
        else:
            target.pop("step_resume", None)
            target.pop("step_fail_step", None)
        target.setdefault("logs", []).append(
            "↻ 测试失败，按失败现场（%s）回退到 %s 定向重写（%d/%d）"
            % (signature, target["id"], rollbacks, rollback_limit))
        target.setdefault("rework_history", []).append(
            dict(record, source_node=n["id"]))
        target["executing"] = False
        target.pop("exec_token", None)
        target.pop("exec_started", None)
        target["retry_count"] = 0
        target["output"] = None
        target["gate"] = {}
        target["finished_at"] = None
        target["started_at"] = None
        target["branch_taken"] = None
        self._set_status(target, "READY", "按测试失败现场定向重写")
        if frozen_locked:
            n["test_phase"] = "approved"
            n["test_review"] = {
                "status": "approved",
                "comment": "冻结测试固定不变，等待实现修复后重新执行",
                "at": round(self.run.get("elapsed") or 0, 2),
            }
        else:
            n["test_phase"] = "generate"
            n["test_stage"] = ""
        n["output"] = None
        n["steps_state"] = []
        n.pop("step_resume", None)
        n.pop("step_fail_step", None)
        self._set_status(
            n, "PENDING",
            "等待实现修复后重新执行冻结测试" if frozen_locked
            else "等待实现修复后重新生成测试")
        self._emit("test.rework", n["id"],
                   "断言失败，回退到实现节点 %s 并携带真实报错" % target["id"])
        self._sync_run_status()

    def _injected_failure(self, n):
        """演示/测试用故障注入：返回分类错误或 None。真实 Agent 错误由 Agent 自行返回。"""
        role = n.get("role")
        mode = self.run.get("fail_mode", "off")
        if mode in ("test", "test_persistent") and n.get("rollback_to"):
            if mode == "test":
                self.run["fail_mode"] = "off"
            return make_error(
                "E-TEST-FAIL", "验收用例失败：预期结果与实际结果不一致",
                gate={"format": "pass", "compile": "pass", "review": "fail"})
        if mode in ("timeout", "timeout_persistent") and role == "coder":
            if mode == "timeout":
                self.run["fail_mode"] = "off"
            timeout = n.get("timeout")
            return make_error("E-TIMEOUT",
                              "节点执行超过 %s 秒时限，模拟超时" % (timeout if timeout else "默认"),
                              gate={"format": "skip", "compile": "skip", "review": "skip"})
        if mode in ("single", "persistent") and role == "coder":
            if mode == "single":
                self.run["fail_mode"] = "off"
            return make_error("E-COMPILE", "src/login.py 第 42 行 NameError，依赖未解析",
                              gate={"compile": "fail"})
        # 演示模式只对模拟执行器生效：真实模型跑任务时不该被"故意失败一次"干扰
        if (self.run["demo"] and self.run.get("agent", "mock") == "mock"
                and n["id"] == self.run.get("demo_node")
                and len(n.get("attempts") or []) == 1):
            return make_error("E-FORMAT", "输出缺少必填字段 files[].sha256",
                              gate={"format": "fail"})
        return None

    def _evaluate_condition(self, n):
        if self.run["qa_mode"] == "pass":
            score = 88
        elif self.run["qa_mode"] == "fail":
            score = 72
        else:
            score = 72 if len(n["attempts"]) == 1 else 88
        expression = n.get("expression") or "qa_score >= 60"
        result = _eval_qa_expression(expression, score)
        n["branch_taken"] = "true" if result else "false"
        n["gate"] = {"review": "pass" if result else "fail"}
        n["output"] = {
            "qa_score": score,
            "expression": expression,
            "result": result,
            "blocking": [] if result else ["评分 %d 未满足阈值表达式 %s" % (score, expression)],
            "rubric_version": "v2",
        }
        n["logs"].append("→ 执行受限表达式：%s" % expression)
        n["logs"].append("→ 评分 qa_score = %d → %s" % (score, "TRUE（通过）" if result else "FALSE（未通过）"))
        if not result:
            # 硬门：质量门不通过不再走 false 分支，直接终止本次运行
            self._emit("branch.selected", n["id"],
                       "质量门评分 %d，未满足 %s，终止运行" % (score, expression))
            self._terminate_by_gate(n, score, expression)
            return
        n["attempts"][-1]["result"] = "success"
        for e in self.run["edges"]:
            if e["source"] == n["id"]:
                e["active"] = (e.get("label") == n["branch_taken"])
        self._emit("branch.selected", n["id"],
                   "质量门评分 %d，命中 TRUE 分支" % score)
        self._set_status(n, "SUCCESS", "判定完成 → TRUE 分支")
        return

    def _succeed(self, n, msg):
        self._clear_failure_state(n)
        self._set_status(n, "SUCCESS", msg)
        n["logs"].append("✓ 节点完成，耗时 %.1fs" % n["duration"])
        self._materialize(n)
        self._record_code_candidate(n)
        if self._review_required(n):
            self._open_review(n)
            self._auto_resolve_review(n)

    def _review_auto_approve_setting(self):
        try:
            data = getattr(SETTINGS, "data", {}) or {}
            return bool(data.get("review_auto_approve", True))
        except Exception:
            return True

    def _auto_approve_review(self, n):
        """评审通过时是否自动放行（保留给 per_feature 档的宽松开关）。"""
        if not self._review_auto_approve_setting() or not self._is_code_review_node(n):
            return False
        report = n.get("ai_report") or {}
        return str(report.get("verdict") or "").lower() == "pass"

    def _auto_review_full(self):
        """当前运行是否允许 AI 评审节点无人值守裁决。

        per_feature/step 是人工审核语义，warn/fail 必须停到人；off/risk/auto
        是无人审核语义，评审节点也应由 AI 结论自动放行或自动返工。
        """
        policy = (self.run.get("review_policy") or "off").strip().lower()
        return policy in ("off", "risk", "auto")

    def _auto_review_rounds(self):
        try:
            data = getattr(SETTINGS, "data", {}) or {}
            return max(0, int(data.get("review_auto_max_rounds", 2)))
        except Exception:
            return 2

    def _review_has_blocking(self, report):
        """评审存在 critical / high 时不能按 warn 直接自动放行。

        high 是明确的具体缺陷（例如接口返回结构与设计不符、输入校验抛异常），
        只凭总分过线就放行会把已知的集成故障带到下游；让它在自动返工轮次里
        按任务文件拆给对应实现节点修复，到上限后仍按原策略带风险放行。
        """
        report = report or {}
        static = report.get("static") or {}
        if int(static.get("syntax_errors") or 0):
            return True
        return any(str(item.get("severity") or "").lower() in ("critical", "high")
                   for item in (report.get("findings") or [])
                   if isinstance(item, dict))

    def _auto_resolve_review(self, n):
        """自动处理 AI 评审结论，避免全流程卡在 WAITING_REVIEW。

        pass 一律自动通过；off/risk/auto 档下，warn 达到阈值且无 critical 也通过，
        warn 低分或 fail 先自动退回实现重写（最多 review_auto_max_rounds 轮），
        到达上限后按 review_auto_accept_unresolved（默认开）带风险放行并留痕，
        否则停下等人工。per_feature/step 档仍只有 pass 自动放行。
        """
        if not self._is_code_review_node(n) or not self._review_auto_approve_setting():
            return False
        report = n.get("ai_report") or {}
        if not report:
            return False
        verdict = str(report.get("verdict") or "").lower()
        if verdict == "pass":
            ok, _ = self.approve_review(
                n["id"], comment="AI 评审通过，自动放行", by="自动审核")
            if ok:
                n["logs"].append("→ AI 评审通过，自动放行（review_auto_approve）")
            return ok
        if not self._auto_review_full():
            return False
        try:
            data = getattr(SETTINGS, "data", {}) or {}
            min_score = int(data.get("review_auto_min_score", 70))
            accept_unresolved = bool(data.get("review_auto_accept_unresolved", True))
        except Exception:
            min_score, accept_unresolved = 70, True
        score = int(report.get("score") or 0)
        blocking = self._review_has_blocking(report)
        if verdict == "warn" and score >= min_score and not blocking:
            ok, _ = self.approve_review(
                n["id"], comment="AI 评审 warn（%d 分）达到自动通过阈值，自动放行" % score,
                by="自动审核")
            if ok:
                n["logs"].append("→ AI 评审 warn（%d 分）达到阈值且无 critical/high，自动放行" % score)
            return ok
        rounds = int(n.get("auto_review_rounds") or 0)
        limit = self._auto_review_rounds()
        target = self._default_return_target(n)
        reason = review_agent.digest(report, 4) or ("AI 评审结论 %s" % verdict)
        if rounds < limit and target and target != n["id"]:
            n["auto_review_rounds"] = rounds + 1
            ok, _ = self.return_review(
                n["id"], target, reason, by="自动审核")
            if ok:
                n["logs"].append(
                    "→ AI 评审 %s（%d 分），自动退回 %s 重写（第 %d/%d 轮）"
                    % (verdict, score, target, rounds + 1, limit))
                return ok
            n["auto_review_rounds"] = rounds
        if blocking:
            n["logs"].append(
                "⚠ AI 评审 %s（%d 分）存在 critical/high 缺陷，本轮不自动带风险放行，"
                "等待人工处理" % (verdict, score))
            return False
        if accept_unresolved:
            n["auto_review_risk_accepted"] = True
            n["logs"].append(
                "⚠ AI 评审 %s（%d 分）已自动返工，仍未达到通过线；"
                "自动审核按配置带风险放行，请人工复核" % (verdict, score))
            ok, _ = self.approve_review(
                n["id"],
                comment="自动审核：AI 仍判 %s（%d 分），带风险放行" % (verdict, score),
                by="自动审核（风险放行）")
            return ok
        return False

    def _clear_failure_state(self, n):
        """节点成功后清掉失败现场与自动修复计数。

        审计历史保留在 rework_history / rollback_history / attempts 中；这里清的是
        会继续影响下一轮决策的状态，防止旧失败让新的成功节点仍被熔断或误回退。
        """
        n["rework_context"] = ""
        n["test_feedback"] = ""
        n.pop("step_resume", None)
        n.pop("step_fail_step", None)
        n.pop("frozen_repair_pending", None)
        n.pop("retry_signature", None)
        n.pop("format_failure_signature", None)
        n.pop("format_failure_count", None)
        n.pop("contract_failure_signature", None)
        n.pop("contract_failure_count", None)
        n["rework"] = {}
        n["diagnosis"] = {}
        n["failure_route"] = {}
        n["failure_owner_history"] = []
        n["test_gen_retries"] = 0
        n["rollback_count"] = 0
        n["rollback_budget_floor"] = 0
        n["frozen_entrypoint_repairs"] = 0
        n["retry_count"] = 0
        n["retry_unchanged"] = 0

    # ---------------- AI 评审：评审上游真实代码的可行性与质量 ----------------
    # 只把这几类节点的产出当作"被评审的代码"；评审节点自己不再评审另一个评审节点
    REVIEW_SOURCE_ORDER = {"implementation": 0, "api": 1, "data": 2, "foundation": 3,
                           "verification": 4, "integration": 5, "delivery": 6}

    def _is_code_review_node(self, n):
        """这个节点是不是"评审别人代码"的节点。

        任务 kind 为 review 时自动生效；节点上写 ai_review=True/False 可以显式
        打开或关掉（例如只想让某一个评审节点走 AI 评审）。
        """
        if n.get("ai_review") is True:
            return True
        if n.get("ai_review") is False:
            return False
        task = self._task_of(n) or {}
        kind = str(task.get("kind") or n.get("kind") or "").strip()
        return kind == "review"

    def _ai_review_policy(self):
        return (self.run.get("ai_review_policy") or "auto").strip().lower()

    def _ai_review_enabled(self, n):
        """评审节点要不要接 AI 评审。

        auto（默认）跟随模型配置：配了模型就接，没配就保持原来的模拟产物，
        这样离线演示与既有回归不受影响；on 强制（没模型时退化为仅静态检查）；
        off 完全不接。
        """
        policy = self._ai_review_policy()
        if policy == "off":
            return False
        if policy == "on":
            return True
        return bool(SETTINGS.public().get("any_active")) or bool(self._ai_for(n))

    def _record_code_candidate(self, n):
        """编码节点成功后固化完整工作区候选，供评审与测试只读消费。"""
        if not isinstance(n, dict):
            return None
        task = self._task_of(n) or {}
        kind = str(task.get("kind") or n.get("kind") or "").strip()
        if kind not in self.CODE_WRITE_KINDS:
            return None
        ws = self.run.get("workspace") or ""
        if not ws or not os.path.isdir(ws):
            return None
        candidate_id = "%s-att%d" % (n["id"], len(n.get("attempts") or []))
        rel = ".autflow/code-candidates/" + candidate_id
        root = _workspace_path(ws, rel)
        try:
            if os.path.isdir(root):
                shutil.rmtree(root)
            test_unit._copy_workspace(ws, root)
        except Exception as exc:
            self._agent_log(n["id"], "⚠ 候选快照生成失败：%s" % str(exc)[:240])
            return None
        files, joined = [], []
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = sorted(
                d for d in dirnames
                if d not in {".git", ".autflow", "__pycache__", "node_modules", ".venv", "venv"})
            for name in sorted(filenames):
                if name.endswith(".pyc"):
                    continue
                full = os.path.join(dirpath, name)
                relpath = os.path.relpath(full, root).replace("\\", "/")
                try:
                    with open(full, "rb") as stream:
                        data = stream.read()
                except OSError:
                    continue
                digest = hashlib.sha256(data).hexdigest()
                files.append({"path": relpath, "hash": digest,
                              "bytes": len(data)})
                joined.append("%s:%s" % (relpath, digest))
        if not files:
            self._agent_log(n["id"], "⚠ 候选快照为空，未记录候选")
            return None
        candidate = {
            "id": candidate_id, "kind": "workspace-snapshot",
            "root": rel, "root_abs": root,
            "files": files, "file_count": len(files),
            "hash": hashlib.sha256(
                "\n".join(sorted(joined)).encode("utf-8")).hexdigest(),
            "created_at": time.time(), "node_id": n.get("id"),
            "node_name": n.get("name"), "task_id": task.get("id"),
            "task_kind": kind,
            "executor": "tool", "mode": self.run.get("mode"),
        }
        n["code_candidate"] = candidate
        output = n.get("output")
        if isinstance(output, dict):
            output["code_candidate"] = candidate
        n["logs"].append("◆ 已固化代码候选 %s（%d 文件，%s）"
                         % (candidate_id, len(files), candidate["hash"][:12]))
        return candidate

    def _latest_code_candidate(self, node=None):
        """取依赖链上最新的完整代码候选；没有候选时返回 None。"""
        if not isinstance(node, dict):
            return None
        seen, stack = set(), list(node.get("deps") or [])
        best = None
        while stack:
            nid = stack.pop(0)
            if nid in seen:
                continue
            seen.add(nid)
            source = self.run["nodes"].get(nid) or {}
            stack.extend(source.get("deps") or [])
            candidate = source.get("code_candidate")
            if not isinstance(candidate, dict):
                continue
            if not os.path.isdir(candidate.get("root_abs") or ""):
                continue
            if best is None or float(candidate.get("created_at") or 0) > \
                    float(best.get("created_at") or 0):
                best = candidate
        return best

    def _collect_review_scope(self, n):
        """沿依赖往上收集要被评审的代码：优先读冻结候选，读不到就记 missing。

        只收有落点文件的节点（实现 / 接口 / 数据 / 骨架 / 测试），并按"实现优先"
        排序，保证关键的实现代码一定进得了评审材料。
        """
        ws = self.run.get("workspace") or ""
        review_task = self._task_of(n) or {}
        review_module_id = str(review_task.get("module_id") or "").strip()
        sources, seen = [], set()
        stack = list(n.get("deps") or [])
        while stack:
            nid = stack.pop(0)
            if nid in seen or nid not in self.run["nodes"]:
                continue
            seen.add(nid)
            src = self.run["nodes"][nid]
            stack.extend(src.get("deps") or [])
            task = self._task_of(src) or {}
            kind = str(task.get("kind") or src.get("kind") or "").strip()
            if kind == "review":
                continue                     # 不把另一个评审节点的产物当代码评审
            # 模块评审只评当前模块。依赖链里可能包含基础模块；把它们一起塞给
            # 模型会混入别的验收条款/接口并制造跨模块误报。无 module_id 的模板
            # 级评审仍保持原来的全依赖收集行为。
            source_module_id = str(task.get("module_id") or "").strip()
            if review_module_id and source_module_id != review_module_id:
                continue
            paths = [str(f.get("path") or "") for f in (src.get("files") or [])
                     if isinstance(f, dict) and f.get("path")]
            if not paths:
                paths = [str(p) for p in (task.get("files") or []) if str(p).strip()]
            if not paths:
                continue
            sources.append((self.REVIEW_SOURCE_ORDER.get(kind, 9), nid, src, task, paths))
        sources.sort(key=lambda item: item[0])

        review_acceptance = [str(text or "").strip()
                             for text in (review_task.get("acceptance") or [])
                             if str(text or "").strip()]
        files, missing, nodes = [], [], []
        acceptance = [{"text": text, "node_id": n["id"],
                       "task_id": review_task.get("id")}
                      for text in review_acceptance]
        total = 0
        # 评审读的是冻结候选：把本次实际读到的文件原样快照到
        # .autflow/review-candidates/<node>-att<attempt>/，报告记录候选哈希。
        # 调度器已禁止写节点与评审并发，这里仍冻结一份，保证人工复核时能
        # 找回模型当时看到的那一版代码，而不是之后又变化的活工作区。
        candidate_id = "%s-att%d" % (n["id"], len(n.get("attempts") or []))
        candidate_rel = ".autflow/review-candidates/" + candidate_id
        source_candidate = self._latest_code_candidate(n)
        read_root = (source_candidate or {}).get("root_abs") or ws
        candidate = {"id": candidate_id, "root": candidate_rel,
                     "files": [], "hash": "", "stale": False}
        if source_candidate:
            candidate["source"] = {
                "id": source_candidate.get("id"),
                "root": source_candidate.get("root"),
                "root_abs": source_candidate.get("root_abs"),
                "hash": source_candidate.get("hash"),
                "kind": source_candidate.get("kind"),
            }
        for _prio, nid, src, task, paths in sources:
            nodes.append(nid)
            if not review_acceptance:
                for text in (task.get("acceptance") or []):
                    text = str(text or "").strip()
                    if not text or any(a["text"] == text for a in acceptance):
                        continue
                    acceptance.append({"text": text, "node_id": nid,
                                       "task_id": task.get("id")})
            for rel in paths:
                if len(files) >= review_agent.MAX_FILES or total >= review_agent.MAX_CODE_CHARS:
                    break
                target = _workspace_path(read_root, rel) if read_root else ""
                code = _read_text(target) if target else None
                if code is None:
                    missing.append({"path": rel, "node_id": nid,
                                    "node_name": src.get("name"),
                                    "reason": "工作区里没有这个文件"})
                    continue
                body = code[:min(review_agent.MAX_FILE_CHARS,
                                 review_agent.MAX_CODE_CHARS - total)]
                total += len(body)
                digest = hashlib.sha256(code.encode("utf-8")).hexdigest()
                snap_rel = candidate_rel + "/" + rel.replace("\\", "/").lstrip("/")
                snap_target = _workspace_path(ws, snap_rel)
                if snap_target:
                    _write_text(snap_target, code)
                candidate["files"].append({"path": rel, "hash": digest,
                                           "snapshot": snap_rel})
                files.append({"path": rel, "code": body, "full_code": code,
                              "lines": code.count("\n") + 1,
                              "bytes": len(code.encode("utf-8")),
                              "hash": digest,
                              "node_id": nid, "node_name": src.get("name"),
                              "task_id": task.get("id")})
        spec = (self.run.get("definition") or {}).get("spec_snapshot") or {}
        task = review_task
        if not acceptance:
            acceptance = [{"text": str(t), "node_id": n["id"], "task_id": task.get("id")}
                          for t in (task.get("acceptance") or []) if str(t).strip()]
        if candidate["files"]:
            joined = "".join(
                "%s:%s\n" % (item["path"], item["hash"])
                for item in sorted(candidate["files"], key=lambda x: x["path"]))
            candidate["hash"] = hashlib.sha256(joined.encode("utf-8")).hexdigest()
            # 检查冻结期间工作区是否被其他进程改动；若变了，评审仍基于
            # 快照工作，但报告必须显式标记 stale 供人工判断。
            for item in candidate["files"]:
                current = _read_text(_workspace_path(ws, item["path"])) or ""
                if hashlib.sha256(current.encode("utf-8")).hexdigest() != item["hash"]:
                    candidate["stale"] = True
                    break
        return {
            "files": files, "missing": missing, "acceptance": acceptance,
            "review_nodes": nodes, "spec": spec, "candidate": candidate,
            "constraints": list(spec.get("constraints") or []),
            "module": task.get("module") or n.get("module") or "",
            "task": {"id": task.get("id"), "title": task.get("title"),
                     "what": task.get("what"), "how": task.get("how")},
            "upstream": self._upstream_summaries(n),
        }

    def _run_ai_review(self, ctx):
        """线程池执行体：静态检查 + AI 评审，只产出报告，不推进流程。"""
        node = ctx["node"]
        if not (self.run.get("workspace") or ""):
            return AgentResult.failure(make_error(
                "E-AGENT", "没有可用的运行工作区，无法评审代码"))
        scope = self._collect_review_scope(node)
        degraded_reasons = [
            "%s 未成功（%s）" % (d.get("name") or d.get("id"), d.get("status"))
            for d in (self.run["nodes"].get(x) or {}
                      for x in (node.get("deps") or []))
            if (d.get("status") or "") != "SUCCESS"
        ]
        if not scope["files"]:
            if self.run.get("mode") == "mock" and self.run.get("agent") == "mock":
                # 模拟执行器明确不会生成代码文件。即使前端勾着 AI 评审，也不能
                # 在运行到一半后才以“没有代码”把整条流程转人工；降级为带明确
                # mock 标识的占位评审，真实执行模式仍严格要求工作区代码。
                self._agent_log(node["id"],
                                "模拟模式没有真实代码，AI 评审降级为模拟评审")
                return AgentResult.success(_mock_output(node, ctx))
            if degraded_reasons:
                # 方案 B：上游失败/待人工，没有可评审的代码，也照样给结论——明确
                # 标注"运行时未验证"，交人工判断，而不是把评审节点卡成失败。
                reasons = "；".join(degraded_reasons)
                self._agent_log(node["id"],
                                "上游未全部成功：%s，降级为静态评审（runtime_verified=false）"
                                % reasons)
                report = review_agent.static_only_report(
                    {"files": [], "acceptance": scope.get("acceptance") or []},
                    "上游未全部成功，本次只有静态结论（运行时未验证）")
                report.update({"degraded": True, "runtime_verified": False,
                               "degraded_reasons": degraded_reasons})
                report["verdict"] = "warn"
                report["score"] = min(int(report.get("score") or 0), 60)
                report["blocking"] = list(report.get("blocking") or []) + [
                    "运行时未验证：" + r for r in degraded_reasons]
                report["artifact"] = str(node.get("out_schema") or "review-v1")
                if report["artifact"] == "verify-v1":
                    report["merged"] = False
                self._agent_log(node["id"], "✓ %s" % review_agent.digest(report, 2))
                return AgentResult.success(report)
            if scope["missing"]:
                where = "、".join(sorted({str(m.get("node_id")) for m in scope["missing"]})[:4])
                why = "上游节点还没有把代码写进工作区（%s）" % where
            else:
                why = "上游没有任何实现节点产出文件"
            return AgentResult.failure(make_error(
                "E-AGENT", "没有可评审的代码——" + why,
                gate={"format": "skip", "compile": "skip", "review": "skip"}))

        ai_id = ctx.get("ai_id") or None
        configured = bool(SETTINGS.public().get("active")) or bool(ai_id)
        self._agent_log(node["id"], "→ 收集被评审代码：%d 个文件 / %d 个上游节点"
                        % (len(scope["files"]), len(scope["review_nodes"])))
        if configured:
            try:
                report = review_agent.review(scope, LLM, ai_id=ai_id,
                                             max_tokens=self._review_max_tokens(ai_id))
            except llm_client.LLMNotConfigured:
                report = review_agent.static_only_report(
                    scope, "模型配置不可用，本次只有静态检查结论")
            except llm_client.LLMError as exc:
                return AgentResult.failure(self._review_error(exc))
            except ValueError as exc:          # 兜底：任何解析问题都按格式门重试
                return AgentResult.failure(make_error(
                    "E-FORMAT", "AI 评审结果无法解析：%s" % str(exc)[:300]))
        else:
            report = review_agent.static_only_report(
                scope, "没有配置模型，本次只有静态检查结论")

        if degraded_reasons:
            # 有代码可看、但上游没全成功：报告照出，结论不许是"通过"
            report["degraded"] = True
            report["runtime_verified"] = False
            report["degraded_reasons"] = degraded_reasons
            if report.get("verdict") == "pass":
                report["verdict"] = "warn"
            report["blocking"] = list(report.get("blocking") or []) + [
                "运行时未验证：" + r for r in degraded_reasons]
            self._agent_log(node["id"],
                            "上游未全部成功（%s），结论降级为 warn" % "；".join(degraded_reasons))
        report["candidate"] = scope.get("candidate") or {}
        candidate = report["candidate"]
        if candidate.get("stale"):
            self._agent_log(node["id"],
                            "⚠ 评审期间工作区文件发生变化；本次结论只对冻结候选 %s 有效"
                            % candidate.get("hash", "")[:12])
            report["blocking"] = list(report.get("blocking") or []) + [
                "评审期间工作区被修改，结论仅对候选 %s 有效"
                % candidate.get("hash", "")[:12]]
            if report.get("verdict") == "pass":
                report["verdict"] = "warn"
        artifact = str(node.get("out_schema") or "review-v1")
        report["artifact"] = artifact
        if artifact == "verify-v1":
            # 老规格里评审任务声明的是 verify-v1，契约要求 merged 是布尔
            report["merged"] = report.get("verdict") != "fail"
        conf = SETTINGS.spec(ai_id) if ai_id else SETTINGS.data
        if report.get("ai"):
            report["ai"]["model"] = str(report["ai"].get("model")
                                        or conf.get("model") or "")
            report["ai"]["provider"] = str(conf.get("provider") or "")
            report["ai"]["ai_id"] = ai_id or ""
        self._agent_log(node["id"], "✓ %s" % review_agent.digest(report, 2))
        return AgentResult.success(report)

    def _review_max_tokens(self, ai_id=None):
        """评审的输出预算：不低于下限、不高于上限，也不越过用户自己配的值。"""
        conf = SETTINGS.spec(ai_id) if ai_id else SETTINGS.data
        try:
            budget = int(conf.get("max_tokens") or 0)
        except (TypeError, ValueError):
            budget = 0
        budget = budget or REVIEW_MIN_TOKENS
        return max(REVIEW_MIN_TOKENS, min(REVIEW_MAX_TOKENS, budget))

    def _review_error(self, exc):
        """把模型侧错误翻译成引擎能重试、人能读懂的错误码与原因。"""
        code = getattr(exc, "code", None) or "E-AGENT"
        message = getattr(exc, "message", "") or str(exc)
        if code == "E-FORMAT":
            # 空回复 / 截断 / 非法 JSON 都是"这一轮没拿到可用报告"，可重试
            return make_error("E-FORMAT", "AI 评审没拿到可用的报告：%s" % message,
                              gate={"format": "fail", "compile": "skip",
                                    "review": "skip", "human": "skip"})
        return make_error(code, "AI 评审失败：%s" % message)

    def _default_return_target(self, n):
        """退回时默认回到哪个节点。

        实现节点退回自己；评审节点优先退回**评审意见实际点名的文件所有者**，
        找不到文件名时才退回被评审实现节点里落盘文件最多的那个。这样
        "API 文件的问题"会回到 API 任务，而不是把只拥有 service.py 的功能任务
        顶在前面、让执行器因越权改文件而卡死。
        """
        if not self._is_code_review_node(n):
            return n["id"]
        report = n.get("ai_report") or (n.get("output") or {})
        reviewed = ((report.get("reviewed") or {}).get("nodes")
                    or (n.get("output") or {}).get("reviewed", {}).get("nodes") or [])
        reviewed = [nid for nid in reviewed if nid in self.run["nodes"]]
        if not reviewed:
            for dep in (n.get("deps") or []):
                if dep in self.run["nodes"]:
                    return dep
            return n["id"]

        def paths_of(node_id):
            src = self.run["nodes"].get(node_id) or {}
            paths = []
            for item in (src.get("files") or []):
                if isinstance(item, dict) and item.get("path"):
                    paths.append(str(item["path"]))
            for item in ((self._task_of(src) or {}).get("files") or []):
                if item:
                    paths.append(str(item))
            return {p.replace("\\", "/").lstrip("./") for p in paths}

        def matches(claim, known):
            claim = str(claim or "").replace("\\", "/").lstrip("./")
            if not claim:
                return False
            for path in known:
                if claim == path or claim.endswith("/" + path) or path.endswith("/" + claim):
                    return True
            return False

        weights = {"critical": 4, "high": 2, "medium": 1, "low": 0}
        claims = []
        for finding in (report.get("findings") or []):
            if isinstance(finding, dict) and finding.get("file"):
                claims.append((str(finding["file"]),
                               weights.get(str(finding.get("severity") or "").lower(), 1)))
        # 兼容旧报告/摘要：findings 缺失时，从 blocking 文本里恢复路径。
        if not claims:
            for text in (report.get("blocking") or []):
                for path in re.findall(
                        r"(?:src|docs|tests|config|scripts|app)/[A-Za-z0-9_./-]+\.(?:py|md|json|js|html|sh)",
                        str(text or "")):
                    claims.append((path, 1))
        scores = {nid: 0 for nid in reviewed}
        for claim, weight in claims:
            for nid in reviewed:
                if matches(claim, paths_of(nid)):
                    scores[nid] = scores.get(nid, 0) + weight
        best = max(reviewed, key=lambda nid: (scores.get(nid, 0), -reviewed.index(nid)))
        if scores.get(best, 0) > 0:
            return best
        best, best_count = "", -1
        for nid in reviewed:
            src = self.run["nodes"].get(nid)
            if not src:
                continue
            count = len([f for f in (src.get("files") or []) if isinstance(f, dict)])
            if not count:
                count = len((self._task_of(src) or {}).get("files") or [])
            if count > best_count:
                best, best_count = nid, count
        if best:
            return best
        return reviewed[0]

    def _review_task_rework_note(self, review_node, node):
        """从评审报告抽取只属于该任务落点文件的整改项。

        一个模块的评审会同时点名功能实现、接口实现甚至装配文件；此前只把整段
        评审意见塞给“默认目标”一个节点，执行器受 allowed_write 限制无法改其它
        文件，只能失败转人工，其它实现节点也拿不到自己的整改项。这里按文件归属
        拆分给每个受影响的实现节点。
        """
        if node.get("kind") not in ("implementation", "coding"):
            return ""
        report = review_node.get("ai_report") or (review_node.get("output") or {})
        findings = [f for f in (report.get("findings") or [])
                    if isinstance(f, dict) and f.get("file")]
        if not findings:
            return ""
        task = self._task_of(node) or {}
        owned = set()
        for item in list(task.get("files") or []) + list(task.get("allowed_write") or []):
            if item:
                owned.add(str(item).replace("\\", "/").lstrip("./"))
        for item in (node.get("files") or []):
            if isinstance(item, dict) and item.get("path"):
                owned.add(str(item["path"]).replace("\\", "/").lstrip("./"))

        def matches(claim):
            claim = str(claim or "").replace("\\", "/").lstrip("./")
            if not claim:
                return False
            return any(claim == path or claim.endswith("/" + path)
                       or path.endswith("/" + claim) for path in owned)

        related = [f for f in findings if matches(f.get("file"))]
        if not related:
            return ""
        lines = []
        for f in related[:8]:
            head = "%s %s" % (str(f.get("severity") or "finding").upper(),
                              f.get("file"))
            if f.get("line"):
                head += ":%s" % f.get("line")
            title = str(f.get("title") or "").strip()
            detail = str(f.get("detail") or "").strip()
            suggestion = str(f.get("suggestion") or "").strip()
            line = "- %s：%s" % (head, title)
            if detail:
                line += "；" + detail[:220]
            if suggestion:
                line += "；建议：" + suggestion[:220]
            lines.append(line)
        return "评审指出本任务文件需修改：\n" + "\n".join(lines)

    # ---------------- 逐功能人工审核 ----------------
    REVIEW_STATUSES = ("pending", "approved", "returned", "superseded")

    def _review_required(self, n):
        """这个节点跑完要不要停下来等人审。

        评审节点（AI 评审）单独一条：只要产出了报告、且没有明确关掉，就必须交人工
        拍板——评审的价值就在于"AI 给结论，人做决定"，不能由 AI 自己放行。
        其它节点仍看运行级策略：per_feature 每个实现节点都要审、risk 只审高风险、off 不审。
        """
        if n.get("review_required") is True:
            return True
        if n.get("review_required") is False:
            return False
        if self._is_code_review_node(n):
            return bool(n.get("ai_report")) and self._ai_review_policy() != "off"
        policy = (self.run.get("review_policy") or "off").strip().lower()
        if policy in ("off", "auto"):
            return False
        if n.get("type") != "agent":
            return False
        task = self._task_of(n)
        kind = str(task.get("kind") or n.get("kind") or "").strip()
        required = kind in ("implementation", "api", "data")
        if not required:
            return False
        if policy == "risk":
            risk = str(n.get("review_risk") or task.get("review_risk") or "").lower()
            return risk in ("high", "critical")
        return True

    def _artifact_hash(self, n):
        """把这次产物钉死：重跑后哈希变了，旧审批自动失效。

        产物里带 files[] 时把每个文件的内容哈希也算进去，避免“行数没变但内容改了”
        却仍被视为同一产物。
        """
        output = n.get("output") or {}
        files = [{"path": f.get("path"), "hash": f.get("hash"), "lines": f.get("lines")}
                 for f in (n.get("files") or []) if isinstance(f, dict)]
        payload = {"output": output, "files": files}
        try:
            raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str)
        except (TypeError, ValueError):
            raw = str(payload)
        return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:16]

    # ---------------- 真实落盘：审的是文件，不是预览 ----------------
    CODE_KINDS = ("implementation", "api", "data", "contract")

    def _writes_real_code(self):
        """真实模型 + 本地执行时由 ToolAgent 写文件；否则这里自己造可读文件。"""
        return bool(LOCAL_CODE_EXECUTION_ENABLED and self.cfg.get("agent") == "llm")

    def _materialize(self, n):
        """把真实生成的代码落到工作区；生成不到就标 pending，绝不伪造占位代码。"""
        task = self._task_of(n)
        kind = str(task.get("kind") or n.get("kind") or "").strip()
        if kind not in self.CODE_KINDS:
            return
        ws = self.run.get("workspace") or ""
        if not ws:
            return
        try:
            os.makedirs(ws, exist_ok=True)
        except OSError:
            return
        run_id = self.run.get("run_id") or ""
        written = []
        for rel in (task.get("files") or []):
            rel = str(rel or "").strip()
            if not rel:
                continue
            target = _workspace_path(ws, rel)
            if not target:
                continue
            text = _read_text(target)
            pending = text is None
            item = {
                "path": rel,
                "exists": not pending,
                "source": "workspace" if not pending else "none",
                "lines": (text.count("\n") + 1) if text else 0,
                "bytes": len((text or "").encode("utf-8")),
                "hash": hashlib.sha1((text or "").encode("utf-8")).hexdigest()[:12],
                "pending": pending,
            }
            if pending:
                item["note"] = ("这个节点的代码还没生成（模型未配置、生成失败或还没跑到）；"
                                "重跑该节点后即可审核。")
            written.append(item)
        if written:
            n["files"] = written
        steps = (n.get("output") or {}).get("steps")
        if isinstance(steps, list) and steps and self.run.get("review_policy") != "step":
            n["steps_state"] = steps

    def _invalidate_preview(self, task_id):
        """退回/重跑后旧预览必须作废，避免审到上一轮的静态缓存。"""
        run_id = self.run.get("run_id") or ""
        folder = os.path.join(PREVIEW_CACHE_DIR,
                              re.sub(r"[^\w.\-]", "_", str(run_id or "draft")))
        try:
            for name in os.listdir(folder):
                if name.startswith("%s__" % task_id):
                    try:
                        os.remove(os.path.join(folder, name))
                    except OSError:
                        pass
        except OSError:
            pass

    def _open_review(self, n):
        prev = n.get("review_status")
        n["review_status"] = "pending"
        if self.run.get("review_policy") == "step":
            n["review_step"] = int(n.get("review_step") or 0)
        n["artifact_hash"] = self._artifact_hash(n)
        n.setdefault("review_history", [])
        if prev == "approved":
            n["review_history"].append({
                "decision": "SUPERSEDED", "reason": "节点重跑，旧审批作废",
                "at": round(self.run["elapsed"], 2), "artifact_hash": n["artifact_hash"]})
        if self._is_code_review_node(n):
            report = n.get("ai_report") or {}
            headline = "AI 评审%s（%s 分），等待人工审核" % (
                {"pass": "通过", "warn": "有保留", "fail": "不通过"}
                .get(str(report.get("verdict") or ""), "已出结论"),
                report.get("score"))
        else:
            headline = "实现完成，等待人工审核"
        self._set_status(n, "WAITING_REVIEW", headline)
        self._sync_run_status()
        self.run["stats"]["human_waits"] = int(self.run["stats"].get("human_waits") or 0) + 1
        self._emit("review.requested", n["id"],
                   "%s：%s" % (n.get("name") or n["id"], headline))

    def _sync_run_status(self):
        """按节点现状重算 run 级状态：有人在等审核时 WAITING_REVIEW 优先于 WAITING_HUMAN。

        回退/重跑后如果只改节点状态而不回写 run，会出现
        “N12 待审核、run 却显示 WAITING_HUMAN”的误导性提示。
        """
        nodes = list(self.run["nodes"].values())
        if any(x.get("status") == "WAITING_REVIEW" for x in nodes):
            self.run["status"] = "WAITING_REVIEW"
        elif any(x.get("status") == "WAITING_HUMAN" for x in nodes):
            self.run["status"] = "WAITING_HUMAN"
        elif self.run["status"] in ("WAITING_REVIEW", "WAITING_HUMAN"):
            # 待审/待人工都已清空：接着跑，别把 run 卡在等待态。
            self.run["status"] = "RUNNING"
            self._ensure_loop()

    def _resume_after_review(self):
        pending = [x for x in self.run["nodes"].values()
                   if x.get("status") == "WAITING_REVIEW"]
        waiting = [x for x in self.run["nodes"].values()
                   if x.get("status") == "WAITING_HUMAN"]
        if pending or waiting:
            self._sync_run_status()
            return
        if self.run["status"] in ("WAITING_HUMAN", "WAITING_REVIEW"):
            self.run["status"] = "RUNNING"
            self._ensure_loop()

    def approve_review(self, node_id, comment="", by="审核人"):
        """逐功能审核通过：节点转 SUCCESS，下游继续。"""
        with self.lock:
            n = self.run["nodes"].get(node_id)
            if not n or n.get("status") != "WAITING_REVIEW":
                return False, "该节点不在待审状态"
            if n.get("kind") == "verification" and n.get("test_phase") == "review":
                return False, ("测试节点要先审查测试代码并真实执行 pytest："
                               "请在测试面板点「通过并执行」，不能用通用通过或批量通过代替")
            if self.run.get("review_policy") == "step" and n.get("steps_plan"):
                return self._approve_step(n, comment, by)
            entry = {"node_id": node_id, "node_name": n.get("name"),
                     "decision": "APPROVED", "comment": comment, "approver": by,
                     "at": round(self.run["elapsed"], 2),
                     "artifact_hash": n.get("artifact_hash")}
            n["review_status"] = "approved"
            n["review_comment"] = comment
            n.setdefault("review_history", []).append(entry)
            self.run.setdefault("review_history", []).append(dict(entry))
            n["logs"].append("✓ 审核通过（%s）" % by)
            self._set_status(n, "SUCCESS", "人工审核通过")
            self._resume_after_review()
            self._emit("review.approved", node_id,
                       "%s：审核通过，流程继续" % (n.get("name") or node_id))
            self.persist()
            self.cond.notify_all()
            return True, "ok"

    def _rebuild_staging(self, n, rel):
        """按节点里的各步重新拼 staging 草稿（含未通过的步骤）。"""
        stage = _staging_path(self.run.get("run_id") or "", rel)
        if not stage:
            return False
        return _write_text(stage, self._assemble_steps(n, rel, approved_only=False))

    def _approve_step(self, n, comment, by):
        """逐步审核：通过当前这一步；还有下一步就先生成它，等人工继续审。"""
        node_id = n["id"]
        state = n.get("steps_state") or []
        plan = n.get("steps_plan") or []
        idx = int(n.get("review_step") or 0)
        for j in range(min(idx, len(state))):
            if state[j].get("status") != "approved":
                return False, "第 %d 步还没通过，先把它处理完再继续" % (j + 1)
        rel = ""
        if idx < len(state):
            state[idx]["status"] = "approved"
            rel = state[idx].get("file") or ""
        if rel:
            self._commit_steps(n, rel)
        n["logs"].append("✓ 子步骤 %d 审核通过（%s）" % (idx + 1, by))
        self._emit("review.step_approved", node_id,
                   "%s：子步骤「%s」通过" % (n.get("name") or node_id,
                                            (state[idx].get("title") if idx < len(state) else "")))
        if idx + 1 < len(plan):
            task = self._task_of(n) or {}
            steps = [{"title": str(p.get("title") or ""), "file": str(p.get("file") or ""),
                      "symbols": p.get("symbols") or []} for p in plan]
            for step in steps:
                step["_file"] = step["file"]
            try:
                entry, _, error = self._stage_step(n, task, steps, idx + 1, self._ai_for(n))
            except llm_client.LLMNotConfigured as exc:
                return False, str(exc)
            if not entry:
                return False, "下一步生成失败：%s" % (error or "没有产出")
            state.append(entry)
            n["steps_state"] = state
            n["review_step"] = idx + 1
            n["review_status"] = "pending"
            n["artifact_hash"] = self._artifact_hash(n)
            self._materialize(n)
            self._emit("review.step_requested", node_id,
                       "%s：第 %d 步已生成，等待审核" % (n.get("name") or node_id, idx + 2))
            self.persist()
            self.cond.notify_all()
            return True, "第 %d 步已通过，已生成第 %d 步，继续审核" % (idx + 1, idx + 2)
        entry = {"node_id": node_id, "node_name": n.get("name"),
                 "decision": "APPROVED", "comment": comment, "approver": by,
                 "at": round(self.run.get("elapsed") or 0, 2),
                 "artifact_hash": n.get("artifact_hash")}
        n["review_status"] = "approved"
        n["review_comment"] = comment
        n.setdefault("review_history", []).append(entry)
        self.run.setdefault("review_history", []).append(dict(entry))
        n["logs"].append("✓ 全部子步骤审核通过（%s）" % by)
        self._set_status(n, "SUCCESS", "逐步骤审核通过")
        self._resume_after_review()
        self._emit("review.approved", node_id,
                   "%s：审核通过，流程继续" % (n.get("name") or node_id))
        self.persist()
        self.cond.notify_all()
        return True, "ok"

    def _retry_step_staged(self, n, step_index, feedback, by):
        state = n.get("steps_state") or []
        step = state[step_index]
        rel = step.get("file") or ""
        prior = "\n\n\n".join(str(x.get("code") or "").strip("\n")
                              for x in state[:step_index] if x.get("file") == rel)
        task = self._task_of(n) or {}
        prompt_step = dict(step)
        source_steps = task.get("steps") or []
        if step_index < len(source_steps):
            prompt_step.update({k: v for k, v in source_steps[step_index].items()
                                if k in ("what", "how", "done_when", "assertion", "symbols", "title")})
        try:
            snippet = _generate_step_code(
                task, prompt_step, rel, self._ai_for(n), prior=prior,
                feedback=feedback, previous=step.get("code") or "", mode="snippet",
                workspace=self.run.get("workspace"))
        except llm_client.LLMNotConfigured as exc:
            return False, str(exc)
        except Exception as exc:
            return False, "模型返回失败：%s" % str(exc)[:300]
        snippet = _auto_import(snippet, rel, self._code_symbol_index(self.run.get("workspace") or ""))
        err = _syntax_error(rel, _append_snippet(prior, snippet))
        if err:
            return False, "新代码没通过语法检查：%s" % err
        step.update({"code": snippet, "status": "draft"})
        step.setdefault("feedback_history", []).append(
            {"feedback": feedback, "by": by, "at": round(self.run.get("elapsed") or 0, 2)})
        step["feedback"] = ""
        self._assemble_steps(n, rel)
        self._rebuild_staging(n, rel)
        self._commit_steps(n, rel)
        n["review_status"] = "pending"
        n["artifact_hash"] = self._artifact_hash(n)
        n["logs"].append("↻ 子步骤 %d 已按反馈重写（%s）" % (step_index + 1, by))
        self._emit("review.step_retried", n["id"],
                   "%s：子步骤「%s」已重写" % (n.get("name") or n["id"], step.get("title") or ""))
        self.persist()
        return True, "ok"

    def _save_step_staged(self, n, step_index, code, by):
        state = n.get("steps_state") or []
        step = state[step_index]
        rel = step.get("file") or ""
        prior = "\n\n\n".join(str(x.get("code") or "").strip("\n")
                              for x in state[:step_index] if x.get("file") == rel)
        err = _syntax_error(rel, _append_snippet(prior, code))
        if err:
            return False, "代码没通过语法检查：%s" % err
        step.update({"code": code, "status": "edited"})
        step.setdefault("feedback_history", []).append(
            {"feedback": "人工直接修改", "by": by, "at": round(self.run.get("elapsed") or 0, 2)})
        self._assemble_steps(n, rel)
        self._rebuild_staging(n, rel)
        self._commit_steps(n, rel)
        n["review_status"] = "pending"
        n["artifact_hash"] = self._artifact_hash(n)
        n["logs"].append("✎ 子步骤 %d 已人工修改（%s）" % (step_index + 1, by))
        self.persist()
        return True, "ok"

    def _step_state(self, n, step_index):
        state = n.get("steps_state") or []
        if not isinstance(step_index, int) or step_index < 0 or step_index >= len(state):
            return None
        return state[step_index]

    def retry_step(self, node_id, step_index, feedback="", by="审核人"):
        """带人工反馈重试单个子步骤：只重写这一段，替换进文件后做语法自检。"""
        feedback = str(feedback or "").strip()
        if not feedback:
            return False, "请先写下要改什么（例如：密码没加密，要用哈希）"
        with self.lock:
            n = self.run["nodes"].get(node_id)
            if not n or n.get("status") != "WAITING_REVIEW":
                return False, "该节点不在待审状态"
            step = self._step_state(n, step_index)
            if not step:
                return False, "子步骤不存在"
            if self.run.get("review_policy") == "step":
                return self._retry_step_staged(n, step_index, feedback, by)
            task = self._task_of(n)
            ws = self.run.get("workspace") or ""
            rel = step.get("file") or ""
            target = _workspace_path(ws, rel)
            text = _read_text(target) if target else None
            if text is None:
                return False, "这个子步骤的代码还没落盘，先让节点重新生成一次"
            start, end = int(step.get("start") or 0), int(step.get("end") or 0)
            lines = text.splitlines()
            if start < 1 or end < start or start > len(lines):
                return False, "子步骤的行区间已经失效，请退回节点重新生成"
            base = "\n".join(lines[:start - 1] + lines[end:]) + "\n"
            prompt_step = dict(step)
            source_steps = (task.get("steps") or [])
            if step_index < len(source_steps):
                prompt_step.update({k: v for k, v in source_steps[step_index].items()
                                    if k in ("what", "how", "done_when", "assertion", "symbols", "title")})
            try:
                snippet = _generate_step_code(
                    task, prompt_step, rel, self._ai_for(n), prior=base,
                    feedback=feedback, previous=step.get("code") or "", mode="snippet",
                    workspace=ws)
            except llm_client.LLMNotConfigured as exc:
                return False, str(exc)
            except Exception as exc:
                return False, "模型返回失败：%s" % str(exc)[:300]
            snippet = _auto_import(snippet, rel, self._code_symbol_index(ws))
            merged = _replace_range(text, start, end, snippet)
            if not merged:
                return False, "拼接失败：行区间不合法"
            err = _syntax_error(rel, merged)
            if err:
                return False, "新代码没通过语法检查：%s" % err
            snap = _history_version_path(self.run.get("run_id") or "",
                                         int(n.get("return_count") or 0) + 1, rel)
            if snap:
                _write_text(snap, text)
            if not _write_text(target, merged):
                return False, "写入失败"
            new_lines = len(snippet.strip("\n").splitlines())
            delta = new_lines - (end - start + 1)
            for later in (n.get("steps_state") or [])[step_index + 1:]:
                if int(later.get("start") or 0) > end:
                    later["start"] = int(later["start"]) + delta
                    later["end"] = int(later["end"]) + delta
            step.update({"code": snippet, "end": start + new_lines - 1,
                         "lines": new_lines, "status": "draft"})
            step.setdefault("feedback_history", []).append(
                {"feedback": feedback, "by": by,
                 "at": round(self.run.get("elapsed") or 0, 2)})
            step["feedback"] = ""
            n["review_status"] = "pending"
            n["artifact_hash"] = self._artifact_hash(n)
            n["logs"].append("↻ 子步骤 %d 已按反馈重写（%s）" % (step_index + 1, by))
            self._materialize(n)
            self._emit("review.step_retried", node_id,
                       "%s：子步骤「%s」已重写" % (n.get("name") or node_id, step.get("title") or ""))
            self.persist()
            return True, "ok"

    def save_step_code(self, node_id, step_index, code, by="审核人"):
        """人工直接改代码：替换这一段，并通过语法自检后落盘。"""
        code = str(code or "")
        if not code.strip():
            return False, "代码不能为空"
        with self.lock:
            n = self.run["nodes"].get(node_id)
            if not n or n.get("status") != "WAITING_REVIEW":
                return False, "该节点不在待审状态"
            step = self._step_state(n, step_index)
            if not step:
                return False, "子步骤不存在"
            if self.run.get("review_policy") == "step":
                return self._save_step_staged(n, step_index, code, by)
            ws = self.run.get("workspace") or ""
            rel = step.get("file") or ""
            target = _workspace_path(ws, rel)
            text = _read_text(target) if target else None
            if text is None:
                return False, "这个子步骤的代码还没落盘"
            start, end = int(step.get("start") or 0), int(step.get("end") or 0)
            merged = _replace_range(text, start, end, code)
            if not merged:
                return False, "拼接失败：行区间不合法"
            err = _syntax_error(rel, merged)
            if err:
                return False, "代码没通过语法检查：%s" % err
            snap = _history_version_path(self.run.get("run_id") or "",
                                         int(n.get("return_count") or 0) + 1, rel)
            if snap:
                _write_text(snap, text)
            if not _write_text(target, merged):
                return False, "写入失败"
            new_lines = len(code.strip("\n").splitlines())
            delta = new_lines - (end - start + 1)
            for later in (n.get("steps_state") or [])[step_index + 1:]:
                if int(later.get("start") or 0) > end:
                    later["start"] = int(later["start"]) + delta
                    later["end"] = int(later["end"]) + delta
            step.update({"code": code, "end": start + new_lines - 1,
                         "lines": new_lines, "status": "edited"})
            step.setdefault("feedback_history", []).append(
                {"feedback": "人工直接修改", "by": by,
                 "at": round(self.run.get("elapsed") or 0, 2)})
            n["review_status"] = "pending"
            n["artifact_hash"] = self._artifact_hash(n)
            n["logs"].append("✎ 子步骤 %d 已人工修改（%s）" % (step_index + 1, by))
            self._materialize(n)
            self.persist()
            return True, "ok"

    def return_review(self, node_id, target="", reason="", by="审核人"):
        """逐功能审核退回：默认退回本节点；评审节点默认退回被评审的实现节点。

        退回意见会写进目标节点的 rework，下一次重跑时进上下文与提示词。评审节点
        没写意见时用 AI 结论摘要兜底——退回去必须让人知道"为什么退"。
        """
        with self.lock:
            n = self.run["nodes"].get(node_id)
            if not n or n.get("status") != "WAITING_REVIEW":
                return False, "该节点不在待审状态"
            if n.get("kind") == "verification" and n.get("test_phase") == "review":
                return self.review_test(node_id, "reject", reason)
            target = str(target or "").strip() or self._default_return_target(n)
            target_node = self.run["nodes"].get(target)
            if not target_node:
                return False, "退回目标节点不存在：%s" % target
            reason = str(reason or "").strip()
            if not reason:
                report = n.get("ai_report") or {}
                if report:
                    reason = review_agent.digest(report, 3)
            entry = {"node_id": node_id, "node_name": n.get("name"),
                     "decision": "RETURNED", "reason": reason, "approver": by,
                     "return_to": target, "return_to_name": target_node.get("name"),
                     "at": round(self.run["elapsed"], 2),
                     "artifact_hash": n.get("artifact_hash")}
            scope = self._descendants(target)
            for nid in scope:
                node = self.run["nodes"].get(nid)
                if node and node.get("review_status") == "approved":
                    node["review_status"] = "superseded"
            n["review_status"] = "returned"
            n["review_comment"] = reason
            n["return_count"] = int(n.get("return_count") or 0) + 1
            rounds = n["return_count"]
            note = (reason or "退回修改").strip()[:500]
            # 过期返工说明先清掉，避免把上一轮其它任务的意见带给本轮无关节点
            for nid in scope:
                scoped = self.run["nodes"].get(nid)
                if scoped is not None:
                    scoped.pop("rework", None)
            target_node["rework"] = {"note": note, "round": rounds,
                                     "from": node_id,
                                     "from_name": n.get("name"),
                                     "at": round(self.run["elapsed"], 2)}
            if self._is_code_review_node(n):
                # 模块评审可能同时点名功能实现、接口实现等多个任务。默认目标只
                # 负责自己的文件；把每个受影响的实现节点各自缺的整改项也写进它的
                # rework，避免下游重跑时拿着空上下文或越权改别人的文件。
                target_note = self._review_task_rework_note(n, target_node)
                if target_note:
                    target_node["rework"]["note"] = target_note[:1500]
                for nid in scope:
                    scoped = self.run["nodes"].get(nid)
                    if not scoped or nid == target:
                        continue
                    scoped_note = self._review_task_rework_note(n, scoped)
                    if not scoped_note:
                        continue
                    scoped["rework"] = {"note": scoped_note[:1500],
                                        "round": rounds,
                                        "from": node_id,
                                        "from_name": n.get("name"),
                                        "at": round(self.run["elapsed"], 2)}
            n.setdefault("review_history", []).append(entry)
            self.run.setdefault("review_history", []).append(dict(entry))
            self.run["stats"]["approval_returns"] = int(
                self.run["stats"].get("approval_returns") or 0) + 1
            self._invalidate_preview(str(target_node.get("task_id") or ""))
            self._reset_after_return(scope, target, node_id, reason)
            for nid in scope:
                node = self.run["nodes"].get(nid)
                if node and node.get("status") == "PENDING":
                    node["review_status"] = ""
            self.run["status"] = "RUNNING"
            self._emit("review.returned", node_id,
                       "%s：退回修改，回到 %s（第 %d 轮）"
                       % (n.get("name") or node_id,
                          target_node.get("name") or target, rounds))
            if rounds >= MAX_APPROVAL_RETURNS:
                n["logs"].append("⚠ 同一功能已连续退回 %d 次，建议人工介入或改方案" % rounds)
                self._emit("review.escalated", node_id,
                           "%s：已连续退回 %d 次，建议人工介入"
                           % (n.get("name") or node_id, rounds))
            self._ensure_loop()
            self.persist()
            self.cond.notify_all()
            return True, "ok"

    def batch_review(self, node_ids, action="approve", reason="", by="审核人"):
        done, failed, skipped = [], [], []
        for nid in node_ids or []:
            node = self.run["nodes"].get(nid) or {}
            if node.get("kind") == "verification" and node.get("test_phase") == "review":
                # 测试节点必须单独「通过并执行」，批量通过会跳过 pytest
                skipped.append(nid)
                continue
            if action == "approve":
                ok, msg = self.approve_review(nid, reason, by)
            else:
                # 不指定退回目标：实现节点退回自己，评审节点退回被评审的实现节点
                ok, msg = self.return_review(nid, "", reason, by)
            (done if ok else failed).append(nid if ok else {"node_id": nid, "message": msg})
        # 只要没有失败就算成功：测试节点被跳过是设计内行为（需逐个通过并执行），不算报错，
        # 否则前端会把"只剩测试审节点的批量通过"显示成失败。
        return {"ok": not failed, "done": done, "failed": failed,
                "skipped": skipped,
                "note": "测试节点不能批量通过，需逐个审查测试代码后执行" if skipped else ""}

    def review_evidence(self, node_id):
        """审核要看的证据：改了哪些文件、验收对照、测试痕迹、产物哈希。"""
        with self.lock:
            n = self.run["nodes"].get(node_id)
            if not n:
                return None
            task = self._task_of(n)
            self._materialize(n)
            ws = self.run.get("workspace") or ""
            pstate = _prefetch_status(self.run.get("run_id") or "") or {}
            files = []
            for rel in (task.get("files") or []):
                rel = str(rel or "").strip()
                if not rel:
                    continue
                full = _workspace_path(ws, rel) if ws else ""
                item = {"path": rel, "exists": False}
                text = _read_text(full) if full else None
                if text is None:
                    item["pending"] = True
                    done, total = int(pstate.get("done") or 0), int(pstate.get("total") or 0)
                    item["note"] = (
                        ("后台预生成 %d/%d，还没轮到这份文件；点「刷新证据」再看。"
                         % (done, total)) if total
                        else "还没有生成代码（未配置模型或预生成未启动）。")
                else:
                    item["exists"] = True
                    item["lines"] = text.count("\n") + 1
                    item["bytes"] = len(text.encode("utf-8"))
                    item["preview"] = text[:6000]
                    ver, prev = _latest_history_text(self.run.get("run_id") or "", rel)
                    if prev and prev != text:
                        diff = list(difflib.unified_diff(
                            prev.splitlines(), text.splitlines(),
                            fromfile="上一轮（v%d）" % ver, tofile="这一轮",
                            lineterm="", n=3))
                        item["diff"] = "\n".join(diff[:400])
                        item["diff_truncated"] = len(diff) > 400
                files.append(item)
            acceptance = []
            results = (n.get("output") or {}).get("acceptance_results") or []
            for text in (task.get("acceptance") or []):
                status = "unknown"
                for r in results:
                    if str(r.get("text") or r.get("criterion") or "").strip() == str(text).strip():
                        status = r.get("status") or "unknown"
                acceptance.append({"text": text, "status": status})
            if self._is_code_review_node(n):
                # 评审节点：验收条款来自被评审的任务，AI 结论也在报告里
                report = n.get("ai_report") or (n.get("output") or {})
                for r in (report.get("acceptance_results") or []):
                    acceptance.append({"text": r.get("criterion") or "",
                                       "status": r.get("status") or "unknown",
                                       "evidence": r.get("evidence") or ""})
            logs = n.get("logs") or []
            tests = [line for line in logs
                     if ("pytest" in line or "用例" in line or "退出码" in line
                         or "测试" in line)][-12:]
            evidence = {
                "node_id": node_id,
                "node_name": n.get("name"),
                "status": n.get("status"),
                "review_status": n.get("review_status"),
                "artifact_hash": n.get("artifact_hash"),
                "task": {"id": task.get("id"), "title": task.get("title"),
                         "kind": task.get("kind")},
                "files": files,
                "tests": tests,
                "acceptance": acceptance,
                "steps": n.get("steps_state") or [],
                "gate": n.get("gate") or {},
                "logs": logs[-20:],
                "prefetch": pstate or None,
                "diff_note": "diff 相对上一轮落盘内容；首轮没有上一版时只给文件全文",
                "review_history": n.get("review_history") or [],
            }
            if self._is_code_review_node(n):
                report = _clone(n.get("ai_report") or (n.get("output") or {}))
                evidence["ai_review"] = report or None
                reviewed = []
                for item in ((report.get("reviewed") or {}).get("files") or []):
                    rel = str(item.get("path") or "")
                    full = _workspace_path(ws, rel) if ws else ""
                    text = _read_text(full) if full else None
                    reviewed.append({
                        "path": rel,
                        "node_id": item.get("node_id"),
                        "node_name": item.get("node_name"),
                        "exists": text is not None,
                        "lines": (text.count("\n") + 1) if text is not None else 0,
                        "bytes": len(text.encode("utf-8")) if text is not None else 0,
                        "preview": (text or "")[:8000],
                        "pending": text is None,
                    })
                evidence["reviewed_files"] = reviewed
            return evidence

    def _rollback_scope(self, target_id):
        """返回回退目标及其全部下游；不修改图，也不沿入边影响无关上游。"""
        outgoing = {}
        for edge in self.run.get("edges") or []:
            outgoing.setdefault(edge.get("source"), []).append(edge.get("target"))
        seen, stack = set(), [target_id]
        while stack:
            node_id = stack.pop()
            if node_id in seen or node_id not in self.run["nodes"]:
                continue
            seen.add(node_id)
            stack.extend(outgoing.get(node_id, []))
        return seen

    def _controlled_rollback(self, n, error, failure_output=None, rollback_target=None):
        """测试确认失败后回到真正负责失败文件的编码节点；达到上限时转人工。

        调用方持有引擎锁，因此重置、取消旧执行令牌和恢复调度是一个原子步骤。
        rollback_target 是按失败现场解析出的实现节点；未提供时兼容旧行为，
        退回节点声明的 rollback_to。
        """
        if error.get("code") != "E-TEST-FAIL" or not n.get("rollback_to"):
            return False
        declared = n.get("rollback_to")
        target_id = str((rollback_target or {}).get("id") or declared)
        target = self.run["nodes"].get(target_id)
        if not target:
            target_id = declared
            target = self.run["nodes"].get(target_id)
        if not target:
            return False
        # 同模块的服务层与 API 层往往要一起修。失败的 AC 可能挂在 API 任务上，
        # 但根因在它上游的 service；只重置 API 会让它因文件权限再次转人工。
        # 回退到同一模块最早（最上游）的实现任务，整条模块链会一起重置并拿到
        # 同一份失败现场，代码修复不必依赖人工拆任务。
        if target.get("kind") in ("implementation", "foundation"):
            task = self._task_of(target) or {}
            module_id = str(task.get("module_id") or "")
            if module_id:
                same_module = [
                    node for node in self._ancestor_nodes(n)
                    if node.get("kind") in ("implementation", "foundation")
                    and str((self._task_of(node) or {}).get("module_id") or "")
                    == module_id
                ]
                if same_module:
                    target = list(reversed(same_module))[0]
                    target_id = target["id"]
        context_text = (test_unit.failure_context(failure_output, self.run.get("workspace"))
                        if failure_output else "")
        context_text = context_text or str(error.get("reason") or "测试未通过")

        budget_floor = int(n.get("rollback_budget_floor") or 0)
        used = max(0, int(n.get("rollback_count") or 0) - budget_floor)
        maximum = max(0, int(n.get("max_rollbacks", 2) or 0))
        report = _clone(failure_output or {
            "artifact": n.get("out_schema") or "test-v1",
            "summary": error.get("reason") or "测试未通过",
            "error_code": error.get("code"),
        })
        history = n.setdefault("rollback_history", [])
        record = {
            "round": used + 1,
            "at": round(self.run.get("elapsed") or 0.0, 2),
            "target": target_id,
            "error_code": error.get("code"),
            "reason": error.get("reason") or "测试未通过",
            "report": report,
        }

        if used >= maximum:
            record["exhausted"] = True
            history.append(record)
            n["output"] = report
            n["logs"].append("✗ 已达到最大回退轮数 %d，保留失败报告并转人工" % maximum)
            self._set_status(n, "WAITING_HUMAN", "回退轮数耗尽，等待人工处理")
            self.run["status"] = "WAITING_HUMAN"
            self.run["stats"]["human_waits"] += 1
            self._emit("rollback.exhausted", n["id"],
                       "测试仍未通过，已达到最大回退轮数 %d，转人工处理" % maximum)
            self._emit("human.escalated", n["id"],
                       "测试回退耗尽，失败报告已保留，流程暂停等待人工处理")
            return True

        round_no = used + 1
        n["rollback_count"] = int(n.get("rollback_count") or 0) + 1
        affected = self._rollback_scope(target_id)
        affected.add(n["id"])
        record["reset_nodes"] = sorted(affected)
        history.append(record)

        # 先让所有旧执行令牌失效；工作线程即使稍后返回，也无法覆盖新一轮状态。
        for node_id in affected:
            item = self.run["nodes"][node_id]
            if item.get("executing") and item.get("attempts"):
                attempt = item["attempts"][-1]
                if attempt.get("result") == "running":
                    attempt["result"] = "invalidated"
                    attempt["ended"] = round(self.run.get("elapsed") or 0.0, 2)
                    attempt["error_code"] = "E-ROLLBACK"
            item["executing"] = False
            item.pop("exec_token", None)
            item.pop("exec_started", None)

        for node_id in affected:
            item = self.run["nodes"][node_id]
            item["retry_count"] = 0
            item["gate"] = {}
            item["output"] = None
            item["remaining"] = 0.0
            item["steps_state"] = []
            item.pop("step_resume", None)
            item.pop("step_fail_step", None)
            item["started_at"] = None
            item["finished_at"] = None
            item["branch_taken"] = None
            message = ("测试失败，回退后等待重新编码" if node_id == target_id
                       else "上游代码回退，等待新一轮结果")
            self._set_status(item, "PENDING", message)

        # 被重置的条件节点会重新选择分支，恢复其出边的初始可用状态。
        for edge in self.run.get("edges") or []:
            if edge.get("source") in affected:
                edge["active"] = True
        self.run["artifacts"] = [a for a in (self.run.get("artifacts") or [])
                                 if a.get("node") not in affected]
        stats = self.run.setdefault("stats", {})
        stats["rollbacks"] = int(stats.get("rollbacks") or 0) + 1
        n["logs"].append("↩ 测试未通过，回退到 %s，第 %d/%d 轮" %
                         (target_id, round_no, maximum))
        target["logs"].append("↩ 收到 %s 的失败报告，开始第 %d 轮修正" %
                              (n["id"], round_no))
        # 回退目标必须拿到真实失败现场；否则编码节点只被告知“测试失败了”，
        # 只能在同上下文里重新生成，原错误会原样复现。
        target["rework_context"] = context_text
        target["rework"] = {
            "note": context_text[:200],
            "round": round_no,
            "kind": "controlled_rollback",
            "by": n["id"],
            "at": round(self.run.get("elapsed") or 0.0, 2),
        }
        self._propagate_failure_context(
            target, affected, context_text, "controlled_rollback", n["id"], round_no)
        self.run["status"] = "RUNNING"
        self._emit("rollback.started", n["id"],
                   "测试未通过，回退到编码节点 %s，第 %d/%d 轮" %
                   (target_id, round_no, maximum))
        return True

    def _fail(self, n, error, failure_output=None):
        code = error.get("code", "E-AGENT")
        label = error.get("label", code)
        reason = error.get("reason", "")
        n["message"] = "%s：%s" % (label, reason)
        self._set_status(n, "FAILED", n["message"])

        if code in ("DESIGN_CONTRACT_CONFLICT", "PRD_CONTRACT_CONFLICT"):
            # 契约冲突只允许有限返工；同一冲突再次出现说明模型没有按反馈修正，
            # 或规格本身有冲突，不再自动推进下游，转人工调整规格/契约。
            normalized = re.sub(r"\s+", " ", str(reason or "")).strip()
            signature = (code + "|" + normalized)[:320]
            same_count = int(n.get("contract_failure_count") or 0) + 1
            if n.get("contract_failure_signature") != signature:
                same_count = 1
            n["contract_failure_signature"] = signature
            n["contract_failure_count"] = same_count
            max_retries = int(n.get("max_retries", 2) or 0)
            if same_count >= 2 or int(n.get("retry_count") or 0) >= max_retries:
                conflict_label = ("PRD 与冻结契约冲突" if code == "PRD_CONTRACT_CONFLICT"
                                  else "设计与冻结契约冲突")
                n["failure_route"] = {
                    "action": "human",
                    "reason": "same_signature" if same_count >= 2 else "retry_exhausted",
                    "owner": "agent", "category": "AGENT_ERROR",
                    "signature": signature, "same_count": same_count,
                    "message": "契约冲突未收敛，转人工处理",
                    "at": round(self.run.get("elapsed") or 0, 2),
                }
                self._set_status(
                    n, "WAITING_HUMAN",
                    "%s未收敛（%d 次）：%s；请人工调整规格或契约后重跑"
                    % (conflict_label, same_count, normalized[:180]))
                self.run["status"] = "WAITING_HUMAN"
                self._emit("human.escalated", n["id"],
                           "同一契约冲突重复出现，已停止自动重试并转人工")
                return

        if code == "E-FORMAT":
            # 同一格式错误连续出现时，重试只是把同一段脏输出再送一遍。
            # 先把行号归一化，再按“错误码+错误正文”做同签名熔断；人工换模型或
            # 调整输出后重试会清掉计数（见 _manual_retry/_clear_failure_state）。
            normalized = re.sub(r"第\s*\d+\s*行", "第N行", reason)
            normalized = re.sub(r"\s+", " ", normalized).strip()
            format_signature = ("E-FORMAT|" + normalized)[:320]
            same_count = int(n.get("format_failure_count") or 0) + 1
            if n.get("format_failure_signature") != format_signature:
                same_count = 1
            n["format_failure_signature"] = format_signature
            n["format_failure_count"] = same_count
            if same_count >= 2:
                n["failure_route"] = {
                    "action": "human",
                    "reason": "same_signature",
                    "owner": "agent",
                    "category": "AGENT_ERROR",
                    "signature": format_signature,
                    "same_count": same_count,
                    "message": "同一格式错误连续出现，停止自动重试",
                    "at": round(self.run.get("elapsed") or 0, 2),
                }
                n["retry_count"] = int(n.get("retry_count") or 0)
                self._set_status(
                    n, "WAITING_HUMAN",
                    "同一格式错误连续 %d 次（%s），已熔断并转人工；请换模型或检查输出"
                    % (same_count, format_signature[:160]))
                self.run["status"] = "WAITING_HUMAN"
                self._emit("human.escalated", n["id"],
                           "同一格式错误连续出现，已停止自动重试并转人工")
                return

        # `_fail` 是另一条失败入口（例如集成节点 finish 返回 E-TEST-FAIL），
        # 它以前直接调用回退，导致 N44 的失败报告没有落盘；先保存本轮报告再回退。
        if isinstance(failure_output, dict) and (
                error.get("code") in ("E-TEST-FAIL", "FAILED_TEST", "FAILED_ASSERTION")
                or failure_output.get("output_tail")):
            self._store_failed_test_output(
                n, failure_output, error,
                str(self.run.get("run_id") or ""), len(n.get("attempts") or []))
        rollback_tail = (test_unit.failure_context(failure_output, self.run.get("workspace"))
                         or str(error.get("reason") or ""))
        rollback_target = self._rollback_target_for_failure(n, rollback_tail)
        if self._controlled_rollback(n, error, failure_output, rollback_target):
            return

        decision = failure_policy.decide_agent_failure(
            retryable=bool(error.get("retryable", True)),
            retry_count=int(n.get("retry_count") or 0),
            max_retries=int(n.get("max_retries", 2)),
        )
        n["failure_route"] = {
            "action": decision.get("action"),
            "reason": decision.get("reason"),
            "owner": "agent",
            "category": "AGENT_ERROR",
            "signature": code,
            "same_count": 0,
            "message": "",
            "at": round(self.run.get("elapsed") or 0, 2),
        }
        if decision.get("action") == "human":
            if decision.get("reason") == "non_retryable":
                message = "不可重试错误，转人工处理"
                emit_message = "不可重试错误（%s），流程暂停等待人工处理" % code
            else:
                # 转人工时把最后一次失败原因带上：不然界面上只剩"次数耗尽"，看不出为什么
                message = ("重试次数耗尽（最后一次 %s：%s），转人工处理"
                           % (code, reason[:160]))
                emit_message = "重试次数耗尽，流程暂停等待人工处理"
            n["retry_count"] = int(decision.get("retry_count") or 0)
            self._set_status(n, "WAITING_HUMAN", message)
            self.run["status"] = "WAITING_HUMAN"
            self._emit("human.escalated", n["id"], emit_message)
            return

        n["retry_count"] = int(decision.get("retry_count") or 0)
        self.run["stats"]["retries"] += 1
        self._emit("retry.scheduled", n["id"],
                   "第 %d/%d 次重试，携带校验反馈"
                   % (n["retry_count"], n.get("max_retries", 2)))
        n["logs"].append("↻ 进入重试队列（%d/%d），退避 2s"
                         % (n["retry_count"], n.get("max_retries", 2)))
        self._set_status(n, "READY", "等待重试（%d/%d）"
                         % (n["retry_count"], n.get("max_retries", 2)))

    # ---------------- 终止判定 ----------------
    def _check_terminal(self):
        nodes = list(self.run["nodes"].values())
        if any(n["status"] in ("WAITING_HUMAN", "WAITING_REVIEW") for n in nodes):
            if self.run["status"] == "RUNNING":
                self.run["status"] = "WAITING_HUMAN"
            return
        if any(n["status"] == "WAITING_REVIEW" for n in nodes):
            if self.run["status"] == "RUNNING":
                self.run["status"] = "WAITING_REVIEW"
            return
        if any(n["status"] in ("RUNNING", "READY", "PENDING", "UNCERTAIN") for n in nodes):
            return
        if self.run["status"] in ("SUCCESS", "FAILED", "CANCELLED"):
            return
        ok = all(n["status"] in ("SUCCESS", "SKIPPED") for n in nodes)
        self.run["status"] = "SUCCESS" if ok else "FAILED"
        self.run["finished_at"] = time.time()
        self._emit("run.finished", None,
                   ("运行成功结束，用时 %.1fs" % self.run["elapsed"]) if ok
                   else ("运行失败结束，用时 %.1fs" % self.run["elapsed"]))
        self._archive()

    def _archive(self):
        """运行进入终态时归档一份快照，供历史回看，并清理运行中状态文件。"""
        if self.run.get("_archived"):
            return
        self.run["_archived"] = True
        try:
            ARCHIVE.add(self.snapshot(include_workflow=True))
        except Exception:
            traceback.print_exc()
        self.state_store.clear()

    # ---------------- 工具方法 ----------------
    def _branch_excluded(self, n):
        ins = [e for e in self.run["edges"] if e["target"] == n["id"]]
        return bool(ins) and all(not e["active"] for e in ins)

    def _deactivate_outgoing(self, node_id):
        for e in self.run["edges"]:
            if e["source"] == node_id:
                e["active"] = False

    def _set_status(self, n, status, message):
        if n["status"] == status:
            if message:
                n["message"] = message
            return
        old = n["status"]
        n["status"] = status
        n["message"] = message or n["message"]
        # 跳过/等人工不是"执行成功"，但同样该在日志里留一行，别让日志空白
        if status in ("SKIPPED", "WAITING_HUMAN") and message:
            logs = n.setdefault("logs", [])
            line = ("跳过：%s" % message) if status == "SKIPPED" else ("等待人工：%s" % message)
            if line not in logs:
                logs.append(line)
        self._emit("node.status", n["id"], "%s → %s（%s）" % (old, status, message or ""))

    def _emit(self, etype, node_id, message):
        self.run["seq"] = int(self.run.get("seq") or 0) + 1
        events = self.run.setdefault("events", [])
        events.append({
            "seq": self.run["seq"], "ts": round(self.run.get("elapsed") or 0, 2),
            "type": etype, "node_id": node_id, "message": message,
        })
        self.version += 1
        if len(events) > 800:
            self.run["events"] = events[-800:]

    def _slim_nodes(self):
        out = []
        for n in sorted(self.run["nodes"].values(), key=lambda x: x["id"]):
            out.append({k: n[k] for k in NODE_FIELDS if k in n})
        return out

    def snapshot(self, include_workflow=False):
        with self.lock:
            snap = {
                "version": self.version,
                "run": {k: self.run.get(k) for k in
                        ("run_id", "workflow_id", "workflow_name", "workflow_version", "status",
                         "requirement", "elapsed", "started_at", "finished_at", "speed",
                         "demo", "qa_mode", "fail_mode", "concurrency", "stats", "seq",
                         "agent", "recovered", "tasks", "spec_id", "spec_revision", "spec_hash",
                         "mode", "workspace", "artifacts", "approval_history", "failure_reason",
                         "review_policy", "ai_review_policy")},
                "nodes": self._slim_nodes(),
                "edges": [dict(e) for e in self.run["edges"]],
                "events": self.run["events"][-200:],
                "roles": ROLE_META,
                "agents": {"current": self.cfg.get("agent", "mock"),
                           "available": sorted(AGENTS.keys())},
                "settings": SETTINGS.public(),
            }
            snap["run"]["prefetch"] = _prefetch_status(self.run.get("run_id") or "")
            if include_workflow:
                snap["workflow"] = _clone(self.run.get("definition") or self.wf)
            return snap


ENGINE = Engine()


def _ai_review_policy_of(body):
    """把请求里的 ai_review 归一成 auto / on / off。

    兼容前端复选框（true/false）与脚本（"on"/"off"/"auto"）；不认识的值按 auto，
    免得手写错参数把评审静默关掉。
    """
    raw = (body or {}).get("ai_review")
    if isinstance(raw, bool):
        return "on" if raw else "off"
    text = str(raw or "").strip().lower()
    if text in ("on", "1", "true", "yes", "open", "force"):
        return "on"
    if text in ("off", "0", "false", "no", "close", "none"):
        return "off"
    return "auto"


# --------------------------------------------------------------------------
# HTTP 服务
# --------------------------------------------------------------------------
class AutoFlowServer(ThreadingHTTPServer):
    """Windows 下必须关掉 SO_REUSEADDR：否则第二个实例能静默绑定同一端口，
    造成"看起来启动了、打开却是别人的响应"的假象。"""
    daemon_threads = True
    allow_reuse_address = (os.name != "nt")


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "AutoFlow/1.0"

    def log_message(self, fmt, *args):
        pass

    def handle_one_request(self):
        """浏览器取消/刷新会直接断开连接，不必在控制台打印堆栈。"""
        try:
            BaseHTTPRequestHandler.handle_one_request(self)
        except (ConnectionResetError, ConnectionAbortedError, BrokenPipeError):
            self.close_connection = True

    # ---------- 工具 ----------
    def _json(self, obj, code=200):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _file(self, path):
        if not os.path.isfile(path):
            return self._json({"error": "not found", "path": path}, 404)
        ext = os.path.splitext(path)[1].lower()
        ctype = {".html": "text/html; charset=utf-8", ".js": "application/javascript; charset=utf-8",
                 ".css": "text/css; charset=utf-8", ".svg": "image/svg+xml",
                 ".json": "application/json; charset=utf-8"}.get(ext, "application/octet-stream")
        with open(path, "rb") as f:
            body = f.read()
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _body(self):
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except (TypeError, ValueError):
            n = 0
        raw = self.rfile.read(n) if n else b"{}"
        if not raw:
            return {}
        # 客户端不一定声明 charset（部分脚本按本地编码发送）：按声明 → UTF-8 → GBK → latin-1
        # 依次尝试，避免中文审核意见在解码失败时被静默吞成空 body。
        ctype = (self.headers.get("Content-Type") or "").lower()
        declared = re.search(r"charset=([\w-]+)", ctype)
        encodings = ([declared.group(1)] if declared else []) + [
            "utf-8", "gbk", "latin-1"]
        for encoding in encodings:
            try:
                text = raw.decode(encoding)
            except (UnicodeDecodeError, LookupError):
                continue
            try:
                value = json.loads(text)
            except ValueError:
                continue
            return value if isinstance(value, dict) else {}
        return {}

    # ---------- 运行工作区（真实落盘的代码） ----------
    def _workspace_of(self, run_id):
        """当前运行直接用它自己的工作区；历史运行按约定目录找（工作区不删除）。"""
        if not _valid_run_id(run_id):
            return ""
        if ENGINE.run.get("run_id") == run_id and ENGINE.run.get("workspace"):
            return ENGINE.run["workspace"]
        return os.path.join(WORKSPACES_DIR, run_id)

    def _run_files(self, run_id):
        ws_dir = self._workspace_of(run_id)
        live = ENGINE.run if isinstance(ENGINE.run, dict) else {}
        if live.get("run_id") == run_id:
            artifacts = live.get("artifacts") or []
        else:
            artifacts = (ARCHIVE.get(run_id) or {}).get("artifacts") or []
        files = []
        if os.path.isdir(ws_dir):
            try:
                files = tool_agent.Workspace(ws_dir).list("", depth=6)
            except Exception:
                files = []
        # .autflow 是运行内部目录（staging / 报告 / 元数据），.venv 是测试用虚拟环境，
# 都不算项目产物。
        files = [f for f in files
                 if not str((f or {}).get("path", "")).replace("\\", "/").startswith(
                     (".autflow/", ".venv/"))]
        return self._json({"run_id": run_id,
                           "workspace": ws_dir if os.path.isdir(ws_dir) else "",
                           "files": files,
                           "artifacts": artifacts})

    def _run_file(self, run_id):
        qs = parse_qs(urlparse(self.path).query)
        rel = (qs.get("path") or [""])[0]
        ws_dir = self._workspace_of(run_id)
        if not os.path.isdir(ws_dir):
            return self._json({"error": "该运行没有工作区"}, 404)
        try:
            data = tool_agent.Workspace(ws_dir).read(rel, limit=200000)
        except FileNotFoundError:
            return self._json({"error": "文件不存在：" + rel}, 404)
        except Exception as exc:
            return self._json({"error": str(exc)}, 400)
        return self._json({"ok": True, **data})

    # ---------- 成果展示：清单 / 预览 / 下载 / 试运行 ----------
    def _run_record(self, run_id):
        """返回 (运行记录, 节点列表)，兼容实时运行与历史归档两种结构。"""
        live = ENGINE.run if isinstance(ENGINE.run, dict) else {}
        if live.get("run_id") == run_id:
            nodes = live.get("nodes") or {}
            return live, list(nodes.values()) if isinstance(nodes, dict) else list(nodes)
        item = ARCHIVE.get(run_id) or {}
        nodes = item.get("nodes") or {}
        return item, list(nodes.values()) if isinstance(nodes, dict) else list(nodes)

    def _run_deliverable(self, run_id):
        if not _valid_run_id(run_id):
            return self._json({"error": "运行编号无效"}, 404)
        ws_dir = self._workspace_of(run_id)
        run_obj, nodes = self._run_record(run_id)
        if not run_obj and not os.path.isdir(ws_dir):
            return self._json({"error": "run not found"}, 404)
        return self._json(_deliverable_manifest(run_id, ws_dir, run_obj, nodes))

    def _run_diagnose(self, run_id):
        """运行级自诊断：只读汇总问题，并把问题台账写到工作区 .autflow。"""
        if not _valid_run_id(run_id):
            return self._json({"error": "运行编号无效"}, 404)
        ws_dir = self._workspace_of(run_id)
        run_obj, nodes = self._run_record(run_id)
        if not run_obj and not os.path.isdir(ws_dir):
            return self._json({"error": "run not found"}, 404)
        if not isinstance(run_obj, dict):
            run_obj = {}
        if not run_obj.get("run_id"):
            run_obj = dict(run_obj)
            run_obj["run_id"] = run_id
        deliverable = None
        if str(run_obj.get("status") or "") == "SUCCESS":
            try:
                deliverable = _deliverable_manifest(run_id, ws_dir, run_obj, nodes)
            except Exception:
                deliverable = None
        try:
            result = run_diagnose.build_diagnosis(
                run_obj, nodes, workspace=ws_dir, deliverable=deliverable)
        except Exception as exc:
            return self._json({"error": "诊断失败：%s" % exc}, 500)
        return self._json(result)

    def _run_preview(self, run_id, rel_raw):
        """在浏览器中直接访问运行工作区里的静态成果（网页项目在线预览）。"""
        if not _valid_run_id(run_id):
            return self._json({"error": "运行编号无效"}, 404)
        ws_dir = self._workspace_of(run_id)
        if not os.path.isdir(ws_dir):
            return self._json({"error": "该运行没有工作区"}, 404)
        rel = unquote(rel_raw or "").strip().replace("\\", "/").lstrip("/")
        full = _workspace_path(ws_dir, rel) if rel else os.path.realpath(ws_dir)
        if not full:
            return self._json({"error": "非法路径"}, 400)
        if os.path.isdir(full):
            index = os.path.join(full, "index.html")
            if not os.path.isfile(index):
                return self._json({"error": "目录下没有 index.html"}, 404)
            path_only = self.path.split("?", 1)[0]
            if not path_only.endswith("/"):
                # 目录入口补斜杠，保证页面里的相对资源路径正确解析
                query = self.path.split("?", 1)[1] if "?" in self.path else ""
                self.send_response(302)
                self.send_header("Location", path_only + "/" + (("?" + query) if query else ""))
                self.end_headers()
                return
            full = index
        if not os.path.isfile(full):
            # 单页应用回退：无扩展名的路由跳回入口页
            if "." not in os.path.basename(rel or ""):
                layout = _deliverable_layout(ws_dir, _deliverable_rel_paths(ws_dir))
                if layout.get("web_entry"):
                    parent = os.path.dirname(layout["web_entry"])
                    target = "/api/runs/%s/preview/%s" % (
                        run_id, (parent + "/") if parent else "")
                    self.send_response(302)
                    self.send_header("Location", target)
                    self.end_headers()
                    return
            return self._json({"error": "文件不存在：" + (rel or "")}, 404)
        ext = os.path.splitext(full)[1].lower()
        if ext not in DELIVERABLE_STATIC_EXTS:
            return self._json({"error": "该文件不是可在浏览器中预览的静态资源（可用「查看文件」阅读源码）"}, 404)
        try:
            with open(full, "rb") as fh:
                data = fh.read()
        except OSError as exc:
            return self._json({"error": "读取失败：%s" % exc}, 404)
        self.send_response(200)
        self.send_header("Content-Type", _PREVIEW_MIME.get(ext, "application/octet-stream"))
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def _run_download(self, run_id):
        """把一次运行的交付物打成 zip 供下载。"""
        if not _valid_run_id(run_id):
            return self._json({"error": "运行编号无效"}, 404)
        ws_dir = self._workspace_of(run_id)
        if not os.path.isdir(ws_dir):
            return self._json({"error": "该运行没有工作区"}, 404)
        files = _deliverable_rel_paths(ws_dir)
        if not files:
            return self._json({"error": "该运行没有可下载的交付文件"}, 404)
        buf = io.BytesIO()
        try:
            with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
                for rel in files:
                    full = _workspace_path(ws_dir, rel)
                    if full and os.path.isfile(full) and not os.path.islink(full):
                        zf.write(full, arcname=rel)
        except OSError as exc:
            return self._json({"error": "打包失败：%s" % exc}, 500)
        data = buf.getvalue()
        filename = "autflow-%s.zip" % run_id
        self.send_response(200)
        self.send_header("Content-Type", "application/zip")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Content-Disposition", 'attachment; filename="%s"' % filename)
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def _service_stop(self, run_id):
        """终止并清理某个运行的后台试用服务。"""
        with _SERVICES_LOCK:
            item = _SERVICES.pop(run_id, None)
        if not item:
            return None
        proc = item.get("proc")
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                try:
                    proc.kill()
                    proc.wait(timeout=3)
                except Exception:
                    pass
            except Exception:
                pass
        log_path = item.get("log_path") or ""
        if log_path:
            try:
                os.remove(log_path)
            except OSError:
                pass
        return item

    def _run_service_status(self, run_id):
        if not _valid_run_id(run_id):
            return self._json({"ok": False, "message": "运行编号无效"}, 404)
        with _SERVICES_LOCK:
            item = _SERVICES.get(run_id)
            if item and item.get("proc") is not None and item["proc"].poll() is None:
                return self._json({"ok": True, "running": True, "url": item["url"],
                                   "port": item["port"], "entry": item["entry"],
                                   "command": item["command"],
                                   "started_at": item["started_at"]})
            if item:
                _SERVICES.pop(run_id, None)
        return self._json({"ok": True, "running": False})

    def _run_service_stop(self, run_id):
        if not _valid_run_id(run_id):
            return self._json({"ok": False, "message": "运行编号无效"}, 404)
        item = self._service_stop(run_id)
        return self._json({"ok": True, "stopped": bool(item)})

    def _run_service_start(self, run_id, body):
        """后台启动交付入口并识别本机访问地址，供成果展示内嵌试用。"""
        if not _valid_run_id(run_id):
            return self._json({"ok": False, "message": "运行编号无效"}, 404)
        ws_dir = self._workspace_of(run_id)
        if not os.path.isdir(ws_dir):
            return self._json({"ok": False, "message": "该运行没有工作区"}, 404)
        run_obj, _nodes = self._run_record(run_id)
        status = str(run_obj.get("status") or "")
        if status != "SUCCESS":
            return self._json({
                "ok": False,
                "message": "运行尚未成功结束（当前状态：%s），在线试用仅在测试全部通过后开放"
                           % (status or "未知"),
            }, 409)
        body = body if isinstance(body, dict) else {}
        layout = _deliverable_layout(ws_dir, _deliverable_rel_paths(ws_dir))
        entry = str(body.get("entry") or "").strip().replace("\\", "/")
        if not entry:
            entry = layout.get("entry") or ""
        if not entry:
            return self._json({"ok": False, "message": "没有识别到可启动的程序入口"}, 400)
        full = _workspace_path(ws_dir, entry)
        if not full or not os.path.isfile(full):
            return self._json({"ok": False, "message": "入口文件不存在：" + entry}, 400)
        cmd, problem = _deliverable_service_cmd(
            entry, test_unit.venv_python(ws_dir) or None)
        if not cmd:
            return self._json({"ok": False, "message": problem or "不支持的入口"}, 400)
        raw_args = body.get("args")
        if isinstance(raw_args, str):
            try:
                args = shlex.split(raw_args)
            except ValueError as exc:
                return self._json({"ok": False, "message": "参数格式有误：%s" % exc}, 400)
        elif isinstance(raw_args, list):
            args = [str(a) for a in raw_args]
        else:
            args = []
        cmd += args
        self._service_stop(run_id)
        sock = socket.socket()
        try:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        finally:
            sock.close()
        env = os.environ.copy()
        env["PYTHONIOENCODING"] = "utf-8"
        env["PYTHONUTF8"] = "1"
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        env["PORT"] = str(port)
        env["APP_PORT"] = str(port)
        env["HOST"] = "127.0.0.1"
        env["APP_HOST"] = "127.0.0.1"
        fd, log_path = tempfile.mkstemp(prefix="autflow-serve-", suffix=".log")
        os.close(fd)
        log_file = open(log_path, "ab")
        try:
            proc = subprocess.Popen(cmd, cwd=ws_dir, stdout=log_file,
                                    stderr=subprocess.STDOUT,
                                    stdin=subprocess.DEVNULL, env=env)
        except OSError as exc:
            log_file.close()
            try:
                os.remove(log_path)
            except OSError:
                pass
            return self._json({"ok": False, "message": "无法启动程序：%s" % exc}, 500)
        log_file.close()
        url = ""
        port_seen = 0
        started = time.time()
        url_re = re.compile(
            r"https?://(?:127\.0\.0\.1|localhost|0\.0\.0\.0|\[::1\]|\*):(\d+)", re.I)

        def _log_text():
            try:
                with open(log_path, "r", encoding="utf-8", errors="replace") as fh:
                    return fh.read()[-4000:]
            except OSError:
                return ""

        while time.time() - started < 10:
            if proc.poll() is not None:
                text = _log_text()
                try:
                    os.remove(log_path)
                except OSError:
                    pass
                return self._json({
                    "ok": False,
                    "message": "服务启动后立即退出（退出码 %s）" % proc.returncode,
                    "log": text,
                }, 500)
            try:
                with open(log_path, "rb") as fh:
                    text = fh.read().decode("utf-8", "replace")
            except OSError:
                text = ""
            found = url_re.search(text)
            if found:
                port_seen = int(found.group(1))
                url = "http://127.0.0.1:%d" % port_seen
                break
            time.sleep(0.15)
        if not url:
            try:
                proc.terminate()
                proc.wait(timeout=2)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
            text = _log_text()
            try:
                os.remove(log_path)
            except OSError:
                pass
            return self._json({
                "ok": False,
                "message": "服务在 10 秒内没有输出本机可访问地址（如 http://127.0.0.1:<端口>）；"
                           "请确认入口会监听端口并打印地址",
                "log": text,
            }, 400)
        item = {"proc": proc, "url": url, "port": port_seen, "entry": entry,
                "command": cmd, "log_path": log_path, "started_at": time.time(),
                "pid": proc.pid}
        with _SERVICES_LOCK:
            _SERVICES[run_id] = item
        return self._json({"ok": True, "running": True, "url": url, "port": port_seen,
                           "entry": entry, "command": cmd, "log": _log_text(),
                           "started_at": item["started_at"]})

    def _run_execute(self, run_id, body):
        """试运行命令行成果：仅当运行已成功结束（测试通过）时开放。"""
        if not _valid_run_id(run_id):
            return self._json({"ok": False, "message": "运行编号无效"}, 404)
        ws_dir = self._workspace_of(run_id)
        if not os.path.isdir(ws_dir):
            return self._json({"ok": False, "message": "该运行没有工作区"}, 404)
        run_obj, _nodes = self._run_record(run_id)
        status = str(run_obj.get("status") or "")
        if status != "SUCCESS":
            return self._json({
                "ok": False,
                "message": "运行尚未成功结束（当前状态：%s），成果试运行仅在测试全部通过后开放"
                           % (status or "未知"),
            }, 409)
        body = body if isinstance(body, dict) else {}
        layout = _deliverable_layout(ws_dir, _deliverable_rel_paths(ws_dir))
        entry = str(body.get("entry") or "").strip().replace("\\", "/")
        if not entry:
            entry = layout.get("entry") or ""
        if not entry:
            return self._json({
                "ok": False,
                "message": "没有识别到可执行的程序入口（仅支持 Python / Node.js 命令行程序，网页成果请用在线预览）",
            }, 400)
        full = _workspace_path(ws_dir, entry)
        if not full or not os.path.isfile(full):
            return self._json({"ok": False, "message": "入口文件不存在：" + entry}, 400)
        ext = os.path.splitext(full)[1].lower()
        if ext == ".py":
            cmd, problem = _python_entry_command(entry)
            if not cmd:
                return self._json({"ok": False, "message": problem or "不支持的试运行入口"}, 400)
        elif ext in (".js", ".mjs", ".cjs"):
            node = shutil.which("node")
            if not node:
                return self._json({"ok": False, "message": "未找到 Node.js（node），无法试运行该程序"}, 400)
            cmd = [node, entry]
        else:
            return self._json({
                "ok": False,
                "message": "不支持的试运行入口：%s（支持 .py / .js / .mjs / .cjs；网页成果请用在线预览）" % entry,
            }, 400)
        raw_args = body.get("args")
        if isinstance(raw_args, str):
            try:
                args = shlex.split(raw_args)
            except ValueError as exc:
                return self._json({"ok": False, "message": "参数格式有误：%s" % exc}, 400)
        elif isinstance(raw_args, list):
            args = [str(a) for a in raw_args]
        else:
            args = []
        cmd += args
        try:
            timeout = int(body.get("timeout") or 10)
        except (TypeError, ValueError):
            timeout = 10
        timeout = max(1, min(timeout, 30))
        stdin_text = body.get("stdin")
        if not isinstance(stdin_text, str) or not stdin_text:
            stdin_text = None
        env = os.environ.copy()
        env["PYTHONIOENCODING"] = "utf-8"
        env["PYTHONUTF8"] = "1"
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        started = time.time()
        try:
            cp = subprocess.run(cmd, cwd=ws_dir, input=stdin_text, capture_output=True,
                                text=True, encoding="utf-8", errors="replace",
                                timeout=timeout, env=env)
            return self._json({
                "ok": True, "command": cmd, "entry": entry,
                "exit_code": cp.returncode,
                "stdout": (cp.stdout or "")[-20000:],
                "stderr": (cp.stderr or "")[-20000:],
                "duration_ms": int((time.time() - started) * 1000),
                "timed_out": False,
            })
        except subprocess.TimeoutExpired as exc:
            def _as_text(value):
                if isinstance(value, bytes):
                    return value.decode("utf-8", "replace")
                return value or ""
            return self._json({
                "ok": True, "command": cmd, "entry": entry, "exit_code": None,
                "stdout": _as_text(exc.stdout)[-20000:],
                "stderr": _as_text(exc.stderr)[-20000:],
                "duration_ms": int((time.time() - started) * 1000),
                "timed_out": True,
                "message": "运行超时（超过 %d 秒），已终止" % timeout,
            })
        except OSError as exc:
            return self._json({"ok": False, "message": "无法启动程序：%s" % exc}, 500)

    def _test_review_payload(self, node_id):
        with ENGINE.lock:
            node = (ENGINE.run.get("nodes") or {}).get(node_id)
            if not node:
                return self._json({"ok": False, "message": "节点不存在"}, 404)
            if node.get("kind") != "verification":
                return self._json({"ok": False, "message": "该节点不是测试单元"}, 400)
            output = node.get("output") or {}
            task = ENGINE._task_of(node)
            acceptance = test_unit.acceptance_spec(task or node)
            return self._json({
                "ok": True,
                "node_id": node_id,
                "status": node.get("status"),
                "test_phase": node.get("test_phase"),
                "review": node.get("test_review") or {},
                "acceptance": acceptance,
                "acceptance_map": output.get("acceptance_map") or {},
                "uncovered_acceptance": node.get("uncovered_acceptance") or [],
                "files": node.get("test_files") or [],
                "code": output.get("staged_code") or [],
                "report": node.get("test_report") or {},
                "report_path": node.get("test_report_path") or "",
                "rework_context": node.get("rework_context") or "",
                "rollback_count": node.get("rollback_count") or 0,
                "max_rollbacks": (3 if node.get("max_rollbacks") is None
                                  else node.get("max_rollbacks")),
            })

    # ---------- 路由 ----------
    def do_GET(self):
        path = urlparse(self.path).path
        if path in ("/", "/index.html"):
            return self._file(os.path.join(STATIC_DIR, "index.html"))
        if path.startswith("/static/"):
            return self._file(os.path.join(STATIC_DIR, path[len("/static/"):]))
        if path == "/api/state":
            return self._json(ENGINE.snapshot(include_workflow=True))
        if path == "/api/editor":
            return self._json(self._editor_payload())
        if path == "/api/workflows":
            return self._json({"workflows": STORE.list()})
        if path == "/api/templates":
            return self._json({"templates": list_templates()})
        if path == "/api/specs":
            return self._json({"specs": SPECS.list()})
        if path == "/api/runs":
            return self._json({"runs": ARCHIVE.list()})
        parts = [p for p in path.split("/") if p]
        if len(parts) == 4 and parts[0] == "api" and parts[1] == "runs" and parts[3] == "files":
            return self._run_files(parts[2])
        if len(parts) == 4 and parts[0] == "api" and parts[1] == "runs" and parts[3] == "file":
            return self._run_file(parts[2])
        if len(parts) == 4 and parts[0] == "api" and parts[1] == "runs" and parts[3] == "deliverable":
            return self._run_deliverable(parts[2])
        if len(parts) == 4 and parts[0] == "api" and parts[1] == "runs" and parts[3] == "diagnose":
            return self._run_diagnose(parts[2])
        if len(parts) == 4 and parts[0] == "api" and parts[1] == "runs" and parts[3] == "download":
            return self._run_download(parts[2])
        if len(parts) >= 4 and parts[0] == "api" and parts[1] == "runs" and parts[3] == "preview":
            return self._run_preview(parts[2], "/".join(parts[4:]))
        if len(parts) == 4 and parts[0] == "api" and parts[1] == "runs" and parts[3] == "service":
            return self._run_service_status(parts[2])
        if len(parts) == 4 and parts[0] == "api" and parts[1] == "nodes" and parts[3] == "test-review":
            return self._test_review_payload(parts[2])
        if len(parts) == 4 and parts[0] == "api" and parts[1] == "nodes" and parts[3] == "contract":
            query = parse_qs(urlparse(self.path).query)
            payload, status = contract_gate_payload(
                parts[2], (query.get("run_id") or [""])[0])
            return self._json(payload, status)
        if len(parts) == 3 and parts[0] == "api" and parts[1] == "runs":
            item = ARCHIVE.get(parts[2])
            if not item:
                return self._json({"error": "run not found"}, 404)
            return self._json({"run": item})
        if len(parts) == 3 and parts[0] == "api" and parts[1] == "specs":
            spec = SPECS.get(parts[2])
            if not spec:
                return self._json({"error": "spec not found"}, 404)
            return self._json({"spec": spec})
        if len(parts) == 3 and parts[0] == "api" and parts[1] == "plan":
            session = PLANNER.get(parts[2])
            if not session:
                return self._json({"ok": False, "message": "规划会话不存在"}, 404)
            return self._json({"ok": True, "session": session})
        if len(parts) == 3 and parts[0] == "api" and parts[1] == "workflows":
            wf = STORE.get(parts[2])
            if not wf:
                return self._json({"error": "workflow not found"}, 404)
            return self._json({"workflow": wf})
        if len(parts) == 4 and parts[0] == "api" and parts[1] == "workflows" and parts[3] == "versions":
            wf = STORE.get(parts[2])
            if not wf:
                return self._json({"error": "workflow not found"}, 404)
            return self._json({"versions": [
                {"version": v["version"], "created_at": v["created_at"], "note": v["note"],
                 "nodes": len(v["definition"].get("nodes", [])),
                 "edges": len(v["definition"].get("edges", []))}
                for v in wf["versions"]]})
        if path == "/api/workflow":
            wf = _clone(ENGINE.wf)
            ok, errors, warnings, stats = validate_workflow(wf)
            return self._json({"workflow": wf, "valid": ok, "errors": errors,
                               "warnings": warnings, "stats": stats})
        if path == "/api/stream":
            return self._stream()
        if path == "/api/agents":
            current = ENGINE.cfg.get("agent", "mock") if LOCAL_CODE_EXECUTION_ENABLED else "mock"
            return self._json({"current": current,
                               "available": sorted(AGENTS.keys()),
                               "mode": ENGINE.run.get("mode"),
                               "local_code_execution": LOCAL_CODE_EXECUTION_ENABLED,
                               "settings": SETTINGS.public()})
        if path == "/api/settings":
            return self._json({"settings": SETTINGS.public()})
        if path == "/api/ais":
            pub = SETTINGS.public()
            return self._json({"ok": True, "ais": pub["ais"],
                               "role_ais": pub["role_ais"],
                               "part_ais": pub["part_ais"],
                               "primary": pub["primary"],
                               "presets": pub["presets"],
                               "parts": [{"id": x["id"], "label": x["label"],
                                          "color": x["color"]} for x in PARTS]})
        if path == "/api/health":
            return self._json({"ok": True, "ts": time.time(),
                               "mode": ENGINE.run.get("mode")})
        return self._json({"error": "not found"}, 404)

    def do_PUT(self):
        path = urlparse(self.path).path
        parts = [p for p in path.split("/") if p]
        if len(parts) == 3 and parts[0] == "api" and parts[1] == "workflows":
            return self._save_definition(parts[2], self._body())
        if len(parts) == 3 and parts[0] == "api" and parts[1] == "specs":
            return self._save_spec(parts[2], self._body())
        return self._json({"error": "not found"}, 404)

    def do_DELETE(self):
        path = urlparse(self.path).path
        body = self._body()   # 顺带读掉请求体，避免 keep-alive 连接里残留的 body 污染下一个请求
        parts = [p for p in path.split("/") if p]
        try:
            if len(parts) == 3 and parts[0] == "api" and parts[1] == "specs":
                return self._delete_spec(parts[2])
            if len(parts) == 2 and parts[0] == "api" and parts[1] == "specs":
                return self._delete_specs(body)
        except Exception as exc:   # noqa: BLE001 - 兜底：把异常变成可读 JSON，不要返回空响应
            import traceback
            print("[delete] %s failed: %r" % (path, exc), file=sys.stderr, flush=True)
            traceback.print_exc()
            return self._json({"ok": False, "message": "删除失败：%s: %s" % (type(exc).__name__, exc)}, 500)
        return self._json({"error": "not found"}, 404)

    # ---------- 定义编辑 ----------
    def _editor_payload(self):
        wid = STORE.default_id()
        wf = STORE.get(wid) if wid else None
        if not wf:
            return {"ok": False, "message": "仓库中没有工作流"}
        return {
            "ok": True,
            "workflow_id": wf["id"],
            "name": wf["name"],
            "requirement": wf.get("requirement", ""),
            "draft": wf["draft"],
            "versions": [{"version": v["version"], "created_at": v["created_at"],
                          "note": v["note"],
                          "nodes": len(v["definition"].get("nodes", [])),
                          "edges": len(v["definition"].get("edges", []))}
                         for v in wf["versions"]],
            "run": {"status": ENGINE.run["status"], "version": ENGINE.wf.get("version")},
            "roles": ROLE_META,
        }

    def _save_definition(self, wf_id, body):
        definition = body.get("definition")
        if not isinstance(definition, dict):
            return self._json({"ok": False, "message": "请求缺少 definition"}, 400)
        ok, errors, warnings, stats = validate_workflow(definition)
        if not ok:
            return self._json({"ok": False, "message": "校验未通过，草稿未保存",
                               "errors": errors, "warnings": warnings}, 400)
        draft, err = STORE.save_draft(wf_id, _clone(definition), body.get("name"))
        if err:
            return self._json({"ok": False, "message": err}, 404)
        return self._json({"ok": True, "message": "草稿已保存", "draft": draft,
                           "warnings": warnings, "stats": stats})

    # ---------- 设计规格 ----------
    def _unchecked_frozen_spec(self, body):
        """普通规格保存接口不得绕过契约校验直接把需求标成冻结。"""
        meta = body.get("requirements") if isinstance(body, dict) else None
        if not isinstance(meta, dict) or meta.get("status") != "frozen":
            return None
        problems = contract_mod.spec_contract_problems(body)
        if not problems:
            return None
        return self._json({
            "ok": False,
            "message": "需求文档的契约校验未通过，不能冻结",
            "errors": problems,
            "code": "E-CONTRACT",
        }, 409)

    def _create_spec(self, body):
        blocked = self._unchecked_frozen_spec(body)
        if blocked:
            return blocked
        try:
            spec = SPECS.create(body)
        except SpecError as exc:
            return self._json({"ok": False, "message": str(exc)}, 400)
        return self._json({"ok": True, "message": "规格已创建", "spec": spec})

    def _save_spec(self, spec_id, body):
        blocked = self._unchecked_frozen_spec(body)
        if blocked:
            return blocked
        try:
            spec, err = SPECS.update(spec_id, body)
        except SpecError as exc:
            return self._json({"ok": False, "message": str(exc)}, 400)
        if err:
            return self._json({"ok": False, "message": err}, 404)
        return self._json({"ok": True, "message": "规格已保存", "spec": spec})

    def _delete_spec(self, spec_id):
        ok, info = SPECS.delete(spec_id)
        if not ok:
            return self._json({"ok": False, "message": info}, 404)
        return self._json({"ok": True, "message": "规格「%s」已删除" % info,
                           "spec_id": spec_id, "specs": SPECS.list()})

    def _delete_specs(self, body):
        """批量删除规格：body = {"ids": ["SP1", "SP2", ...]}"""
        raw = body.get("ids")
        if not isinstance(raw, list):
            return self._json({"ok": False, "message": "ids 必须是数组"}, 400)
        ids, seen = [], set()
        for item in raw[:200]:
            spec_id = str(item or "").strip()
            if spec_id and spec_id not in seen:
                seen.add(spec_id)
                ids.append(spec_id)
        if not ids:
            return self._json({"ok": False, "message": "没有选中要删除的规格"}, 400)
        deleted, missing = SPECS.delete_many(ids)
        if not deleted:
            return self._json({"ok": False, "message": "选中的规格都不存在",
                               "missing": missing}, 404)
        message = "已删除 %d 份规格" % len(deleted)
        if missing:
            message += "；另有 %d 份已不存在" % len(missing)
        return self._json({"ok": True, "message": message, "deleted": deleted,
                           "missing": missing, "specs": SPECS.list()})

    def _decompose_spec(self, spec_id):
        """规格 → 任务清单。只读：分解结果由前端暂存，正式编排在 T4 落库。"""
        spec = SPECS.get(spec_id)
        if not spec:
            return self._json({"ok": False, "message": "规格不存在"}, 404)
        result = PM_AGENT.decompose(spec)
        return self._json({
            "ok": True,
            "message": "已拆出 %d 条任务" % len(result["tasks"]),
            "spec": {"id": spec["id"], "name": spec["name"],
                     "revision": spec.get("revision"), "content_hash": spec.get("content_hash")},
            "tasks": result["tasks"],
            "trace": result["trace"],
            "stats": result["stats"],
        })

    def _plan_spec(self, spec_id, body):
        """规格 → 任务清单 → DAG：编排后直接落库为当前草稿，画布随即显示。"""
        spec = SPECS.get(spec_id)
        if not spec:
            return self._json({"ok": False, "message": "规格不存在"}, 404)
        if ENGINE.run["status"] not in ("IDLE", "SUCCESS", "FAILED", "CANCELLED"):
            return self._json({"ok": False, "message": "运行进行中，暂不能重建草稿"}, 409)
        req_meta = spec.get("requirements") or {}
        if req_meta and req_meta.get("status") != "frozen":
            return self._json({
                "ok": False,
                "message": "规格当前不是已冻结状态（%s），请先重新讨论并冻结"
                           % (req_meta.get("status") or "未冻结"),
                "code": "E-SPEC-NOT-FROZEN",
            }, 409)
        spec_problems = contract_mod.spec_contract_problems(spec)
        if spec_problems:
            return self._json({
                "ok": False,
                "message": "规格契约校验未通过，不能编排",
                "errors": spec_problems,
                "code": "E-CONTRACT",
            }, 409)

        wid = STORE.default_id()
        wf = STORE.get(wid) if wid else None
        if not wf:
            return self._json({"ok": False, "message": "仓库中没有工作流"}, 404)

        tasks = PM_AGENT.decompose(spec)["tasks"]
        try:
            definition, meta = plan_from_tasks(spec, tasks,
                                               body.get("template") or "default")
        except TemplateError as exc:
            return self._json({"ok": False, "message": str(exc)}, 400)
        if meta.get("contract_errors"):
            return self._json({
                "ok": False,
                "message": "生成的契约校验未通过，不能保存草稿",
                "errors": meta.get("contract_errors") or [],
                "code": "E-CONTRACT",
            }, 409)
        ok, errors, warnings, stats = validate_workflow(definition)
        if not ok:
            # 编排器自检失败：不写入仓库，把问题原样抛回
            return self._json({"ok": False, "message": "编排出的图未通过校验",
                               "errors": errors}, 500)

        draft, err = STORE.save_draft(wid, definition, name=definition["name"],
                                      requirement=definition["requirement"], dirty=False)
        if err:
            return self._json({"ok": False, "message": err}, 404)
        ENGINE.load(definition)      # 画布与运行时快照保持一致
        return self._json({"ok": True,
                           "message": "已按规格编排 %d 条任务" % len(tasks),
                           "draft": draft, "tasks": tasks, "trace": meta["trace"],
                           "stats": stats, "warnings": warnings,
                           "template": meta["template"],
                           "spec_revision": definition.get("spec_revision"),
                           "spec_hash": definition.get("spec_hash")})

    def _plan_discuss(self, spec_id, body):
        """开一场多智能体规划讨论：角色各自发言 → 汇总成任务清单。

        讨论本身不动仓库、不动运行，只产出一份"待确认的任务清单"；
        真正生成工作流要再调 `POST /api/plan/{sid}`（apply），
        这样"讨论"可以随便重开，不会污染当前草稿。
        """
        spec = SPECS.get(spec_id)
        if not spec:
            return self._json({"ok": False, "message": "规格不存在"}, 404)
        pub = SETTINGS.public()
        if not pub.get("any_active"):
            return self._json({"ok": False, "code": "E-AGENT",
                               "message": "多智能体讨论需要真实模型：点右上角「模拟」"
                                          "填入 Base URL 与 API Key 并勾选「使用真实模型执行」"}, 400)
        modules = spec.get("modules") or []
        if not modules and not (spec.get("body") or "").strip():
            return self._json({"ok": False,
                               "message": "规格里既没有模块也没有正文，没什么可讨论的"}, 400)
        role_ais = dict(SETTINGS.data.get("role_ais") or {})
        role_ais.update({str(k): str(v) for k, v in (body.get("role_ais") or {}).items()
                         if v})
        session = PLANNER.start(spec, body.get("template") or "default",
                                {"role_ais": role_ais})
        return self._json({"ok": True, "session_id": session["id"],
                           "session": PLANNER.get(session["id"])})

    def _requirements_discuss(self, body):
        """从用户的详细构想启动讨论，讨论结束后只产出需求规格草案。"""
        idea = str(body.get("idea") or "").strip()
        if len(idea) < 20:
            return self._json({"ok": False,
                               "message": "请至少写 20 个字，说明目标、用户或核心场景"}, 400)
        if len(idea) > 12000:
            return self._json({"ok": False, "message": "构想过长，最多 12000 字"}, 400)
        raw_rounds = body.get("max_rounds", multi_agent.DEFAULT_DISCUSSION_ROUNDS)
        try:
            max_rounds = int(raw_rounds)
        except (TypeError, ValueError):
            return self._json({"ok": False,
                               "message": "讨论轮数上限必须是 1–%d 的整数"
                                           % multi_agent.MAX_DISCUSSION_ROUNDS}, 400)
        if (isinstance(raw_rounds, bool)
                or isinstance(raw_rounds, float) and raw_rounds != max_rounds
                or not 1 <= max_rounds <= multi_agent.MAX_DISCUSSION_ROUNDS):
            return self._json({"ok": False,
                               "message": "讨论轮数上限必须是 1–%d 的整数"
                                           % multi_agent.MAX_DISCUSSION_ROUNDS}, 400)
        if not SETTINGS.public().get("any_active"):
            return self._json({"ok": False, "code": "E-AGENT",
                               "message": "需求讨论需要启用真实模型，请先配置模型地址与密钥"}, 400)
        role_ais = dict(SETTINGS.data.get("role_ais") or {})
        role_ais.update({str(key): str(value)
                         for key, value in (body.get("role_ais") or {}).items() if value})
        idea_spec = {
            "name": "用户构想",
            "summary": idea[:200],
            "body": idea,
            "modules": [],
            "constraints": [],
        }
        session = PLANNER.start(
            idea_spec, body.get("template") or "default",
            {"mode": "requirements", "role_ais": role_ais,
             "max_rounds": max_rounds})
        return self._json({"ok": True, "session_id": session["id"],
                           "session": PLANNER.get(session["id"])})

    def _plan_apply(self, sid, body):
        """把讨论产出的任务清单编排成 DAG 并落库为当前草稿。"""
        session = PLANNER.get(sid)
        if not session:
            return self._json({"ok": False, "message": "规划会话不存在"}, 404)
        if session["status"] == "running":
            return self._json({"ok": False, "message": "讨论还没结束"}, 409)
        if session.get("mode") == "requirements":
            return self._apply_requirements(session)
        if session["status"] != "done" or not session["tasks"]:
            err = (session.get("error") or {}).get("message") or session.get("stage")
            return self._json({"ok": False,
                               "message": "这次讨论没有产出可用任务：%s" % (err or "未知原因")},
                              409)
        consensus = session.get("consensus") or {}
        if consensus.get("status") == "blocked" and not session.get("human_decision"):
            return self._json({"ok": False, "code": "E-CONSENSUS",
                               "consensus": consensus,
                               "message": "讨论没达成共识（%s）。请先「接受当前清单」或让相关角色继续讨论"
                                          % "；".join(consensus.get("unresolved") or [])[:160]},
                              409)
        if ENGINE.run["status"] not in ("IDLE", "SUCCESS", "FAILED", "CANCELLED"):
            return self._json({"ok": False, "message": "运行进行中，暂不能重建草稿"}, 409)
        spec = SPECS.get(session["spec_id"]) or {}
        if not spec:
            return self._json({"ok": False, "message": "规格已被删除"}, 404)
        wid = STORE.default_id()
        wf = STORE.get(wid) if wid else None
        if not wf:
            return self._json({"ok": False, "message": "仓库中没有工作流"}, 404)

        template = body.get("template") or session.get("template") or "default"
        tasks = session["tasks"]
        req_meta = spec.get("requirements") or {}
        if req_meta and req_meta.get("status") != "frozen":
            return self._json({
                "ok": False,
                "message": "规格当前不是已冻结状态（%s），请先重新讨论并冻结"
                           % (req_meta.get("status") or "未冻结"),
                "code": "E-SPEC-NOT-FROZEN",
            }, 409)
        spec_problems = contract_mod.spec_contract_problems(spec)
        if spec_problems:
            return self._json({"ok": False,
                               "message": "规格契约校验未通过，不能编排",
                               "errors": spec_problems,
                               "code": "E-CONTRACT"}, 409)
        try:
            definition, meta = plan_from_tasks(spec, tasks, template)
        except TemplateError as exc:
            return self._json({"ok": False, "message": str(exc)}, 400)
        if meta.get("contract_errors"):
            return self._json({"ok": False,
                               "message": "生成的契约校验未通过，不能保存草稿",
                               "errors": meta.get("contract_errors") or [],
                               "code": "E-CONTRACT"}, 409)
        ok, errors, warnings, stats = validate_workflow(definition)
        if not ok:
            return self._json({"ok": False, "message": "讨论产出的任务编排成的图未通过校验",
                               "errors": errors}, 500)

        draft, err = STORE.save_draft(wid, definition, name=definition["name"],
                                      requirement=definition["requirement"], dirty=False)
        if err:
            return self._json({"ok": False, "message": err}, 404)
        ENGINE.load(definition)
        return self._json({"ok": True,
                           "message": "已按 AI 讨论结果编排 %d 条任务" % len(tasks),
                           "draft": draft, "tasks": tasks,
                           "trace": meta["trace"] + session.get("trace", []),
                           "stats": stats, "warnings": warnings,
                           "template": meta["template"],
                           "discussion": {"session_id": sid,
                                          "minutes": len(session["minutes"]),
                                          "fixes": session.get("fixes") or [],
                                          "usage": session.get("usage") or {}},
                           "spec_revision": definition.get("spec_revision"),
                           "spec_hash": definition.get("spec_hash")})

    def _apply_requirements(self, session):
        """把冻结的需求文档落成规格；同一会话再次采纳 = 升版本写回，不建重复条目。"""
        doc = session.get("requirements") or {}
        if session.get("status") != "done" or not doc:
            err = (session.get("error") or {}).get("message") or session.get("stage")
            return self._json({"ok": False,
                               "message": "需求文档还没有冻结：%s"
                                          % (err or "门禁未通过")}, 409)
        meta = dict(doc.get("requirements") or {})
        sid = session["id"]
        spec_id = session.get("spec_id") or ""
        old = SPECS.get(spec_id) if spec_id else None
        try:
            version = max(1, _req_int(meta.get("version"), 1))
            if old:
                version = max(version, _req_int(
                    (old.get("requirements") or {}).get("version"), 0) + 1)
        except (TypeError, ValueError):
            version = 1
        meta["status"] = "frozen"
        meta["version"] = version
        payload = {"name": doc.get("name") or "需求文档",
                   "summary": doc.get("summary") or "",
                   "body": doc.get("body") or "",
                   "modules": doc.get("modules") or [],
                   "constraints": doc.get("constraints") or [],
                   "requirements": meta}
        problems = contract_mod.spec_contract_problems(payload)
        if problems:
            with PLANNER.lock:
                session["contract_problems"] = list(problems)
                session["status"] = "needs_decision"
                session["stage"] = ("冻结前契约校验未通过 · %d 个冲突，"
                                    "请让 AI 按冲突修订" % len(problems))
            return self._json({
                "ok": False,
                "message": "需求文档的契约校验未通过，不能冻结",
                "errors": problems,
                "code": "E-CONTRACT",
                "session_id": sid,
            }, 409)
        if old:
            spec, err = SPECS.update(spec_id, payload)
            if err:
                return self._json({"ok": False, "message": err}, 404)
            message = "已把需求文档 v%d 写回规格「%s」" % (version, spec.get("name"))
        else:
            spec = SPECS.create(payload)
            with PLANNER.lock:
                session["spec_id"] = spec.get("id")
            message = "已冻结需求文档 v%d 为规格「%s」（%d 个模块）" % (
                version, spec.get("name"), len(spec.get("modules") or []))
        return self._json({"ok": True, "message": message, "spec": spec,
                           "session_id": sid,
                           "requirements": {"version": version,
                                            "counts": meta.get("gate_counts") or {},
                                            "decisions": len(meta.get("decisions") or [])}})

    def _preview_spec(self, spec_id, body):
        """只读预演：把规格编排成 DAG 交给前端画在画布上，不写仓库、不动草稿与版本。

        与 _plan_spec 的区别只有一句：**不落库**。所以「分解预览」可以随便点，
        退出时画布自然回到原来的定义，不需要回滚任何状态。
        """
        spec = SPECS.get(spec_id)
        if not spec:
            return self._json({"ok": False, "message": "规格不存在"}, 404)
        if ENGINE.run["status"] not in ("IDLE", "SUCCESS", "FAILED", "CANCELLED"):
            return self._json({"ok": False,
                               "message": "运行进行中，画布正在跟随运行状态，稍后再预览"}, 409)
        spec_problems = contract_mod.spec_contract_problems(spec)
        result = PM_AGENT.decompose(spec)
        tasks = result["tasks"]
        try:
            definition, meta = plan_from_tasks(spec, tasks,
                                               body.get("template") or "default")
        except TemplateError as exc:
            return self._json({"ok": False, "message": str(exc)}, 400)
        preview_contract = list(spec_problems)
        for problem in meta.get("contract_errors") or []:
            if problem not in preview_contract:
                preview_contract.append(problem)
        ok, errors, warnings, stats = validate_workflow(definition)
        if not ok:
            return self._json({"ok": False, "message": "预演出的图未通过校验",
                               "errors": errors}, 500)
        definition = dict(definition, preview=True, spec_id=spec["id"],
                          spec_revision=spec.get("revision"))
        preview_message = ("预演：%d 条任务 → %d 个节点 / %d 条边（未保存）"
                           % (len(tasks), stats["nodes"], stats["edges"]))
        if preview_contract:
            preview_message += ("；契约校验未通过 %d 项，正式编排会被阻止"
                                % len(preview_contract))
        return self._json({
            "ok": True, "preview": True,
            "message": preview_message,
            "contract_ok": not preview_contract,
            "contract_problems": preview_contract,
            "spec": {"id": spec["id"], "name": spec["name"],
                     "revision": spec.get("revision"), "content_hash": spec.get("content_hash")},
            "definition": definition, "tasks": tasks, "trace": result["trace"],
            # 任务清单用 compose 的统计（模块/任务/人日/最长链），图规模单独给 graph
            "stats": result["stats"],
            "graph": {"nodes": stats["nodes"], "edges": stats["edges"]},
            "warnings": warnings, "template": meta["template"],
        })

    def _generate(self, body):
        """需求 → 草稿：生成后直接落库为当前草稿，前端随即展示可编辑的 DAG。"""
        text = (body.get("requirement") or "").strip()
        if not text:
            return self._json({"ok": False, "message": "请先填写需求描述"}, 400)
        if len(text) < 6:
            return self._json({"ok": False, "message": "需求太短（至少 6 个字），再多描述一点"}, 400)
        if ENGINE.run["status"] not in ("IDLE", "SUCCESS", "FAILED", "CANCELLED"):
            return self._json({"ok": False, "message": "运行进行中，暂不能重建草稿"}, 409)

        wid = STORE.default_id()
        wf = STORE.get(wid) if wid else None
        if not wf:
            return self._json({"ok": False, "message": "仓库中没有工作流"}, 404)

        try:
            definition, meta = generate_workflow(text, body.get("name"),
                                                 body.get("template") or "default")
        except TemplateError as exc:
            return self._json({"ok": False, "message": str(exc)}, 400)
        ok, errors, warnings, stats = validate_workflow(definition)
        if not ok:
            # 生成器自检失败：不写入仓库，把问题原样抛回，便于定位
            return self._json({"ok": False, "message": "生成的图未通过校验", "errors": errors}, 500)

        draft, err = STORE.save_draft(wid, definition, name=definition["name"],
                                      requirement=text, dirty=False)
        if err:
            return self._json({"ok": False, "message": err}, 404)
        ENGINE.load(definition)      # 画布与运行时快照保持一致
        return self._json({"ok": True, "message": "已生成工作流草稿",
                           "draft": draft, "trace": meta["trace"],
                           "matched": meta["matched"], "risk": meta["risk"],
                           "stats": stats, "warnings": warnings})

    def do_POST(self):
        path = urlparse(self.path).path
        body = self._body()
        parts = [p for p in path.split("/") if p]

        if (len(parts) == 4 and parts[0] == "api" and parts[1] == "runs"
                and parts[3] == "execute"):
            return self._run_execute(parts[2], body)
        if (len(parts) == 4 and parts[0] == "api" and parts[1] == "runs"
                and parts[3] == "service"):
            return self._run_service_start(parts[2], body)
        if (len(parts) == 5 and parts[0] == "api" and parts[1] == "runs"
                and parts[3] == "service" and parts[4] == "stop"):
            return self._run_service_stop(parts[2])

        if path == "/api/specs":
            return self._create_spec(body)
        if path == "/api/specs/import":
            try:
                parsed = spec_import.parse_any(body.get("text") or "", body.get("name") or "")
            except Exception as exc:
                return self._json({"ok": False, "message": "解析失败：%s" % exc}, 400)
            return self._json({"ok": True, "spec": parsed})
        if path == "/api/specs/discuss":
            return self._requirements_discuss(body)
        if path == "/api/settings/clear-key":
            SETTINGS.clear_key(body.get("ai_id"))
            return self._json({"ok": True, "cleared": True,
                               "settings": SETTINGS.public()})
        if path == "/api/tasks/preview-code":
            task_id = str(body.get("task_id") or "")
            try:
                step_index = int(body.get("step_index"))
            except (TypeError, ValueError):
                return self._json({"ok": False, "message": "子步骤编号无效"}, 400)
            run_id = str(body.get("run_id") or "")
            if run_id and not _valid_run_id(run_id):
                return self._json({"ok": False, "message": "运行编号无效"}, 404)
            whole = str(body.get("whole") or "").lower() in ("1", "true", "yes")
            if not task_id or (step_index < 0 and not whole):
                return self._json({"ok": False, "message": "任务或子步骤编号无效"}, 400)
            with ENGINE.lock:
                live = ENGINE.run if isinstance(ENGINE.run, dict) else {}
                if not run_id or run_id == live.get("run_id"):
                    run_id = live.get("run_id") or ""
                    definition = (live.get("definition")
                                  if live.get("status") != "IDLE" else ENGINE.wf)
                    ws_dir = live.get("workspace") or (
                        os.path.join(WORKSPACES_DIR, run_id) if run_id
                        else os.path.join(WORKSPACES_DIR, "_draft"))
                else:
                    snap = ARCHIVE.get(run_id) or {}
                    definition = snap.get("definition") or ENGINE.wf
                    ws_dir = os.path.join(WORKSPACES_DIR, run_id)
                definition = _clone(definition or ENGINE.wf)
            task = next((t for t in (definition.get("tasks") or [])
                         if str(t.get("id")) == task_id), None)
            if not task:
                return self._json({"ok": False, "message": "当前工作流中找不到该任务"}, 404)
            task_files = [str(f) for f in (task.get("files") or []) if str(f).strip()]
            steps = task.get("steps") or []
            step = {}
            if step_index >= len(steps):
                if not whole:
                    return self._json({"ok": False, "message": "找不到该子步骤"}, 404)
                step_index = -1
            if step_index >= 0:
                step = steps[step_index]
                if not isinstance(step, dict):
                    return self._json({"ok": False, "message": "子步骤格式无效"}, 400)
            wanted = str(body.get("path") or "").strip()
            if wanted:
                if wanted not in task_files:
                    return self._json({"ok": False,
                                       "message": "只能查看这个任务关联的文件：%s"
                                                  % ("、".join(task_files) or "（无）")}, 400)
                target = wanted
            else:
                target = _step_target_file(task, step, max(step_index, 0))
            if not target:
                return self._json({"ok": False, "message": "该子步骤没有关联的目标文件"}, 400)
            file_path = _workspace_path(ws_dir, target)
            if not file_path:
                return self._json({"ok": False, "path": target,
                                   "message": "路径不在运行工作区内：%s" % target}, 400)
            if not os.path.isfile(file_path):
                # 逐步审核模式下，未通过的步骤只在 staging 里，工作区还没有这个文件
                staged = []
                for node in (ENGINE.run.get("nodes") or {}).values():
                    if str(node.get("task_id")) == task_id:
                        staged = node.get("steps_state") or []
                        break
                hits = [x for x in staged
                        if x.get("file") == target and str(x.get("code") or "").strip()]
                if hits:
                    item = staged[step_index] if (0 <= step_index < len(staged)
                                                  and staged[step_index].get("file") == target) else hits[0]
                    return self._json({
                        "ok": True, "source": "staging", "run_id": run_id,
                        "task_id": task_id, "step_index": step_index,
                        "path": target, "code": str(item.get("code") or ""),
                        "granularity": "step", "step_status": item.get("status") or "draft",
                        "slice": {"start": item.get("start"), "end": item.get("end"),
                                  "names": [], "title": item.get("title")},
                        "truncated": False, "saved": False, "executed": False,
                        "task_files": task_files})
            if os.path.isfile(file_path):
                try:
                    with open(file_path, "rb") as f:
                        data = f.read(200001)
                except OSError as exc:
                    return self._json({"ok": False, "path": target,
                                       "message": "读取工作区文件失败：%s" % exc}, 500)
                code = data[:200000].decode("utf-8", "replace")
                payload = {"ok": True, "source": "workspace", "run_id": run_id,
                           "task_id": task_id, "step_index": step_index,
                           "path": target, "code": code,
                           "truncated": len(data) > 200000,
                           "saved": False, "executed": False,
                           "prefetch": _prefetch_status(run_id),
                           "task_files": task_files}
                payload = _preview_payload(payload, step, code, target, whole)
                # 按子步骤生成时记下的精确行区间优先，避免符号匹配不上又退回整文件
                if not whole and step_index >= 0:
                    state = []
                    for node in (ENGINE.run.get("nodes") or {}).values():
                        if str(node.get("task_id")) == task_id:
                            state = node.get("steps_state") or []
                            break
                    if step_index < len(state):
                        item = state[step_index]
                        exact = str(item.get("code") or "")
                        if exact.strip() and item.get("file") == target:
                            payload["code"] = exact
                            payload["slice"] = {"start": item.get("start"), "end": item.get("end"),
                                                "names": [], "title": item.get("title")}
                            payload["granularity"] = "step"
                            payload["step_status"] = item.get("status") or "draft"
                            return self._json(payload)
                        lines = code.splitlines()
                        s, e = int(item.get("start") or 0), int(item.get("end") or 0)
                        if 1 <= s <= e <= len(lines):
                            payload["code"] = "\n".join(lines[s - 1:e])
                            payload["slice"] = {"start": s, "end": e,
                                                "names": [], "title": item.get("title")}
                            payload["granularity"] = "step"
                return self._json(payload)
            return self._json({
                "ok": False, "path": target, "missing": True,
                "task_files": task_files,
                "message": ("这次运行没有生成 %s。代码由节点在执行时生成并写进工作区，"
                            "等实现节点跑完（需要先在右上角配置模型）再回来查看。"
                            % target),
            }, 404)
        if path == "/api/tasks/prefetch":
            return self._json({"ok": True, "prefetch": {"state": "off"},
                               "note": "代码改由节点执行时生成并落盘，预生成已取消"})
        if path == "/api/ais":
            res = SETTINGS.upsert_ai(body or {})
            active = SETTINGS.public()["active"]
            ENGINE.configure(agent="llm" if LOCAL_CODE_EXECUTION_ENABLED and active else "mock")
            return self._json({"ok": True, "ai": res, "settings": SETTINGS.public()})
        if path == "/api/assign":
            mapping = {}
            for scope in ("role_ais", "part_ais"):
                if isinstance(body.get(scope), dict):
                    merged = dict(SETTINGS.data.get(scope) or {})
                    for k, v in body[scope].items():
                        if v:
                            merged[str(k)] = str(v)
                        else:
                            merged.pop(str(k), None)
                    mapping[scope] = merged
            if mapping:
                SETTINGS.save(mapping)
            return self._json({"ok": True, "settings": SETTINGS.public()})
        if (len(parts) == 4 and parts[0] == "api" and parts[1] == "ais"
                and parts[3] == "delete"):
            SETTINGS.delete_ai(parts[2])
            active = SETTINGS.public()["active"]
            ENGINE.configure(agent="llm" if LOCAL_CODE_EXECUTION_ENABLED and active else "mock")
            return self._json({"ok": True, "settings": SETTINGS.public()})
        if (len(parts) == 4 and parts[0] == "api" and parts[1] == "ais"
                and parts[3] == "probe"):
            try:
                res = LLM.probe(parts[2])
            except Exception as exc:
                return self._json({"ok": False,
                                   "code": getattr(exc, "code", "E-AGENT"),
                                   "message": str(exc)}, 400)
            return self._json({"ok": True, "probe": res, "settings": SETTINGS.public()})
        if path == "/api/settings":
            patch = dict(body or {})
            if patch.pop("clear_key", False):
                SETTINGS.clear_key(patch.pop("ai_id", None))
                return self._json({"ok": True, "cleared": True,
                                   "settings": SETTINGS.public()})
            # 空字符串 = "不改密钥"，避免前端回填掩码时把真 key 覆盖掉
            elif "api_key" in patch and not str(patch.get("api_key") or "").strip():
                patch.pop("api_key")
            SETTINGS.save(patch)
            active = SETTINGS.public()["active"]
            ENGINE.configure(agent="llm" if LOCAL_CODE_EXECUTION_ENABLED and active else "mock")
            return self._json({"ok": True, "settings": SETTINGS.public()})
        if path == "/api/settings/probe":
            try:
                res = LLM.probe()
            except Exception as exc:
                # 探测失败是"诊断结果"，不是请求错误：回 200 + ok:false，
                # 前端照样能显示原因，浏览器控制台也不会多一条 400。
                return self._json({"ok": False, "code": getattr(exc, "code", "E-AGENT"),
                                   "message": str(exc),
                                   "settings": SETTINGS.public()})
            return self._json({"ok": True, "probe": res, "settings": SETTINGS.public()})
        if (len(parts) == 4 and parts[0] == "api" and parts[1] == "specs"
                and parts[3] == "decompose"):
            return self._decompose_spec(parts[2])
        if (len(parts) == 4 and parts[0] == "api" and parts[1] == "specs"
                and parts[3] == "preview"):
            return self._preview_spec(parts[2], body)
        if (len(parts) == 4 and parts[0] == "api" and parts[1] == "specs"
                and parts[3] == "plan"):
            return self._plan_spec(parts[2], body)
        if (len(parts) == 4 and parts[0] == "api" and parts[1] == "specs"
                and parts[3] == "discuss"):
            return self._plan_discuss(parts[2], body)
        if (len(parts) == 4 and parts[0] == "api" and parts[1] == "specs"
                and parts[3] == "reopen"):
            res, err = SPECS.reopen_requirements(parts[2],
                                                 body.get("reason") or "")
            if err:
                return self._json({"ok": False, "message": err}, 409)
            return self._json({"ok": True, "spec": res})
        if (len(parts) == 4 and parts[0] == "api" and parts[1] == "plan"
                and parts[3] == "say"):
            res = PLANNER.say(parts[2], body.get("text") or "", body.get("to") or "")
            return self._json(res, 200 if res.get("ok") else 404)
        if (len(parts) == 4 and parts[0] == "api" and parts[1] == "plan"
                and parts[3] == "decide"):
            if body.get("accept_defaults"):
                res = PLANNER.accept_defaults(parts[2], body.get("note") or "")
                return self._json(res, 200 if res.get("ok") else 409)
            if body.get("accept_risk"):
                res = PLANNER.accept_risk(parts[2], body.get("note") or "")
                return self._json(res, 200 if res.get("ok") else 409)
            answers = body.get("answers")
            res = PLANNER.decide(parts[2], body.get("action") or "accept",
                                 body.get("note") or "",
                                 answers if isinstance(answers, list) else None)
            return self._json(res, 200 if res.get("ok") else 409)
        if (len(parts) == 4 and parts[0] == "api" and parts[1] == "plan"
                and parts[3] == "patch"):
            res = PLANNER.human_patch(parts[2], body.get("patch") or {})
            return self._json(res, 200 if res.get("ok") else 409)
        if (len(parts) == 4 and parts[0] == "api" and parts[1] == "plan"
                and parts[3] == "cancel"):
            ok = PLANNER.cancel(parts[2])
            return self._json({"ok": ok, "session": PLANNER.get(parts[2])},
                              200 if ok else 404)
        if (len(parts) == 3 and parts[0] == "api" and parts[1] == "plan"
                and parts[2]):
            return self._plan_apply(parts[2], body)
        if path == "/api/workflows/generate":
            return self._generate(body)
        if path == "/api/run/start":
            if body.get("speed") is not None:
                ENGINE.configure(speed=body["speed"])
            if body.get("demo") is not None:
                ENGINE.configure(demo=body["demo"])
            if body.get("qa_mode"):
                ENGINE.configure(qa_mode=body["qa_mode"])
            wid = STORE.default_id()
            wf = STORE.get(wid) if wid else None
            definition = wf["draft"]["definition"] if wf else None
            if definition:
                valid, errors, _, _ = validate_workflow(definition)
                if not valid:
                    return self._json({"ok": False, "message": "定义校验未通过，拒绝启动",
                                       "errors": errors}, 400)
            ok, msg = ENGINE.start(definition, review_policy=body.get("review_policy"),
                                   ai_review_policy=_ai_review_policy_of(body))
            return self._json({"ok": ok, "message": msg,
                               "run_id": ENGINE.run["run_id"],
                               "version": ENGINE.run["workflow_version"]}, 200 if ok else 409)
        if path == "/api/run/pause":
            ok, msg = ENGINE.pause()
            return self._json({"ok": ok, "message": msg}, 200 if ok else 409)
        if path == "/api/run/resume":
            ok, msg = ENGINE.resume()
            return self._json({"ok": ok, "message": msg}, 200 if ok else 409)
        if path == "/api/run/cancel":
            ok, msg = ENGINE.cancel()
            return self._json({"ok": ok, "message": msg}, 200 if ok else 409)
        if path == "/api/run/reset":
            ok, msg = ENGINE.reset()
            return self._json({"ok": ok, "message": msg})
        if path == "/api/config":
            ok, msg = ENGINE.configure(speed=body.get("speed"), demo=body.get("demo"),
                                       qa_mode=body.get("qa_mode"),
                                       fail_mode=body.get("fail_mode"),
                                       agent=body.get("agent"))
            return self._json({"ok": ok, "message": msg})
        if path == "/api/demo/inject-failure":
            ok, msg = ENGINE.inject_failure()
            return self._json({"ok": ok, "message": msg})
        if path == "/api/validate":
            wf = body.get("workflow")
            if not wf:
                wid = STORE.default_id()
                stored = STORE.get(wid) if wid else None
                wf = stored["draft"]["definition"] if stored else WORKFLOW
            ok, errors, warnings, stats = validate_workflow(wf)
            return self._json({"valid": ok, "errors": errors, "warnings": warnings, "stats": stats})

        # /api/workflows/{id}/publish  与  /api/workflows/{id}/runs
        if len(parts) == 4 and parts[0] == "api" and parts[1] == "workflows":
            wf_id, action = parts[2], parts[3]
            wf = STORE.get(wf_id)
            if not wf:
                return self._json({"ok": False, "message": "工作流不存在"}, 404)
            if action == "publish":
                valid, errors, warnings, stats = validate_workflow(wf["draft"]["definition"])
                if not valid:
                    return self._json({"ok": False, "message": "校验未通过，不能发布",
                                       "errors": errors}, 400)
                res, err = STORE.publish(wf_id, body.get("note", ""))
                if err:
                    return self._json({"ok": False, "message": err}, 404)
                return self._json({"ok": True, "message": "已发布版本 " + res["version"],
                                   "version": res["version"], "warnings": warnings})
            if action == "runs":
                label = body.get("version")
                definition = STORE.version(wf_id, label) if label else wf["draft"]["definition"]
                if not definition:
                    return self._json({"ok": False, "message": "版本不存在：%s" % label}, 404)
                valid, errors, _, _ = validate_workflow(definition)
                if not valid:
                    return self._json({"ok": False, "message": "定义校验未通过，拒绝启动",
                                       "errors": errors}, 400)
                if body.get("speed") is not None:
                    ENGINE.configure(speed=body["speed"])
                if body.get("demo") is not None:
                    ENGINE.configure(demo=body["demo"])
                if body.get("qa_mode"):
                    ENGINE.configure(qa_mode=body["qa_mode"])
                ok, msg = ENGINE.start(definition, review_policy=body.get("review_policy"),
                                       ai_review_policy=_ai_review_policy_of(body))
                return self._json({"ok": ok, "message": msg,
                                   "run_id": ENGINE.run["run_id"],
                                   "version": definition.get("version")}, 200 if ok else 409)

        # /api/reviews/{batch,evidence}
        if path == "/api/reviews/batch":
            result = ENGINE.batch_review(body.get("node_ids") or [],
                                         body.get("action") or "approve",
                                         body.get("reason", ""),
                                         body.get("by") or "审核人")
            return self._json(result)
        if path == "/api/reviews/evidence":
            node_id = str(body.get("node_id") or "")
            evidence = ENGINE.review_evidence(node_id)
            if evidence is None:
                return self._json({"ok": False, "message": "找不到该节点的审核证据"}, 404)
            return self._json({"ok": True, "evidence": evidence})

        # /api/nodes/{id}/steps/{retry,save}
        if len(parts) == 5 and parts[0] == "api" and parts[1] == "nodes" and parts[3] == "steps":
            node_id, action = parts[2], parts[4]
            try:
                step_index = int(body.get("step_index"))
            except (TypeError, ValueError):
                return self._json({"ok": False, "message": "step_index 必须是数字"}, 400)
            if action == "retry":
                ok, msg = ENGINE.retry_step(node_id, step_index,
                                            body.get("feedback", ""),
                                            body.get("by") or "审核人")
            elif action == "save":
                ok, msg = ENGINE.save_step_code(node_id, step_index,
                                                body.get("code", ""),
                                                body.get("by") or "审核人")
            else:
                return self._json({"ok": False, "message": "unknown action"}, 404)
            return self._json({"ok": ok, "message": msg}, 200 if ok else 400)

        # /api/nodes/{id}/{action}
        if len(parts) == 4 and parts[0] == "api" and parts[1] == "nodes":
            node_id, action = parts[2], parts[3]
            if action == "approval":
                decision = body.get("decision") or body.get("action") or "approve"
                ok, msg = ENGINE.approve(node_id, decision,
                                         body.get("comment", ""))
            elif action == "review_approve":
                ok, msg = ENGINE.approve_review(node_id, body.get("comment", ""),
                                                body.get("by") or "审核人")
            elif action == "review_return":
                ok, msg = ENGINE.return_review(node_id, body.get("target", ""),
                                               body.get("reason", ""),
                                               body.get("by") or "审核人")
            elif action == "test-review":
                decision = body.get("decision") or body.get("action") or "approve"
                ok, msg = ENGINE.review_test(node_id, decision,
                                             body.get("comment", ""))
            elif action == "retry":
                ok, msg = ENGINE.retry_node(node_id, body.get("feedback", ""),
                                            bool(body.get("rollback")),
                                            reuse_tests=bool(body.get("reuse_tests")))
            elif action == "regenerate_tests":
                ok, msg = ENGINE.regenerate_frozen_tests(node_id)
            elif action == "skip":
                ok, msg = ENGINE.skip_node(node_id)
            elif action == "confirm":
                ok, msg = ENGINE.confirm_node(node_id)
            else:
                return self._json({"ok": False, "message": "unknown action"}, 404)
            return self._json({"ok": ok, "message": msg}, 200 if ok else 409)

        return self._json({"ok": False, "message": "not found"}, 404)

    # ---------- SSE ----------
    def _stream(self):
        self.protocol_version = "HTTP/1.0"
        self.close_connection = True
        try:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache, no-store")
            self.send_header("Connection", "close")
            self.send_header("X-Accel-Buffering", "no")
            self.end_headers()
        except Exception:
            return

        # 断线续接：优先 Last-Event-ID 头（浏览器自动携带），其次 ?last_seq=N
        last_seq = 0
        try:
            qs = parse_qs(urlparse(self.path).query)
            last_seq = int((qs.get("last_seq") or ["0"])[0] or 0)
        except Exception:
            last_seq = 0
        header_last = self.headers.get("Last-Event-ID")
        if header_last:
            try:
                last_seq = max(last_seq, int(header_last))
            except (TypeError, ValueError):
                pass

        last_ver = -1
        try:
            self.wfile.write(b"retry: 1500\n\n")
            self.wfile.flush()
            while True:
                with ENGINE.lock:
                    if ENGINE.version == last_ver:
                        ENGINE.cond.wait(1.5)
                    ver = ENGINE.version
                    events = [e for e in ENGINE.run["events"] if e["seq"] > last_seq]
                    snap = {
                        "version": ver,
                        "run": {k: ENGINE.run.get(k) for k in
                                ("run_id", "workflow_id", "workflow_version", "requirement",
                                 "status", "elapsed", "speed", "demo", "qa_mode", "fail_mode",
                                 "concurrency", "stats", "seq", "agent", "recovered")},
                        "nodes": ENGINE._slim_nodes(),
                        "edges": [dict(e) for e in ENGINE.run["edges"]],
                        "events": events[-40:],
                    }
                if ver != last_ver or events:
                    if events:
                        last_seq = events[-1]["seq"]
                    payload = json.dumps(snap, ensure_ascii=False)
                    self.wfile.write(("id: %d\n" % last_seq).encode())
                    self.wfile.write(("event: patch\n").encode())
                    self.wfile.write(("data: " + payload + "\n\n").encode())
                    self.wfile.flush()
                    last_ver = ver
                else:
                    self.wfile.write(b": ping\n\n")
                    self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError):
            return


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8010)
    ap.add_argument("--host", default="127.0.0.1")
    args = ap.parse_args()

    if not os.path.isdir(STATIC_DIR):
        print("缺少 static 目录：", STATIC_DIR)
        sys.exit(1)

    try:
        srv = AutoFlowServer((args.host, args.port), Handler)
    except OSError as e:
        msg = str(e).lower()
        if "10048" in msg or "address already in use" in msg or getattr(e, "errno", None) in (48, 98, 10048):
            print("端口 %d 已被占用，服务很可能已经在运行：" % args.port)
            print("   http://%s:%d" % (args.host, args.port))
            print("如果打不开，先结束占用该端口的进程：netstat -ano | findstr :%d" % args.port)
            sys.exit(0)
        raise
    srv.daemon_threads = True
    wid = STORE.default_id()
    wf = STORE.get(wid) if wid else None
    print("=" * 62)
    print(" AutoFlow 编排器原型已启动")
    print("   http://%s:%d" % (args.host, args.port))
    if wf:
        print(" 工作流：%s  已发布 %d 个版本（最新 %s）"
              % (wf["name"], len(wf["versions"]),
                 wf["versions"][-1]["version"] if wf["versions"] else "—"))
        print(" 定义库：%s" % STORE_PATH)
    print(" 按 Ctrl+C 停止")
    print("=" * 62)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\n已停止")


if __name__ == "__main__":
    main()
