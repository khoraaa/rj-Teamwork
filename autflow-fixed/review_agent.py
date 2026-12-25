#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""AI 代码评审：读上游**真实落盘**的代码，评审「可行性」与「质量」，产出可交付的报告。

设计原则（和项目其它模块保持一致的口径）：

* 评审对象是工作区里的真实文件，不是模型自报的摘要。没有文件就当场说没有，
  绝不生成一份"看起来像评审"的报告。
* AI 不是唯一评审者。静态检查（语法 / 安全模式 / 用例存在性）**始终先跑一遍**，
  与 AI 结论合并成最终裁定；AI 不可用时退化为"仅静态评审"，并在报告里写
  ``ai.available=false``，不冒充 AI 结论。
* 结论只有 ``pass / warn / fail`` 三档；只要有 critical 级问题就不可能判 pass。
* 本模块**不推进流程**：它只产出材料，最终通过还是退回由人工决定
  （Engine 拿到报告后把节点置为 WAITING_REVIEW）。

对外只有三个函数：

    static_review(files)                 -> dict   纯静态检查
    review(payload, llm, ai_id=None)     -> dict   静态 + AI，合并后的完整报告
    static_only_report(payload, note)    -> dict   没配模型时的降级报告
"""

import ast
import json
import re
import time

import llm_client

SEVERITIES = ("critical", "high", "medium", "low", "info")
SEVERITY_LABEL = {"critical": "阻断", "high": "严重", "medium": "中等",
                  "low": "轻微", "info": "提示"}
SEVERITY_WEIGHT = {"critical": 40, "high": 20, "medium": 8, "low": 3, "info": 0}
SEVERITY_RANK = {name: i for i, name in enumerate(SEVERITIES)}

CATEGORIES = ("feasibility", "correctness", "robustness", "security",
              "testability", "maintainability", "spec")
CATEGORY_LABEL = {"feasibility": "可行性", "correctness": "正确性",
                  "robustness": "健壮性", "security": "安全性",
                  "testability": "可测试性", "maintainability": "可维护性",
                  "spec": "规格符合度"}

RUBRIC_VERSION = "review-v1"
# 一次评审最多读多少代码：超过就按优先级截断，并在报告里说明
MAX_FILES = 12
# 评审输入要能容纳一个中型模块的实现与测试。旧上限会把 300~500 行 Python
# 文件截在函数中间，模型即使知道“展示被截断”也只能给出证据不足的误判。
MAX_CODE_CHARS = 64000
MAX_FILE_CHARS = 24000
MAX_FINDINGS = 40
MAX_MINOR = 3          # 同类轻微问题最多报几条，避免静态检查把报告灌满
REVIEW_MAX_OUTPUT_TOKENS = 16000
REVIEW_OUTPUT_ATTEMPTS = 3

# 静态检查用的模式（只做只读扫描，不执行任何代码）
_PATTERNS = (
    ("high", "security", re.compile(r"\beval\s*\("), "使用 eval 执行动态代码",
     "改用显式解析或受控映射表"),
    ("high", "security", re.compile(r"\bexec\s*\("), "使用 exec 执行动态代码",
     "去掉动态执行，改成普通函数调用"),
    ("high", "security", re.compile(r"\bos\.system\s*\("), "直接调用 shell",
     "改用 subprocess 并传参数列表，不开 shell"),
    ("medium", "security", re.compile(r"subprocess\.[a-z_]+\([^)]*shell\s*=\s*True"),
     "subprocess 使用 shell=True", "改成列表参数并 shell=False"),
    ("high", "security", re.compile(
        r"(?i)\b(password|passwd|secret|token|api_key)\s*=\s*['\"][^'\"]{4,}['\"]"),
     "疑似硬编码凭据", "改为从配置或环境变量读取"),
    ("medium", "robustness", re.compile(r"^\s*except\s*:\s*$"),
     "空 except 吞掉所有异常", "捕获具体异常并记录日志"),
    ("low", "maintainability", re.compile(r"(?i)(?:#|//|/\*|\*)\s*(TODO|FIXME|XXX)\b"),
     "存在未完成标记", "提交前处理或登记为已知限制"),
)

# --------------------------------------------------------------------------
# 小工具
# --------------------------------------------------------------------------
def _finding(severity, category, path, line, title, detail="", suggestion=""):
    return {
        "severity": severity if severity in SEVERITIES else "medium",
        "severity_label": SEVERITY_LABEL.get(severity, severity),
        "category": category if category in CATEGORIES else "correctness",
        "category_label": CATEGORY_LABEL.get(category, category),
        "file": str(path or ""),
        "line": int(line or 0),
        "title": str(title or "")[:160],
        "detail": str(detail or "")[:600],
        "suggestion": str(suggestion or "")[:300],
    }


def _dedupe(findings):
    seen, out = set(), []
    for item in findings or []:
        if not isinstance(item, dict):
            continue
        key = (item.get("file"), item.get("line"), item.get("title"))
        if key in seen:
            continue
        seen.add(key)
        out.append(item)
    return out[:MAX_FINDINGS]


def _numbered(findings, start=1):
    for i, item in enumerate(findings, start):
        item["id"] = "F%d" % i
    return findings


def _clamp(value, low=0, high=100, default=None):
    try:
        num = int(round(float(value)))
    except (TypeError, ValueError):
        return default
    return max(low, min(high, num))


def _snippet(code, line, width=1):
    lines = (code or "").splitlines()
    if not lines:
        return ""
    idx = max(0, min(len(lines) - 1, int(line or 1) - 1))
    text = lines[idx].strip()
    return text[:120]


# --------------------------------------------------------------------------
# 静态检查：不执行代码，只读文本
# --------------------------------------------------------------------------
def static_review(files):
    """对每个文件做语法/安全/健壮性扫描，返回 findings 与静态评分。

    这一层不依赖模型，所以**离线也能给出一份有依据的评审**；它的结论会被 AI
    评审参考（模型可以否决它，但理由要写进 findings）。
    """
    findings, checked, syntax_errors = [], 0, 0
    has_test = False
    for item in files or []:
        path = str(item.get("path") or "")
        # 给 AI 的代码可以按预算截断，但静态语法检查必须使用完整文件。
        # 对截断片段做 ast.parse 会把本来正确的文件误报为“括号未闭合/缺缩进”。
        code = item.get("full_code") or item.get("code") or ""
        name = path.rsplit("/", 1)[-1]
        if "/tests/" in ("/" + path) or name.startswith("test_") or name.endswith("_test.py"):
            has_test = True
        if not code.strip():
            findings.append(_finding(
                "medium", "feasibility", path, 0, "文件为空",
                "工作区里这个文件没有内容，评审没有依据。",
                "重新执行实现节点，或确认该文件是否本来就该存在"))
            continue
        checked += 1
        if path.endswith(".py"):
            try:
                ast.parse(code)
            except SyntaxError as exc:
                syntax_errors += 1
                findings.append(_finding(
                    "critical", "correctness", path, exc.lineno or 0,
                    "语法错误：%s" % (exc.msg or "无法解析"),
                    "第 %s 行无法通过 Python 语法解析，这份代码目前跑不起来。"
                    % (exc.lineno or "?"),
                    "先修到能 ast.parse 通过，再谈评审"))
        minor_count = {}
        for lineno, line in enumerate(code.splitlines(), 1):
            stripped = line.strip()
            if not stripped:
                continue
            is_comment = stripped.startswith(("#", "//", "/*", "*"))
            for severity, category, pattern, title, suggestion in _PATTERNS:
                # Comment contents are relevant only to explicit unfinished-work
                # markers; ordinary strings such as STATUS_TODO are not TODOs.
                if is_comment and category != "maintainability":
                    continue
                if not pattern.search(line):
                    continue
                key = (severity, category, title)
                minor_count[key] = minor_count.get(key, 0) + 1
                if severity in ("low", "medium") and minor_count[key] > MAX_MINOR:
                    continue
                findings.append(_finding(
                    severity, category, path, lineno, title,
                    "命中模式：%s" % _snippet(code, lineno), suggestion))
    if checked and not has_test:
        findings.append(_finding(
            "low", "testability", "", 0, "没有看到测试文件",
            "被评审的代码里没有任何 tests/ 或 test_*.py，验收标准缺少可自动验证的证据。",
            "补一个能跑通的用例，或在测试节点里登记测试命令"))
    findings = _dedupe(findings)
    penalty = sum(SEVERITY_WEIGHT.get(f["severity"], 8) for f in findings)
    return {
        "checked_files": checked,
        "syntax_errors": syntax_errors,
        "findings": findings,
        "score": max(0, 100 - penalty),
    }


# --------------------------------------------------------------------------
# AI 评审
# --------------------------------------------------------------------------
_SYSTEM = (
    "你是资深代码评审专家，负责判断别人刚写好的代码**能不能交付**：先看可行性"
    "（按这份实现能否达成本次任务的验收条款、接口与依赖是否自洽、有没有明显不可行的"
    "实现假设），再看质量（正确性、边界与错误处理、安全性、可测试性、可维护性）。\n\n"
    "评审纪律：\n"
    "1. 只根据下面给出的代码与验收条款判断，不要凭想象补充代码里没有的东西；\n"
    "2. 每条问题必须能落到具体文件和行号，或明确写 file=\"\" 表示全局问题；\n"
    "3. critical/high 只放“不改就会出错或不可交付”的问题，风格偏好放 low；\n"
    "4. 没有证据就写 unknown，不要为了显得认真而编造问题；\n"
    "5. 只输出一个 JSON 对象，不要 Markdown 围栏、不要解释；\n"
    "6. 评审范围仅限本次材料列出的代码文件及其对应验收条款。其他任务或装配任务负责的文件"
    "（例如启动脚本、应用装配入口、其他模块文件）尚未出现不算缺陷，不要因为缺少这些不在评审材料里的文件而判 fail。"
)

_SCHEMA_HINT = """请严格按这个 JSON 结构输出：

{
  "verdict": "pass | warn | fail",
  "score": 0-100,
  "summary": "两句话说清：这份代码能不能交付，最大的风险是什么",
  "feasibility": {"score": 0-100, "note": "按验收条款能否达成、依赖与接口是否自洽"},
  "quality": {"score": 0-100, "note": "质量总评"},
  "dimensions": {"correctness": 0-100, "robustness": 0-100, "security": 0-100,
                 "testability": 0-100, "maintainability": 0-100},
  "findings": [
    {"severity": "critical | high | medium | low",
     "category": "feasibility | correctness | robustness | security | testability | maintainability | spec",
     "file": "src/a.py", "line": 42,
     "title": "一句话问题", "detail": "为什么是问题、会造成什么后果",
     "suggestion": "具体怎么改"}
  ],
  "suggestions": ["不改也能交付、但建议改进的点"],
  "acceptance": [{"text": "验收条款原文", "status": "pass | fail | unknown", "note": "证据或缺口"}]
}

评分锚点：90+ 可直接交付；75-89 有小问题；60-74 有明显问题需要改；60 以下不可交付。
verdict 与分数必须一致：有 critical 问题就不能是 pass。"""


def _file_block(item, remaining):
    path = item.get("path") or ""
    code = (item.get("code") or "")
    if len(code) > min(MAX_FILE_CHARS, max(0, remaining)):
        code = code[:min(MAX_FILE_CHARS, max(0, remaining))] + "\n# …（本次评审截断）"
    return "### %s（%d 行）\n```\n%s\n```" % (path, item.get("lines") or 0, code.strip("\n"))


def _ai_messages(payload):
    spec = payload.get("spec") or {}
    task = payload.get("task") or {}
    parts = ["## 评审对象"]
    if spec.get("name"):
        parts.append("规格：%s" % spec.get("name"))
        if spec.get("summary"):
            parts.append("规格摘要：%s" % str(spec.get("summary"))[:400])
    if payload.get("module"):
        parts.append("模块：%s" % payload["module"])
    if task.get("title"):
        parts.append("本次任务：%s" % task.get("title"))
    if task.get("what"):
        parts.append("要做什么：%s" % str(task.get("what"))[:400])
    if task.get("how"):
        parts.append("打算怎么做：%s" % str(task.get("how"))[:400])

    acceptance = payload.get("acceptance") or []
    if acceptance:
        parts.append("\n## 必须满足的验收条款")
        parts.extend("- %s" % str(a.get("text") or "")[:200] for a in acceptance[:12])

    constraints = payload.get("constraints") or []
    if constraints:
        parts.append("\n## 全局约束")
        parts.extend("- %s" % str(c)[:160] for c in constraints[:8])

    upstream = payload.get("upstream") or []
    if upstream:
        parts.append("\n## 上游交付物")
        parts.extend("- %s：%s" % (u.get("name"), str(u.get("summary") or "")[:160])
                     for u in upstream[:6])

    missing = payload.get("missing") or []
    if missing:
        parts.append("\n## 注意：以下文件没有落盘，评审时按“证据缺失”处理，不要猜测内容")
        parts.extend("- %s（%s）" % (m.get("path"), m.get("reason") or "未生成")
                     for m in missing[:8])

    local = payload.get("static") or {}
    findings = local.get("findings") or []
    parts.append(
        "\n## 代码片段与静态检查说明\n"
        "下面展示的代码可能因评审输入预算被平台截断；标记“本次评审截断”是平台添加的，"
        "不属于源文件。不得仅凭展示片段在括号、函数或类中途结束，就判断源文件残缺、"
        "语法错误或符号不存在。完整源文件已经由平台做静态语法检查：检查 %d 个文件，"
        "语法错误 %d 个；语法类结论以该结果为准。"
        % (local.get("checked_files") or 0, local.get("syntax_errors") or 0)
    )
    if findings:
        parts.append("\n## 静态检查已经发现的问题（供参考，你可以补充或指出误报）")
        for f in findings[:12]:
            parts.append("- [%s] %s%s：%s" % (
                f.get("severity"), f.get("file") or "全局",
                (" 第 %s 行" % f.get("line")) if f.get("line") else "",
                f.get("title")))

    remaining = MAX_CODE_CHARS
    parts.append("\n## 待评审的代码（工作区真实文件）")
    for item in (payload.get("files") or [])[:MAX_FILES]:
        block = _file_block(item, remaining)
        remaining -= len(block)
        parts.append(block)
        if remaining <= 0:
            parts.append("（代码总量超限，后续文件未纳入本次评审）")
            break
    parts.append("\n" + _SCHEMA_HINT)
    return [{"role": "system", "content": _SYSTEM},
            {"role": "user", "content": "\n\n".join(parts)}]


def _reply_text(reply):
    """把模型回复的正文取出来：兼容纯字符串与"分段内容数组"两种返回。"""
    reply = reply or {}
    content = reply.get("content")
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        parts = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict):
                parts.append(str(item.get("text") or item.get("content") or ""))
        return "".join(parts).strip()
    return ""


def _empty_reply_error(reply, max_tokens):
    """空回复时说清楚是哪一种空：截断 / 只有思考内容 / 端点真没回。"""
    reply = reply or {}
    finish = str(reply.get("finish") or "").strip()
    saw_reasoning = bool(reply.get("reasoning"))
    reason = "finish_reason=%s" % (finish or "unknown")
    if finish == "length":
        reason += "，输出被 max_tokens 截断"
    if saw_reasoning:
        reason += "，且只返回了思考内容（reasoning_content）、没有正文"
    usage = reply.get("usage") or {}
    if usage:
        reason += "，用量 in=%s / out=%s" % (usage.get("in"), usage.get("out"))
    return llm_client.LLMError(
        "E-FORMAT",
        "模型返回了空内容（%s）。评审要输出完整 JSON，当前 max_tokens=%s："
        "把「模型」里的 max_tokens 调到 8000 以上，或换成非思考模型再重试。"
        % (reason, max_tokens))


def _parse_json(text, finish=""):
    """从模型回复里取出 JSON 对象；失败抛 LLMError(E-FORMAT)，由引擎按可重试处理。"""
    raw = (text or "").strip()
    if not raw:
        raise llm_client.LLMError("E-FORMAT", "模型没有返回内容（finish_reason=%s）" % (
            finish or "unknown"))
    if raw.startswith("```"):
        raw = re.sub(r"^```[a-zA-Z]*\s*", "", raw)
        raw = re.sub(r"\s*```$", "", raw)
    try:
        value = json.loads(raw)
    except Exception as exc:
        start, end = raw.find("{"), raw.rfind("}")
        if start < 0 or end <= start:
            raise llm_client.LLMError(
                "E-FORMAT", "模型输出不是 JSON 对象（%s）。开头是：%s"
                % (_finish_hint(finish), re.sub(r"\s+", " ", raw)[:160]))
        try:
            value = json.loads(raw[start:end + 1])
        except Exception as exc:
            raise llm_client.LLMError(
                "E-FORMAT", "模型输出的 JSON 解析失败（%s）：%s"
                % (_finish_hint(finish), str(exc)[:200]))
    if not isinstance(value, dict):
        raise llm_client.LLMError("E-FORMAT", "模型输出必须是 JSON 对象，实际是 %s"
                                  % type(value).__name__)
    return value


def _finish_hint(finish):
    finish = str(finish or "").strip()
    if finish == "length":
        return "finish_reason=length，输出被 max_tokens 截断，请调大 max_tokens"
    return "finish_reason=%s" % (finish or "unknown")


def _norm_verdict(value):
    text = str(value or "").strip().lower()
    if text in ("pass", "通过", "ok", "approved"):
        return "pass"
    if text in ("fail", "不通过", "reject", "rejected", "blocked"):
        return "fail"
    if text in ("warn", "warning", "注意", "有条件通过", "revise"):
        return "warn"
    return ""


def normalize_report(raw):
    """把模型给的报告收敛成稳定结构：少见字段一律补默认值，非法值降级。"""
    dims = raw.get("dimensions") or {}
    dims = {k: _clamp(dims.get(k), default=None) for k in
            ("correctness", "robustness", "security", "testability", "maintainability")}
    dims = {k: v for k, v in dims.items() if v is not None}

    findings = []
    for item in (raw.get("findings") or [])[:MAX_FINDINGS]:
        if not isinstance(item, dict):
            continue
        severity = str(item.get("severity") or "medium").strip().lower()
        if severity not in SEVERITIES:
            severity = "medium"
        findings.append(_finding(
            severity, str(item.get("category") or "correctness").strip().lower(),
            item.get("file"), item.get("line"), item.get("title"),
            item.get("detail"), item.get("suggestion")))

    acceptance = []
    for item in (raw.get("acceptance") or []):
        if not isinstance(item, dict):
            continue
        status = str(item.get("status") or "unknown").strip().lower()
        if status not in ("pass", "fail", "unknown"):
            status = "unknown"
        acceptance.append({"criterion": str(item.get("text") or "")[:200],
                           "status": status,
                           "note": str(item.get("note") or "")[:300]})

    def _pair(value, note_key="note"):
        if not isinstance(value, dict):
            return {"score": _clamp(value, default=None), "note": ""}
        return {"score": _clamp(value.get("score"), default=None),
                "note": str(value.get(note_key) or "")[:400]}

    verdict = _norm_verdict(raw.get("verdict"))
    if not verdict:
        # 模型没给结论时按问题严重度回落，避免"没结论当通过"
        if any(f["severity"] == "critical" for f in findings):
            verdict = "fail"
        elif any(f["severity"] == "high" for f in findings):
            verdict = "warn"
        else:
            verdict = "warn"
    return {
        "verdict": verdict,
        "score": _clamp(raw.get("score"), default=None),
        "summary": str(raw.get("summary") or "")[:600],
        "feasibility": _pair(raw.get("feasibility")),
        "quality": _pair(raw.get("quality")),
        "dimensions": dims,
        "findings": _dedupe(findings),
        "suggestions": [str(s)[:200] for s in (raw.get("suggestions") or [])][:8],
        "acceptance": acceptance,
    }


def _merge(payload, static, ai, ai_meta):
    """静态与 AI 合并成最终报告：任何一方发现阻断问题都不能判通过。"""
    findings = list(static.get("findings") or [])
    if ai:
        findings.extend(ai.get("findings") or [])
    findings = _dedupe(findings)

    # 模型可能把路径写成近似形式（少一层目录、带行号后缀）：能对上的纠正，
    # 对不上的打标记，别让"编造的文件名"混进可点击的评审结论
    known = {str(f.get("path")) for f in (payload.get("files") or []) if f.get("path")}
    for item in findings:
        path = str(item.get("file") or "")
        if not path or path in known:
            continue
        hit = next((p for p in known
                    if p.endswith(path) or path.endswith(p)), "")
        if hit:
            item["file"] = hit
        else:
            item["unverified_file"] = True

    ai_verdict = (ai or {}).get("verdict") or ""
    static_findings = static.get("findings") or []
    static_verdict = ("fail" if any(f["severity"] == "critical" for f in static_findings)
                      else "warn" if any(f["severity"] == "high" for f in static_findings)
                      else "pass")
    order = {"pass": 0, "warn": 1, "fail": 2}
    verdict = static_verdict
    if ai_verdict and order[ai_verdict] > order[verdict]:
        verdict = ai_verdict
    if any(f["severity"] == "critical" for f in findings):
        verdict = "fail"

    ai_score = (ai or {}).get("score")
    if ai_score is None:
        score = _clamp(static.get("score"), default=60)
    else:
        score = _clamp(round(ai_score * 0.7 + static.get("score", 60) * 0.3),
                       default=ai_score)
    if static.get("syntax_errors"):
        score = min(score, 30)
        verdict = "fail"

    blocking = ["[%s] %s%s：%s" % (
        f["severity_label"], f["file"] or "全局",
        (" 第 %s 行" % f["line"]) if f["line"] else "", f["title"])
        for f in findings if f["severity"] in ("critical", "high")]

    # 验收对照：AI 给了就用 AI 的，没给的条款标 unknown（不猜）
    answers = {a["criterion"].strip(): a for a in ((ai or {}).get("acceptance") or [])}
    acceptance_results = []
    for item in (payload.get("acceptance") or []):
        text = str(item.get("text") or "").strip()
        hit = answers.get(text)
        acceptance_results.append({
            "criterion": text,
            "status": (hit or {}).get("status") or "unknown",
            "evidence": (hit or {}).get("note") or "本次评审没有给出这一条的结论",
        })

    reviewed_files = [{"path": f.get("path"), "lines": f.get("lines"),
                       "bytes": f.get("bytes"), "node_id": f.get("node_id"),
                       "node_name": f.get("node_name")} for f in (payload.get("files") or [])]
    summary = ((ai or {}).get("summary") or "").strip()
    if not summary:
        summary = ("静态检查了 %d 个文件，发现 %d 个问题；AI 未参与评审。"
                   % (static.get("checked_files") or 0, len(findings)))
    if static.get("syntax_errors"):
        summary = "存在语法错误，代码目前跑不起来。" + (
            " " + summary if summary else "")

    return {
        "kind": "ai-code-review",
        "rubric_version": RUBRIC_VERSION,
        "summary": summary[:600],
        "verdict": verdict,
        "score": score,
        "feasibility": (ai or {}).get("feasibility") or {"score": None, "note": ""},
        "quality": (ai or {}).get("quality") or {"score": None, "note": ""},
        "dimensions": (ai or {}).get("dimensions") or {},
        "findings": _numbered(findings),
        "blocking": blocking,
        "suggestions": (ai or {}).get("suggestions") or [],
        "acceptance_results": acceptance_results,
        "reviewed": {
            "nodes": list(payload.get("review_nodes") or []),
            "files": reviewed_files,
            "missing": list(payload.get("missing") or []),
        },
        "static": {
            "checked_files": static.get("checked_files") or 0,
            "syntax_errors": static.get("syntax_errors") or 0,
            "score": static.get("score"),
            "findings": _numbered(list(static.get("findings") or [])),
        },
        "ai": ai_meta,
        # 兼容 verify-v1：老规格里评审任务声明的是 verify-v1，要求 merged 是布尔
        "merged": verdict != "fail",
    }


# --------------------------------------------------------------------------
# 对外入口
# --------------------------------------------------------------------------
def review(payload, llm, ai_id=None, max_tokens=None):
    """静态检查 + AI 评审；格式失败时有限次数增额并压缩输出后重试。"""
    static = static_review(payload.get("files") or [])
    payload = dict(payload)
    payload["static"] = static
    budget = int(max_tokens or 0) or 4000
    budget = min(REVIEW_MAX_OUTPUT_TOKENS, max(1, budget))
    messages = _ai_messages(payload)
    elapsed = 0.0
    raw = None
    reply = {}
    last_error = None
    for attempt in range(REVIEW_OUTPUT_ATTEMPTS):
        request_messages = messages
        if attempt:
            request_messages = [dict(message) for message in messages]
            request_messages[-1]["content"] += (
                "\n\n上一次回复未能完整解析。请省略推理过程，立即返回完整 JSON。"
                "为避免截断，最多列 5 个最重要的问题（每项 detail/suggestion 各不超过 120 字），"
                "最多列 3 条建议；验收项逐条简短作答。不得省略必需字段，不要输出 Markdown。"
            )
        started = time.time()
        reply = llm.chat(request_messages, force_json=True, temperature=0.1,
                         max_tokens=budget, timeout=180, ai_id=ai_id)
        elapsed += time.time() - started
        content = _reply_text(reply)
        finish = str(reply.get("finish") or "")
        try:
            if finish == "length":
                if not content:
                    raise _empty_reply_error(reply, budget)
                raise llm_client.LLMError(
                    "E-FORMAT",
                    "模型输出的 JSON 被截断（finish_reason=length，max_tokens=%d）" % budget)
            if not content:
                raise _empty_reply_error(reply, budget)
            raw = _parse_json(content, finish)
            last_error = None
            break
        except llm_client.LLMError as exc:
            if getattr(exc, "code", "") != "E-FORMAT":
                raise
            last_error = exc
            if attempt + 1 >= REVIEW_OUTPUT_ATTEMPTS:
                break
            if finish == "length":
                budget = min(REVIEW_MAX_OUTPUT_TOKENS, max(8192, budget * 2))
    if raw is None:
        message = getattr(last_error, "message", "") or str(last_error or "未知格式错误")
        raise llm_client.LLMError(
            "E-FORMAT", "%s（已自动尝试 %d 次，最终 max_tokens=%d）"
            % (message, REVIEW_OUTPUT_ATTEMPTS, budget))

    ai = normalize_report(raw)
    ai_meta = {
        "available": True,
        "model": reply.get("model") or "",
        "elapsed": round(elapsed, 2),
        "usage": reply.get("usage") or {},
        "max_tokens": budget,
        "attempts": attempt + 1,
        "note": "",
    }
    return _merge(payload, static, ai, ai_meta)


def static_only_report(payload, note=""):
    """没配模型时的降级评审：只给静态结论，并明确标注 AI 未参与。"""
    static = static_review(payload.get("files") or [])
    ai_meta = {
        "available": False,
        "model": "",
        "elapsed": 0.0,
        "usage": {},
        "note": note or "没有可用的模型配置，本次只有静态检查结论",
    }
    return _merge(dict(payload, static=static), static, None, ai_meta)


def digest(report, limit=3):
    """把报告压缩成一句人话，给退回意见/事件流用。"""
    report = report or {}
    verdict = report.get("verdict") or "warn"
    label = {"pass": "通过", "warn": "有问题", "fail": "不通过"}.get(verdict, verdict)
    head = "AI 评审%s（%s 分）" % (label, report.get("score"))
    points = [str(x) for x in (report.get("blocking") or [])][:limit]
    if not points:
        findings = report.get("findings") or []
        points = ["[%s] %s" % (f.get("severity_label"), f.get("title"))
                  for f in findings[:limit]]
    return head + ("：" + "；".join(points) if points else "")
