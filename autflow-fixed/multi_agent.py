# -*- coding: utf-8 -*-
"""多智能体协作：可从用户构想讨论生成需求规格，也兼容旧的规格到任务清单流程。

和"让模型直接吐一张流程图"的区别在于分工与约束：

  1. 角色分工 —— 产品经理 / 架构师 / 开发者 / 测试 / 评审，每人只对自己那一段负责；
  2. 两轮讨论 —— 第一轮各自出主张，第二轮互相质疑与修订（不是各说各话）；
  3. 结论收口 —— 需求讨论输出经过校验的需求文档；旧工作流模式输出**任务清单**，
     不输出图；图由代码按任务依赖编排（`plan_from_tasks`）；
  4. 代码兜底 —— 模型给的任务先过 `normalize_tasks`：补字段、修依赖、断环、
     非法值回落到合法值；实在不能用就退回规则分解，绝不让界面拿到半张图。

所有进度都以"发言"为单位抛给上层（`on_minute`），前端可以边讨论边显示。
"""
import copy
import hashlib
import json
import os
import re
import time

import contract as contract_mod

PHASES = ("设计", "编码", "测试", "评审", "交付")
DEFAULT_DISCUSSION_ROUNDS = 3
MAX_DISCUSSION_ROUNDS = 8


def normalize_discussion_rounds(value):
    try:
        rounds = int(value)
    except (TypeError, ValueError):
        rounds = DEFAULT_DISCUSSION_ROUNDS
    return max(1, min(rounds, MAX_DISCUSSION_ROUNDS))


class OutputTruncated(Exception):
    """模型在 max_tokens 内没写完 JSON：带着半截原文抛出来，交给上层记录。"""

    code = "E-TRUNCATED"

    def __init__(self, message, raw=""):
        super().__init__(message)
        self.raw = raw or ""

ROLE_ALIAS = {
    "pm": "产品经理", "产品经理": "产品经理", "product": "产品经理",
    "architect": "架构师", "架构师": "架构师", "arch": "架构师",
    "coder": "开发者", "developer": "开发者", "开发者": "开发者", "后端": "开发者",
    "frontend": "前端", "前端": "前端",
    "tester": "测试", "qa": "测试", "测试": "测试",
    "reviewer": "评审", "review": "评审", "评审": "评审",
}

# 任务角色 → 执行器角色（与 server.TASK_ROLE_TO_AGENT 对齐，这里只保留常用集合）
TASK_ROLES = ("产品经理", "架构师", "后端", "前端", "测试", "评审")
ROLE_TO_AGENT = {"产品经理": "pm", "架构师": "architect", "后端": "coder",
                 "前端": "coder", "测试": "tester", "评审": "reviewer"}

KIND_OF = {"设计": "design", "编码": "implementation", "测试": "verification",
           "评审": "review", "交付": "delivery"}
SCHEMA_OF = {"design": "design-v1", "implementation": "code-result-v1",
             "verification": "test-v1", "review": "verify-v1", "delivery": "verify-v1"}
PRIORITIES = ("P0", "P1", "P2")

DEFAULT_BRIEF = [
    ("pm", "产品经理",
     "你是产品经理。基于规格说明，说明：模块如何切分、优先级排序的理由、"
     "哪些验收条款最关键、规格里哪些地方含糊需要确认。不要写代码。"),
    ("architect", "架构师",
     "你是架构师。说明：整体技术方案、模块之间的接口与数据结构、依赖方向、"
     "最大的技术风险与技术债。不要写完整代码。"),
    ("coder", "开发者",
     "你是开发者。说明：每块功能落在哪些文件、关键实现步骤、实现难点与工作量估算、"
     "需要新增的依赖（尽量为零）。"),
    ("tester", "测试",
     "你是测试工程师。说明：测试策略（单元/接口/回归）、用例矩阵要点、"
     "可自动化的验收方式与测试命令、哪些点难以自动化。"),
    ("reviewer", "评审",
     "你是评审专家。先说结论：这份规格能不能按上面的思路交付；再指出 2-3 个"
     "别人没提到的风险或遗漏（责任、边界、验收盲区）。"),
]


# 群聊成员：key 与 DEFAULT_BRIEF 对齐；focus 是"谁该接这个话头"的判据
GROUP = [
    {"key": "pm", "label": "产品经理", "focus": ["范围", "优先级", "验收", "不做", "需求"]},
    {"key": "architect", "label": "架构师",
     "focus": ["接口", "架构", "数据", "依赖", "风险", "技术"]},
    {"key": "coder", "label": "开发者", "focus": ["文件", "实现", "工作量", "难点", "代码"]},
    {"key": "tester", "label": "测试", "focus": ["用例", "测试", "回归", "可验证", "自动化"]},
    {"key": "reviewer", "label": "评审", "focus": ["遗漏", "阻塞", "异议", "风险", "交付"]},
]
ROLE_BY_KEY = {g["key"]: g for g in GROUP}
STANCES = ("agree", "revise", "block")
STANCE_LABEL = {"agree": "同意", "revise": "要改", "block": "有阻塞"}
CONSENSUS_LABEL = {"reached": "已达成共识", "adopted": "人工拍板采纳",
                   "partial": "部分同意，仍有分歧", "blocked": "有人反对（阻塞）",
                   "none": "未表决"}


class ChatManager:
    """群聊主持人（对应 AutoGen 的 GroupChatManager）：不产出内容，只做调度。

    三件事：
      select()   —— 下一句谁说：有人工指令先让对口的角色接；有未决异议让负责人回应；
                    否则按"还没表态 + 规格关注点"挑人（不是固定的 5 人轮转）；
      vote()     —— 收口前让每个成员对当前方案表态（同意 / 要改 / 有阻塞）；
      conclude() —— 按表决判定共识，没达成时给出还要讨论什么。
    """

    def __init__(self, client, max_rounds=3, turn_cap=18):
        self.client = client
        self.max_rounds = normalize_discussion_rounds(max_rounds)
        self.turn_cap = turn_cap

    def _match_role(self, text, default="pm"):
        text = text or ""
        best, score = None, 0
        for g in GROUP:
            sc = sum(1 for w in g["focus"] if w and w in text)
            if sc > score:
                best, score = g["key"], sc
        return best or default

    def _topic_order(self, spec, candidates):
        body = ((spec.get("body") or "") + " " +
                " ".join(spec.get("constraints") or []))
        bonus = {g["key"]: sum(1 for w in g["focus"] if w in body) for g in candidates}
        idx = {g["key"]: i for i, g in enumerate(GROUP)}
        return sorted(candidates, key=lambda g: (-bonus[g["key"]], idx[g["key"]]))

    def select(self, session, spec):
        """返回 (role_key, 理由)。role_key=None 表示本轮该投票了。"""
        if len(session["minutes"]) >= self.turn_cap:
            return None, "达到发言上限（%d 条）" % self.turn_cap
        pending = [h for h in session.get("humans", []) if not h.get("addressed")]
        if pending:
            human = pending[-1]
            key = human.get("to") or self._match_role(human["text"])
            return key, "回应人工指令：%s" % human["text"][:36]
        open_obj = [o for o in session.get("objections", []) if not o.get("answered")]
        if open_obj:
            obj = open_obj[0]
            return obj.get("owner") or self._match_role(obj["text"]),                 "回应未决异议：%s" % obj["text"][:36]
        counts = {g["key"]: 0 for g in GROUP}
        for m in session["minutes"]:
            if m.get("role") in counts and m.get("kind") != "human":
                counts[m["role"]] += 1
        silent = [g for g in GROUP if counts[g["key"]] == 0]
        if not silent:
            return None, "全员都已发言，转入表决"
        key = self._topic_order(spec, silent)[0]["key"]
        return key, "尚未表态，按规格关注点优先请他先说"

    def vote(self, session, spec, round_no):
        """每个成员根据规格与本轮讨论纪要表态：同意 / 要改 / 有阻塞。"""
        deliverable = ("可执行、可验收的需求规格" if session.get("mode") == "requirements"
                       else "任务清单")
        transcript = "\n".join(
            "%s（第%d轮）：%s" % (m["label"], m.get("round") or 1, m.get("content") or "")
            for m in session.get("minutes", []))
        user = (
            "【规格与项目背景】\n%s\n\n"
            "【截至第 %d 轮的完整讨论纪要】\n%s\n\n"
            "请基于上面的规格和讨论中已经提出的技术方案、模块划分、接口与依赖方向进行表决。"
            "最终%s会在讨论收敛后生成；不要仅因最终文档尚未生成就判定有阻塞。"
            "如果方案确实缺少关键决策，选 revise 并具体指出缺少什么；"
            "只有存在明确不可行或违反约束的问题时才选 block。"
            % (_ctx_brief(spec, session.get("template") or "default"), round_no,
               deliverable,
               transcript or "（本轮还没有讨论发言）"))
        votes = []
        for g in GROUP:
            if not session.get("_alive", lambda: True)():
                break
            system = (
                "你是" + g["label"] + "。现在对规格和讨论中形成的方案表态。"
                + _role_brief(g["key"])
                + " 只根据用户消息中的规格与讨论纪要判断。只输出 JSON："
                "{\"stance\":\"agree|revise|block\",\"reason\":\"一句具体理由\"}。"
                + " agree=可以按这个做；revise=方向可以但要改某处；block=有阻塞不能这么做。"
            )
            obj = _chat_json(self.client, session, system, user=user,
                             ai_id=_ai_of(session, g["key"]) or None) or {}
            stance = str(obj.get("stance") or "").strip().lower()
            if stance not in STANCES:
                stance = "revise"
            votes.append({"role": g["key"], "label": g["label"], "stance": stance,
                          "reason": str(obj.get("reason") or "")[:200]})
        with session["_lock"]:
            session["votes"].append({"round": round_no, "votes": votes})
        return votes

    def conclude(self, session):
        """按最近一轮表决判定共识。"""
        rounds = session.get("votes") or []
        votes = rounds[-1]["votes"] if rounds else []
        if not votes:
            return {"status": "none", "unresolved": [], "agree": [], "block": [], "revise": []}
        agree = [v["label"] for v in votes if v["stance"] == "agree"]
        revise = [v for v in votes if v["stance"] == "revise"]
        block = [v for v in votes if v["stance"] == "block"]
        if block:
            status = "blocked"
            unresolved = ["%s：%s" % (v["label"], v["reason"] or "有阻塞") for v in block]
        elif len(agree) >= 4 and len(revise) <= 1:
            status = "reached"
            unresolved = []
        elif len(agree) == 5:
            status = "reached"
            unresolved = []
        else:
            status = "partial"
            unresolved = ["%s：%s" % (v["label"], v["reason"] or "要改") for v in revise]
        return {"status": status, "agree": agree,
                "revise": [v["label"] for v in revise],
                "block": [v["label"] for v in block],
                "unresolved": unresolved[:6],
                "round": rounds[-1]["round"] if rounds else 0}


def _role_brief(key):
    for k, label, brief in DEFAULT_BRIEF:
        if k == key:
            return brief
    return ""


def _ai_of(session, role):
    """这个角色被指派到哪个 AI（空串 = 默认）。"""
    return ((session.get("role_ais") or {}).get(role) or "").strip()


def resolve_discussion_role_ais(settings, assignments):
    """未显式指派的讨论角色，在已配置的额外 AI 之间轮流分配。"""
    resolved = dict(assignments or {})
    data = getattr(settings, "data", {}) or {}
    pool = [str(ai.get("id") or "").strip() for ai in (data.get("ais") or [])
            if isinstance(ai, dict) and ai.get("id") and ai.get("base_url")
            and ai.get("model") and ai.get("api_key")]
    pool = [ai_id for ai_id in pool if ai_id]
    for index, role in enumerate(GROUP):
        key = role["key"]
        selected = str(resolved.get(key) or "").strip()
        if selected and selected != "default":
            resolved[key] = selected
        elif pool:
            resolved[key] = pool[index % len(pool)]
        elif selected:
            resolved[key] = selected
    return resolved


def _summary_ai(session):
    """需求/任务汇总优先使用产品经理角色的模型，其次任一已指派模型。"""
    assignments = session.get("role_ais") or {}
    pm_ai = str(assignments.get("pm") or "").strip()
    if pm_ai == "default":
        return None
    if pm_ai:
        return pm_ai
    for role in ("reviewer", "architect", "tester", "coder"):
        ai_id = str(assignments.get(role) or "").strip()
        if ai_id and ai_id != "default":
            return ai_id
    return None


def _ai_label(settings, ai_id):
    """给界面看的人类可读名字（模型名或用户起的名字）。"""
    if not ai_id:
        return ""
    try:
        spec = settings.spec(ai_id)
    except Exception:
        return ai_id
    return (spec.get("_ai_label") or spec.get("model") or ai_id)


def _reply_truncated(reply, budget):
    """输出被 max_tokens 截断时，JSON 一定是半截的，要翻倍重来。"""
    usage = (reply or {}).get("usage") or {}
    out = usage.get("completion_tokens", usage.get("out"))
    if not isinstance(out, int) or not budget:
        return False
    return out >= budget


def _chat_json(client, session, system, user=None, max_tokens=700, temperature=0.2,
               ai_id=None, thinking=None):
    """要一段 JSON：正文为空就关掉思考，被截断就翻倍预算，非法 JSON 再追问一次。"""
    messages = [{"role": "system", "content": system}]
    if user is not None:
        messages.append({"role": "user", "content": user})
    budget = max_tokens

    def call(temp, think, msgs=None, size=None):
        reply = client.chat(msgs or messages, temperature=temp, force_json=True,
                            max_tokens=size or budget, ai_id=ai_id, thinking=think)
        _bump(session, reply.get("usage"))
        return reply

    reply = call(temperature, thinking)
    # 推理模型的思维链也算 completion token：短 JSON 调用常被思考吃光预算、正文为空
    if (not (reply.get("content") or "").strip()
            and (reply.get("reasoning") or "").strip() and thinking is not False):
        thinking = False
        reply = call(temperature, thinking)
    if _reply_truncated(reply, budget) and budget < 8000:
        budget = min(budget * 2, 8000)
        reply = call(temperature, thinking)
    obj = _as_json_object(reply.get("content") or "")
    if obj is None:
        messages.append({"role": "assistant", "content": (reply.get("content") or "")[:1500]})
        messages.append({"role": "user",
                         "content": "上面不是合法 JSON。请只输出 JSON 对象，不要任何解释。"})
        reply = call(0.1, False if thinking is False else thinking)
        obj = _as_json_object(reply.get("content") or "")
    return obj


def _bump(session, usage):
    if not isinstance(usage, dict):
        return
    with session["_lock"]:
        for target, keys in (("prompt_tokens", ("prompt_tokens", "in")),
                             ("completion_tokens", ("completion_tokens", "out"))):
            for k in keys:
                v = usage.get(k)
                if isinstance(v, int):
                    session["usage"][target] = session["usage"].get(target, 0) + v
                    break


def _now():
    return time.strftime("%H:%M:%S")


def _ctx_brief(spec, template):
    """把规格压成一段供讨论用的上下文（控制 token，但保留判断所需的信息）。"""
    mods = spec.get("modules") or []
    lines = []
    for i, m in enumerate(mods, 1):
        goals = m.get("goal") or m.get("summary") or ""
        acc = [str(a) for a in (m.get("acceptance") or [])][:4]
        lines.append("%d) %s%s（优先级 %s）%s" % (
            i, m.get("name") or ("模块%d" % i),
            ("：" + goals[:120]) if goals else "",
            m.get("priority") or "P1",
            ("；验收：" + "；".join(acc)) if acc else ""))
    cons = [str(c) for c in (spec.get("constraints") or [])][:6]
    body = (spec.get("body") or "").strip()
    return "\n".join([
        "规格名称：%s" % (spec.get("name") or "未命名"),
        "摘要：%s" % (spec.get("summary") or "（无）"),
        "模块：",
        "\n".join(lines) or "（规格里尚未填写模块）",
        "全局约束：" + ("；".join(cons) if cons else "（无）"),
        "流程模板：%s" % template,
        "正文节选：\n" + (body[:1200] if body else "（无）"),
    ])


def _parse_speech(text):
    """把一次发言整理成 {content, points[]}：能解析出列表就结构化，否则原样保留。"""
    raw = (text or "").strip()
    if not raw:
        return {"content": "", "points": []}
    if raw.startswith("{"):
        try:
            obj = json.loads(raw)
            if isinstance(obj, dict):
                content = str(obj.get("content") or obj.get("reply") or obj.get("summary") or "")
                points = obj.get("points") or obj.get("key_points") or []
                if isinstance(points, str):
                    points = [points]
                return {"content": content.strip(),
                        "points": [str(p).strip() for p in points if str(p).strip()][:5]}
        except Exception:
            pass
    points = []
    keep = []
    for line in raw.splitlines():
        s = line.strip()
        if not s or re.fullmatch(r"要点[:：]?", s):
            continue
        m = re.match(r"^(?:[-*•]|\d+[.、)])\s*(.+)$", s)
        if m:
            item = m.group(1).strip()
            if len(item) > 1:
                points.append(item[:160])
            continue
        keep.append(s)
    content = " ".join(keep)[:600] or (points[0] if points else "")
    return {"content": content, "points": points[:5]}


def _as_json_object(text):
    """从模型输出里抠出 JSON：剥掉 ```json 围栏与前后废话，再取第一个 { 到最后一个 }。"""
    if not text:
        return None
    s = re.sub(r"```[a-zA-Z]*", "", str(text)).strip()
    if not s:
        return None
    start, end = s.find("{"), s.rfind("}")
    if start < 0 or end <= start:
        start, end = s.find("["), s.rfind("]")
        if start < 0 or end <= start:
            return None
    try:
        obj = json.loads(s[start:end + 1])
    except Exception:
        return None
    if isinstance(obj, dict):
        return obj
    if isinstance(obj, list):
        return {"tasks": obj}
    return None


def normalize_requirements(raw):
    """校验讨论汇总出的需求规格；缺少验收条款时拒绝生成不完整文档。"""
    if not isinstance(raw, dict):
        return None, ["输出不是 JSON 对象"]
    name = str(raw.get("name") or "").strip()[:80]
    summary = str(raw.get("summary") or "").strip()[:200]
    body = str(raw.get("body") or "").strip()
    if not name or not summary or not body:
        return None, ["需求文档必须包含 name、summary 和 body"]
    raw_modules = raw.get("modules")
    if not isinstance(raw_modules, list) or not raw_modules:
        return None, ["需求文档至少需要一个模块"]
    if len(raw_modules) > 20:
        return None, ["需求文档模块不能超过 20 个"]
    modules = []
    for index, item in enumerate(raw_modules, 1):
        if not isinstance(item, dict):
            return None, ["第 %d 个模块格式不正确" % index]
        module_name = str(item.get("name") or "").strip()[:60]
        goal = str(item.get("goal") or "").strip()[:200]
        acceptance = item.get("acceptance")
        if isinstance(acceptance, str):
            acceptance = acceptance.splitlines()
        if not module_name or not goal or not isinstance(acceptance, list):
            return None, ["第 %d 个模块缺少名称、目标或验收条款" % index]
        acceptance = [str(value).strip()[:300] for value in acceptance
                      if str(value).strip()][:10]
        if not acceptance:
            return None, ["模块「%s」没有可验证的验收条款" % module_name]
        priority = str(item.get("priority") or "P1").upper()
        if priority not in PRIORITIES:
            priority = "P1"
        modules.append({
            "id": "M%d" % index,
            "name": module_name,
            "goal": goal,
            "priority": priority,
            "acceptance": acceptance,
        })
    constraints = raw.get("constraints") or []
    if isinstance(constraints, str):
        constraints = constraints.splitlines()
    if not isinstance(constraints, list):
        return None, ["constraints 必须是数组"]
    constraints = [str(value).strip()[:300] for value in constraints
                   if str(value).strip()][:20]
    open_questions = raw.get("open_questions") or []
    if isinstance(open_questions, str):
        open_questions = open_questions.splitlines()
    if not isinstance(open_questions, list):
        return None, ["open_questions 必须是数组"]
    open_questions = [str(value).strip()[:300] for value in open_questions
                      if str(value).strip()][:20]
    missing_questions = [question for question in open_questions if question not in body]
    if missing_questions:
        if "待确认问题" not in body:
            body += "\n\n## 待确认问题"
        body += "\n" + "\n".join("- " + question for question in missing_questions)
    return {
        "name": name,
        "summary": summary,
        "body": body[:16000],
        "constraints": constraints,
        "modules": modules,
        "open_questions": open_questions,
    }, []


# ============================================================ 需求讨论 v2
# 讨论对象从「构想」换成「结构化草案」：PM 出 draft → 其他角色只交批注 →
# PM 按索引收口（改字段，不重写文档）→ 三条机器门禁 → reviewer 冷读 →
# 人工决策 → 冻结。只有 mode == "requirements" 走这条链路，
# workflow 模式仍是原来的发言 + 表决。
OPEN_STATES = ("open", "reopened")
LEVEL_RANK = {"VETO": 3, "BLOCKING": 2, "ADVISORY": 1}
ANNOTATE_ROLES = ("reviewer", "architect", "tester", "coder")
MAX_COMMENTS_PER_ROUND = 5
MAX_REOPENS = 2
MAX_GATE_BLOCKERS = 12
MAX_NO_PROGRESS = 1      # 收口后未关闭数没下降，允许几次；超过就停机转人工
MAX_FAKE_FIX = 2         # 同一条「说改好了但验证不通过」最多容忍几次

# 重开不再靠「再开一轮讨论」，而是靠可被代码判断的复查条件（借 am-workflow D-066）。
# 这几种都能在草案文本上直接求值，PM 只能说这几种，不许写自由文本。
RECHECK_KINDS = ("ac_text_changed", "ac_contains", "ac_not_contains", "field_present")

# 只有这些词出现在批注里，才把「转人工」算成业务取舍；否则算技术问题，
# 技术问题必须由 PM 用行业默认值解决，不许留给人类。
BUSINESS_WORDS = ("付费", "价格", "定价", "预算", "成本", "合规", "法律", "合同",
                  "优先级", "排期", "上线时间", "谁负责", "负责人", "范围", "取舍",
                  "客户", "用户群", "商业模式", "采购", "隐私政策", "SLA")

VAGUE_WORDS = ("正常", "良好", "友好", "尽快", "尽量", "合理", "完善", "稳定",
               "流畅", "丰富", "高效", "适当", "足够", "较好", "优秀", "及时",
               "清晰", "简洁", "易用", "健壮", "美观")
MEASURE_EVIDENCE_RE = re.compile(
    r"(GET|POST|PUT|DELETE|PATCH|curl|wget|pytest|unittest|jest|vitest|tox|"
    r"assert|expect|SELECT|INSERT|UPDATE|"
    r"grep|sort|uniq|diff|wc|find|awk|sed|head|tail|cat|xargs|tee|"
    r"bash|python3?|pip|npm|pnpm|yarn|node|go\s+test|cargo|java|mvn|gradle|"
    r"docker|git|make|cmake|jq|ssh|scp|rsync|chmod|tar|sqlite3|psql|mysql|"
    r"mypy|ruff|flake8|eslint|tsc|webpack|vite|"
    r"运行|执行|调用|输入|点击|返回|写入|读取|采样|测量|查询|统计|导出|打印|"
    r"https?://|[A-Za-z_][A-Za-z0-9_]*\s*\(|"
    r"[≥≤<>=]\s*\d+|\d+\s*(ms|毫秒|秒|s|次|条|个|人|%|MB|KB|GB|分钟|小时|天|行))")
# 有空话时要求更强的手段：带参数的命令、反引号命令、数字+单位或明确比较
MEASURE_STRONG_RE = re.compile(
    r"(`[^`\n]{2,}`|(?:curl|pytest|grep|sort|uniq|diff|find|wc|awk|sed|npm|pnpm|"
    r"python3?|node|go|docker|git|bash|sh|make|mvn|cargo|java)\s+-[A-Za-z-]|"
    r"[≥≤<>=]\s*\d+|\d+\s*(ms|毫秒|秒|次|条|%|MB|KB|GB|分钟|小时|天|行))")

ANNOTATE_LENS = {
    "reviewer": ("挑「不可实施」和「不可验证」：验收条款没有可观察的输入/输出/阈值、"
                 "边界与异常没覆盖、状态机缺分支、同一件事在两处说法冲突。"
                 "每条必须给 evidence（引草案原文）或 counterexample（什么输入会让它失败）。"),
    "tester": ("只挑「这条验收能不能写成测试」：缺前置条件、缺预期输出、缺阈值、"
               "需要外部不可控资源、一条里混了多个断言。"
               "每条给 missing（缺什么才能写测试）或 counterexample。"),
    "architect": ("只挑架构层面的洞：模块职责重叠、接口/数据形状没定、依赖方向反了、"
                  "跨模块时序没说清、性能/离线/兼容约束没有可检查的落点。"
                  "每条必须给 evidence（原文）或 counterexample（会在什么场景崩）。"),
    "coder": ("只挑「按这份文档写代码会卡住」的地方：歧义、缺字段、缺错误码、"
              "缺输入校验规则、缺默认值、一句话里有两个互斥要求。"
              "每条给 missing（缺哪个决定）或 evidence。"),
}

DRAFT_SYSTEM = (
    "你是需求工程师，只做一件事：把用户构想写成结构化需求草案。"
    "硬规则：①每个模块至少一条验收条款；②每条验收必须给 measure——写清怎么验证才算通过"
    "（用什么输入或命令、调用哪个接口、观察什么输出、阈值多少），measure 不能复述条款，"
    "禁止「正常/良好/友好/尽快/尽量/合理/完善/稳定/流畅」这类无法观测的词；"
    "③不编造构想里没有的业务规则，拿不准就放进 open_questions，并给 2-3 个带影响说明的选项"
    "和一个默认值；④约束只写必要且可检查的；⑤out_of_scope 写清这次不做什么；"
    "⑥**验收必须自洽**：任何一条验收都不能依赖 open_questions 里的未决项；"
    "拿不准的细节先按行业惯例定一个默认值写进验收的 measure（默认值是否需要人确认放到"
    "open_questions 里说明），否则验收会变成「等一个问题答复才能验」；"
    "⑦凡验收里会调用 HTTP 接口的，必须在 apis 里逐条声明 `METHOD /path`（可附"
    "“成功 200；未登录 401”），验收只能引用这里声明过的路由与方法；"
    "验收条款要写出完整路径、方法与状态码，不得省略。"
    "只输出 JSON 对象，不要围栏和解释。格式："
    '{"name":"需求名称","summary":"一句话说清做什么、给谁用",'
    '"modules":[{"name":"模块名","goal":"这个模块要达成的可观察目标","priority":"P0|P1|P2",'
    '"acceptance":[{"text":"验收条款","measure":"怎么验证才算过",'
    '"probe":"可选：能直接跑的命令，退出码即判据","source":"来自构想的哪句/assumption"}]}],'
    '"apis":["GET /api/example（成功 200；未登录 401）"],'
    '"constraints":[{"text":"全局约束","measure":"怎么检查"}],'
    '"out_of_scope":["这次不做的事"],'
    '"open_questions":[{"question":"还没定的事","options":[{"label":"选项","impact":"选它的影响"}],'
    '"default":"建议默认值"}]}'
)

ANNOTATE_SYSTEM = (
    "你是需求评审员，负责挑这份草案的毛病。你的职责范围：%s\n"
    "规则：①只对草案里真实存在的文字提问，每条必须能指到一个 target；"
    "②level 用 VETO（不可行/违反硬约束/合规风险，每轮最多 2 条且必须带反例）、"
    "BLOCKING（不改就没法实施或没法验收）、ADVISORY（建议）；"
    "③target 只能是草案里的 ID，例如 M1、AC-1.2、C1；"
    "④没意见就输出 {\"comments\":[]}，不要为了凑数编问题。"
    "只输出 JSON 对象："
    '{"comments":[{"level":"VETO|BLOCKING|ADVISORY","target":"AC-1.2",'
    '"evidence":"草案原文片段","missing":"缺什么","counterexample":"什么输入会失败",'
    '"defect":"一句话说清问题","fix":"建议怎么改"}]}'
)

CLOSE_SYSTEM = (
    "你是产品经理，负责按批注改自己的草案。你只能做三件事："
    "①accept：用 patch 改一个字段（target + field + new），必须写 resolved_how 说明改在哪儿、"
    "为什么这样就解决了；②defer：这条我没法自己定，转人工决策（前提是你给出建议默认值——"
    "note 里写你建议怎么办）；③reject：只对 ADVISORY 有效。BLOCKING 不许驳回，VETO 你动不了。"
    "硬规则：**(a) patch 的 target 必须就是被批注的那一处**（AC-1.2 的批注只能改 AC-1.2，"
    "改别处一律不认）；**(b) 验收条款只能靠改 text/measure/probe 解决**，改 source 不算修复；"
    "**(c) 技术问题不许 defer**——能用行业默认值解决的一律 accept 并 patch，默认值写进 "
    "resolved_how（人工会在决策记录里看到并能否决）；只有真正的业务取舍（谁付费、优先级、"
    "合规口径、范围）才 defer，且 defer 时必须写 kind=\"business\"。"
    "多条批注指同一处时，一次 patch 解决，不要逐条 defer。"
    "可选：给动作附 recheck 说明「什么情况下这条要复查」，只能是 "
    "{\"kind\":\"ac_contains|ac_not_contains|ac_text_changed|field_present\","
    "\"target\":\"AC-1.2\",\"pattern\":\"正则或关键词\"}；不写就按「那处一改就复查」处理。"
    "patch 的 field 只能是：验收条款 text/measure/probe，模块 goal，约束 text/measure。"
    "不要重写整份文档，不要改没被批注的地方。只输出 JSON："
    '{"actions":[{"comment":"C1","action":"accept","patch":{"target":"AC-1.2",'
    '"field":"measure","new":"新内容"},"resolved_how":"改了什么、为什么够了"},'
    '{"comment":"C2","action":"defer","kind":"business","note":"我建议默认这样，但要你确认"}]}'
)

CONTRACT_REPAIR_SYSTEM = (
    "你是需求工程师兼接口设计者。需求规格在冻结契约前被机器校验发现接口冲突。"
    "你的任务只做一件事：让规格里的接口声明与验收条款完全自洽。"
    "硬规则：①人工已确定的决策优先级最高，不得推翻或绕过；"
    "②apis 返回修订后的完整接口清单，每条形如 `METHOD /path（成功 200；未登录 401）`，"
    "路径、方法必须完整；③验收条款引用接口时必须使用 apis 里声明过的方法与路径，"
    "并写出 2xx/4xx 状态码；④尾斜杠、路径参数都算路由差异，必须与声明一致；"
    "⑤不要编造需求范围外的接口：如果验收成功调用的接口确实属于本规格，就把它补进 apis；"
    "如果验收写错了路由或方法，就修正验收条款；⑥只改与冲突直接相关的内容，"
    "不要改需求目标、模块范围，也不要新增业务规则。"
    "只输出 JSON 对象，不要围栏和解释："
    '{"apis":["GET /api/example（成功 200；未登录 401）"],'
    '"fixes":[{"id":"AC-1.1","text":"修正后的验收条款","measure":"修正后的验证方式"}]}'
)

COLD_READ_SYSTEM = (
    "你是没参加过讨论的评审员。第一次看到这份需求草案，只回答一个问题："
    "照着它能不能直接开始实施、并照着验收？不要评价写作风格，不要提改进建议。"
    "只输出 JSON：{\"verdict\":\"APPROVE|BLOCK\","
    '"comments":[{"target":"AC-1.2","defect":"这里做不到/验不了","evidence":"原文"}]}，'
    "BLOCK 时最多 3 条，每条必须是「照文档实施会卡住」的硬伤。"
)

COLD_CHECK_SYSTEM = (
    "你是没参加过讨论的评审员。给你一份草案和一批「上一轮说已经改好」的清单。"
    "逐条判断：清单里说的修改，能不能在草案的指定位置看到？看不到就是 false。"
    "只输出 JSON：{\"checks\":[{\"comment\":\"C1\",\"path\":\"AC-1.2.measure\","
    "\"ok\":true,\"why\":\"看到的原文\"}]}"
)

VERIFY_SYSTEM = (
    "你是之前提过批注的评审员，现在只做一件事：核对「我提的问题到底改没改到点上」。"
    "给你我自己的批注、产品经理的改动说明、以及那一处改动前后的原文。"
    "规则：①只判断这条批注指出的缺陷是否已被消除，**不许提新问题、不许扩大范围**；"
    "②resolved=true 时必须给 quote，quote 必须是改动后原文里逐字存在的片段（不要改写）；"
    "③改动没落到我指的那个字段/那句话上，就是 false，why 要说清差在哪；"
    "④拿不准就判 false（宁可让人再看一眼，也不要放行假修复）。"
    "只输出 JSON：{\"verdicts\":[{\"id\":\"C7\",\"resolved\":true,"
    "\"quote\":\"改动后原文片段\"},{\"id\":\"C9\",\"resolved\":false,\"why\":\"差在哪\"}]}"
)

COLD_AUDIT_SYSTEM = (
    "你是没参加过讨论的验收执行者，不是评审员。给你一份需求草案，你只做两件事："
    "①对每条验收条款，判断一个没参与讨论的人能不能照着 measure/probe 真跑一遍拿到明确结论"
    "（不能是「人工核对」「看是否正常」这种）；②判断它是否与文档里其它条款互相矛盾。"
    "**不许提新需求、不许评价写作风格、不许扩大范围。**"
    "只输出 JSON：{\"audit\":[{\"ac\":\"AC-1.2\",\"ok\":false,"
    "\"kind\":\"unexecutable|contradiction\",\"reason\":\"照做会卡在哪\","
    "\"fix\":\"measure 该怎么写\"}]}，最多 3 条失败项，ok=true 的不必列出。"
)


def _s(value, limit=600):
    """把模型给的任意值压成单行字符串。"""
    if isinstance(value, (list, tuple)):
        value = "；".join(str(v) for v in value if str(v).strip())
    if isinstance(value, dict):
        value = value.get("text") or value.get("label") or ""
    return " ".join(str(value or "").split())[:limit]


def _priority(value):
    text = _s(value, 8).upper()
    return text if text in ("P0", "P1", "P2") else "P1"


def _next_id(items, prefix):
    used = {str(i.get("id")) for i in items or [] if isinstance(i, dict)}
    n = 1
    while "%s%d" % (prefix, n) in used:
        n += 1
    return "%s%d" % (prefix, n)


def _ac_iter(draft):
    for module in (draft or {}).get("modules") or []:
        for ac in module.get("acceptance") or []:
            yield module, ac


def _all_acceptance(draft):
    return [ac for _, ac in _ac_iter(draft)]


def normalize_draft(raw):
    """把 PM 的草案整理成带稳定 ID 的结构；返回 (draft, errors)。"""
    errors = []
    if not isinstance(raw, dict):
        return None, ["模型没有返回 JSON 对象"]
    name = _s(raw.get("name"), 80)
    summary = _s(raw.get("summary"), 300)
    if not name:
        errors.append("缺 name")
    if not summary:
        errors.append("缺 summary")

    modules = []
    for i, item in enumerate(raw.get("modules") or [], 1):
        if isinstance(item, str):
            item = {"goal": item}
        if not isinstance(item, dict):
            continue
        goal = _s(item.get("goal") or item.get("name"), 300)
        title = _s(item.get("name"), 60) or ("模块 %d" % i)
        acs = []
        for j, ac in enumerate(item.get("acceptance") or [], 1):
            if isinstance(ac, str):
                ac = {"text": ac}
            if not isinstance(ac, dict):
                continue
            text = _s(ac.get("text") or ac.get("clause"), 2000)
            if not text:
                continue
            acs.append({"id": "AC-%d.%d" % (i, j), "text": text,
                        "measure": _s(ac.get("measure"), 2000),
                        "probe": _s(ac.get("probe") or ac.get("probe_cmd"), 1000),
                        "source": _s(ac.get("source"), 400)})
        if not goal:
            errors.append("第 %d 个模块缺 goal" % i)
        if not acs:
            errors.append("第 %d 个模块没有验收条款" % i)
        modules.append({"id": "M%d" % i, "name": title, "goal": goal,
                        "priority": _priority(item.get("priority")),
                        "acceptance": acs})

    constraints = []
    for i, item in enumerate(raw.get("constraints") or [], 1):
        if isinstance(item, str):
            item = {"text": item}
        if not isinstance(item, dict):
            continue
        text = _s(item.get("text"), 1000)
        if not text:
            continue
        constraints.append({"id": "C%d" % (len(constraints) + 1), "text": text,
                            "measure": _s(item.get("measure"), 1000)})

    apis = []
    raw_apis = raw.get("apis") or []
    if isinstance(raw_apis, str):
        raw_apis = raw_apis.splitlines()
    if not isinstance(raw_apis, list):
        raw_apis = []
    for item in raw_apis:
        if isinstance(item, dict):
            text = _s(item.get("text") or item.get("endpoint") or
                      item.get("declaration"), 500)
        else:
            text = _s(item, 500)
        if not text or text in apis:
            continue
        apis.append(text)

    out_of_scope = []
    for item in raw.get("out_of_scope") or []:
        text = _s(item, 400)
        if text:
            out_of_scope.append({"id": "OOS%d" % (len(out_of_scope) + 1), "text": text})

    questions = []
    for item in raw.get("open_questions") or []:
        if isinstance(item, str):
            item = {"question": item}
        if not isinstance(item, dict):
            continue
        question = _s(item.get("question"), 300)
        if not question:
            continue
        options = []
        for opt in item.get("options") or []:
            if isinstance(opt, str):
                opt = {"label": opt}
            if not isinstance(opt, dict):
                continue
            label = _s(opt.get("label"), 160)
            if label:
                options.append({"label": label, "impact": _s(opt.get("impact"), 160)})
        questions.append({"id": "Q%d" % (len(questions) + 1), "question": question,
                          "options": options[:4], "default": _s(item.get("default"), 200),
                          "kind": "decision", "source": ""})

    if not modules:
        errors.append("草案一个模块都没有")
    if errors:
        return None, errors
    return {"name": name, "summary": summary, "modules": modules,
            "apis": apis[:80],
            "constraints": constraints, "out_of_scope": out_of_scope,
            "open_questions": questions}, []


def draft_targets(draft):
    """草案里所有可被批注/补丁指的 ID → (类型, 对象)。"""
    targets = {"DOC": ("doc", draft)}
    for module in (draft or {}).get("modules") or []:
        targets[module["id"]] = ("module", module)
        for ac in module.get("acceptance") or []:
            targets[ac["id"]] = ("ac", ac)
    for item in (draft or {}).get("constraints") or []:
        targets[item["id"]] = ("constraint", item)
    for item in (draft or {}).get("out_of_scope") or []:
        targets[item["id"]] = ("oos", item)
    for item in (draft or {}).get("open_questions") or []:
        targets[item["id"]] = ("question", item)
    return targets


PATCH_FIELDS = {
    "ac": ("text", "measure", "probe", "source"),
    "module": ("goal", "name"),
    "constraint": ("text", "measure"),
    "doc": ("name", "summary"),
    "oos": ("text",),
    "question": (),
}


def _hash8(text):
    return hashlib.sha1(str(text or "").encode("utf-8")).hexdigest()[:8]


def _target_obj(draft, target):
    return draft_targets(draft).get(target, (None, None))


def _target_text(draft, target):
    """某一处的全部可读文本（用于冷读核对、复查哈希、证据比对）。"""
    kind, obj = _target_obj(draft, target)
    if kind is None or not isinstance(obj, dict):
        return ""
    keys = ("text", "measure", "probe", "goal", "summary", "name")
    return "\n".join(str(obj.get(k) or "") for k in keys if obj.get(k))


def _defect_key(text):
    """批注身份归一：去掉数字/标点/空白，只留中文词与英文词。"""
    return set(re.findall(r"[A-Za-z]{3,}|[\u4e00-\u9fa5]{2,}", _s(text, 400).lower()))


def _same_issue(a, b, threshold=0.6):
    """同一处 + 缺陷措辞高度重合 = 同一个问题（防止换个说法反复新开）。"""
    if (a.get("target") or "") != (b.get("target") or ""):
        return False
    ka = _defect_key(a.get("defect") or a.get("missing"))
    kb = _defect_key(b.get("defect") or b.get("missing"))
    if not ka or not kb:
        return (a.get("defect") or "") == (b.get("defect") or "")
    return len(ka & kb) / float(len(ka | kb)) >= threshold


def comment_kind(comment):
    """技术问题 vs 业务取舍：只有业务问题允许留给人，技术问题必须 PM 自己定。"""
    text = " ".join([_s(comment.get("defect"), 200), _s(comment.get("missing"), 200),
                     _s(comment.get("fix"), 200), _s(comment.get("evidence"), 200)])
    return "business" if any(word in text for word in BUSINESS_WORDS) else "technical"


def validate_recheck(raw, draft):
    """PM 给的复查条件必须是可被代码求值的枚举之一。返回 (trigger, error)。"""
    if not isinstance(raw, dict):
        return None, "复查条件必须是对象（kind/target/pattern）"
    kind = _s(raw.get("kind"), 30)
    if kind not in RECHECK_KINDS:
        return None, "复查条件的 kind 只能是 %s" % "/".join(RECHECK_KINDS)
    trigger = {"kind": kind}
    if kind == "field_present":
        target = _s(raw.get("target"), 40)
        field = _s(raw.get("field"), 20)
        if not target or not field:
            return None, "field_present 需要 target 与 field"
        if _target_obj(draft, target)[0] is None:
            return None, "复查条件的 target 不存在：%s" % target
        trigger.update({"target": target, "field": field})
        return trigger, ""
    target = _s(raw.get("target"), 40)
    if not target or _target_obj(draft, target)[0] is None:
        return None, "复查条件的 target 不存在：%s" % (target or "（空）")
    trigger["target"] = target
    if kind in ("ac_contains", "ac_not_contains"):
        pattern = _s(raw.get("pattern"), 120)
        if not pattern:
            return None, "%s 需要 pattern" % kind
        trigger["pattern"] = pattern
    return trigger, ""


def recheck_hit(draft, trigger):
    """复查条件是否命中（命中 = 该条批注应该重新打开）。纯代码判断，不问模型。"""
    if not isinstance(trigger, dict) or not trigger:
        return False
    kind = trigger.get("kind")
    target = trigger.get("target")
    text = _target_text(draft, target)
    if kind == "ac_text_changed":
        return _hash8(text) != trigger.get("hash")
    if kind == "ac_contains":
        try:
            return re.search(trigger.get("pattern") or "", text) is not None
        except re.error:
            return (trigger.get("pattern") or "") in text
    if kind == "ac_not_contains":
        try:
            return re.search(trigger.get("pattern") or "", text) is None
        except re.error:
            return (trigger.get("pattern") or "") not in text
    if kind == "field_present":
        return bool(_s((_target_obj(draft, target)[1] or {}).get(trigger.get("field")), 600))
    return False


def converged(draft, comments):
    """收口不变量：每条批注都必须落进「改好（带复查条件）／转人工（带默认值）／驳回」。

    返回违反项；空列表 = 机器侧已经收口，剩下的只可能是人的业务取舍。
    """
    problems = []
    for item in comments or []:
        state = item.get("state")
        if state in OPEN_STATES:
            if item.get("level") in ("VETO", "BLOCKING"):
                problems.append({"rule": "open_blocking", "id": item.get("id"),
                                 "target": item.get("target")})
            continue
        close = item.get("close") or {}
        if close.get("action") == "human" or state == "rejected":
            continue
        if not close.get("recheck"):
            problems.append({"rule": "closed_without_recheck", "id": item.get("id"),
                             "target": item.get("target")})
    for question in (draft or {}).get("open_questions") or []:
        if (question.get("kind") or "technical") == "technical" and not question.get("default"):
            problems.append({"rule": "technical_without_default",
                             "id": question.get("id"), "target": question.get("id")})
    return problems


def apply_patch(draft, patch):
    """单字段补丁：改一处、必须真变。返回 (错误, 被改动的 target ID)。"""
    if not isinstance(patch, dict):
        return "patch 必须是对象", ""
    target = _s(patch.get("target"), 40)
    field = _s(patch.get("field"), 20)
    if not target or not field:
        return "patch 缺 target 或 field", ""
    kind, obj = draft_targets(draft).get(target, (None, None))
    if kind is None:
        return "target 不存在：%s" % target, ""
    allowed = PATCH_FIELDS.get(kind, ())
    if field not in allowed:
        return "%s 不能改 %s（只允许 %s）" % (target, field,
                                            "/".join(allowed) or "无"), ""
    value = _s(patch.get("new"), 600)
    if not value:
        return "新内容是空的", ""
    before = json.dumps(obj, ensure_ascii=False, sort_keys=True)
    obj[field] = value
    after = json.dumps(obj, ensure_ascii=False, sort_keys=True)
    if before == after:
        return "补丁没有改动任何内容", ""
    return "", target


def measure_problem(ac):
    """验收条款的验证方式够不够硬：空、复述、空话、没有可执行手段都算不合格。

    measure 是给人看的步骤，probe 是机器/人皆可照跑的命令（退出码即判据）；
    两者有一处能落到可执行手段上就算过，都没有就不合格。
    """
    text = _s(ac.get("text"), 300)
    measure = _s(ac.get("measure"), 300)
    probe = _s(ac.get("probe"), 300)
    if not text:
        return "没有验收条款"
    if not measure:
        return "缺「验证方式」（用什么输入/命令、看什么输出、阈值多少）"
    if measure == text:
        return "验证方式只是把条款抄了一遍"
    if len(measure) < 6:
        return "验证方式太短，别人照着验不了"
    vague = [w for w in VAGUE_WORDS if w in measure]
    if vague and not (MEASURE_STRONG_RE.search(measure)
                      or (probe and MEASURE_STRONG_RE.search(probe))):
        return "验证方式里有空话（%s），要写可观察的输入/命令/输出/数值" % "、".join(vague[:3])
    if not (MEASURE_EVIDENCE_RE.search(measure) or (probe and MEASURE_EVIDENCE_RE.search(probe))):
        return "验证方式里没有可执行的手段（命令、接口、函数名或「数字+单位」）"
    if probe and not MEASURE_STRONG_RE.search(probe) and not MEASURE_EVIDENCE_RE.search(probe):
        return "probe 不像能直接跑的命令（退出码要能判过不过）"
    return ""


def gate_ok(draft, comments):
    return requirements_gate(draft, comments)["ok"]


_DECISION_CONFLICT_RULES = (
    ("登录方式", r"任意学号|假登录|不做白名单|不校验白名单|无需白名单", r"白名单"),
    ("登录", r"不做登录|无需登录|免登录|不需要登录|不登录",
     r"登录成功|登录失败|Set-Cookie|sid|会话|401"),
    ("持久化", r"不做持久化|不持久化|仅内存|内存存储|不存盘",
     r"持久化|重启后|SQLite|数据库|data/[\w./-]+\.json"),
    ("前端", r"不做前端|无前端|不需要前端|只做\s*API|只提供\s*API|无\s*UI",
     r"页面|首页|前端|HTML"),
    ("管理员/审批", r"不做管理员|无管理员|没有管理员|不做审批|无审批|没有审批",
     r"管理员|审批"),
)


def decision_conflict_problems(draft, decisions):
    """已确认决策与验收/接口/约束文本互相矛盾时，返回可读问题。"""
    if not decisions:
        return []
    corpus = []
    for _, ac in _ac_iter(draft):
        for key in ("text", "measure", "probe"):
            corpus.append(str(ac.get(key) or ""))
    for api in (draft or {}).get("apis") or []:
        corpus.append(str(api))
    for item in (draft or {}).get("constraints") or []:
        if isinstance(item, dict):
            for key in ("text", "measure"):
                corpus.append(str(item.get(key) or ""))
    corpus_text = "\n".join(corpus)
    problems = []
    for item in decisions or []:
        if not isinstance(item, dict):
            continue
        choice = _s(item.get("choice"), 500)
        if not choice:
            continue
        for label, negative, positive in _DECISION_CONFLICT_RULES:
            if re.search(negative, choice) and re.search(positive, corpus_text, re.I):
                problems.append("决策「%s」与验收/接口约定冲突（%s）"
                                % (choice[:80], label))
                break
    return problems


def requirements_gate(draft, comments, decisions=None):
    """三条机器门禁，前端、收口、冻结共用同一个判定。"""
    comments = comments or []
    blockers = []
    for item in sorted(comments, key=lambda x: -LEVEL_RANK.get(x.get("level"), 0)):
        if item.get("state") in OPEN_STATES and item.get("level") in ("VETO", "BLOCKING"):
            blockers.append({"rule": "blocking_open", "target": item.get("target"),
                             "detail": "%s[%s] %s" % (item.get("id"), item.get("level"),
                                                      _s(item.get("defect"), 120))})
    for _, ac in _ac_iter(draft):
        problem = measure_problem(ac)
        if problem:
            blockers.append({"rule": "measure", "target": ac["id"],
                             "detail": "%s「%s」%s" % (ac["id"], _s(ac.get("text"), 40),
                                                      problem)})
    for question in (draft or {}).get("open_questions") or []:
        blockers.append({"rule": "open_question", "target": question.get("id"),
                         "detail": _s(question.get("question"), 140)})
    for problem in decision_conflict_problems(draft, decisions or []):
        blockers.append({"rule": "decision_conflict", "target": "决策",
                         "detail": problem})
    total = len(_all_acceptance(draft))
    if not total:
        # 空文档永远"门禁通过"是最危险的失败模式：没有验收就等于没法定验收标准
        blockers.append({"rule": "empty", "target": "-",
                         "detail": "需求文档里没有任何验收条款，不能冻结"})
    bad = len([b for b in blockers if b["rule"] == "measure"])
    return {
        "ok": not blockers,
        "blockers": blockers[:MAX_GATE_BLOCKERS],
        "counts": {
            "open_blocking": len([b for b in blockers if b["rule"] == "blocking_open"]),
            "acceptance_total": total,
            "acceptance_bad": bad,
            "open_questions": len((draft or {}).get("open_questions") or []),
            "decision_conflict": len([b for b in blockers
                                      if b["rule"] == "decision_conflict"]),
        },
    }


def _clean_comment(raw, draft, role, round_no, cid):
    """一条批注：target 必须存在，没有证据的降级为建议。"""
    if not isinstance(raw, dict):
        return None, "不是对象"
    targets = draft_targets(draft)
    level = _s(raw.get("level"), 12).upper()
    if level not in LEVEL_RANK:
        level = "BLOCKING"
    target = _s(raw.get("target"), 40)
    if target and target not in targets:
        # 允许写成 AC-1.2 之外的近似写法：唯一前缀匹配才接受
        hits = [key for key in targets if key.upper() == target.upper()]
        if not hits:
            return None, "target 不存在：%s" % target
        target = hits[0]
    if not target:
        return None, "没有 target"
    evidence = _s(raw.get("evidence"), 400)
    missing = _s(raw.get("missing"), 400)
    counter = _s(raw.get("counterexample"), 400)
    defect = _s(raw.get("defect"), 300)
    fix = _s(raw.get("fix"), 300)
    if not (evidence or missing or counter):
        if not defect:
            return None, "既没有证据也没有问题描述"
        level = "ADVISORY"
    if role == "cold_read" and level != "BLOCKING":
        level = "BLOCKING"
    return {"id": cid, "role": role, "round": round_no, "level": level,
            "target": target, "evidence": evidence, "missing": missing,
            "counterexample": counter,
            "defect": defect or ("缺少：" + missing if missing else "缺陷未描述"),
            "fix": fix, "state": "open", "reopens": 0, "at": _now(),
            "close": None}, ""


def _merge_comment(existing, item):
    """同一处已经有一条未关闭批注：并进去，而不是再记一条（否则四路各说一遍就淹了）。"""
    if LEVEL_RANK.get(item.get("level"), 0) > LEVEL_RANK.get(existing.get("level"), 0):
        existing["level"] = item["level"]
    defect = _s(item.get("defect"), 300)
    if defect and defect not in (existing.get("defect") or ""):
        existing["defect"] = ((existing.get("defect") or "") + "；另外：" + defect)[:300]
    for key in ("evidence", "missing", "counterexample"):
        value = _s(item.get(key), 400)
        if value and value not in (existing.get(key) or ""):
            existing[key] = ((existing.get(key) or "") + "｜" + value)[:400]
    if item.get("fix") and not existing.get("fix"):
        existing["fix"] = item["fix"]
    roles = existing.setdefault("roles", [existing.get("role")])
    if item.get("role") and item.get("role") not in roles:
        roles.append(item.get("role"))
    existing.setdefault("sources", [existing.get("id")]).append(item.get("id"))


def _add_comments(session, items, log_prefix=""):
    """归一 + 去重后并入会话。

    同一个问题（同一处 + 缺陷措辞重合）只保留一条；已经关过的同一问题再被提起，
    只记 seen_again，不重开——重开只认复查条件，否则讨论永远收不了口。
    """
    with session["_lock"]:
        existing = session.get("comments") or []
        fresh = []
        for item in items:
            # ① 同一处已经有未关闭批注：并进去（四路各说一遍不能算四问题）
            twin = next((cand for cand in existing
                         if cand.get("target") == item.get("target")
                         and cand.get("state") in OPEN_STATES), None)
            if twin is not None:
                _merge_comment(twin, item)
                continue
            # ② 已经关过的同一个问题又被提起：只记次数，不重开（重开只认复查条件）
            twin = next((cand for cand in existing if _same_issue(cand, item)), None)
            if twin is not None:
                twin["seen_again"] = int(twin.get("seen_again") or 0) + 1
                continue
            fresh.append(item)
            existing.append(item)
        session["comments"] = existing
        return fresh


def _reopen_related(comments, closer, touched, log):
    """PM 改动同一处时，之前验过那处的批注要重开（最多 MAX_REOPENS 次）。"""
    for other in comments:
        if other is closer or other.get("state") != "closed":
            continue
        if other.get("target") != touched:
            continue
        other["reopens"] = int(other.get("reopens") or 0) + 1
        other["close"] = None
        if other["reopens"] > MAX_REOPENS:
            other["state"] = "open"
            other["stuck"] = True
            log.append("%s 重开次数用尽，转人工" % other["id"])
        else:
            other["state"] = "reopened"
            log.append("%s 因 %s 改了同一处而重开" % (other["id"], touched))


def _question_from_comment(draft, comment, note=""):
    """把一条批注转成待确认问题；同一处（target）只留一个问题，避免决策卡爆炸。"""
    questions = draft.setdefault("open_questions", [])
    target = _s(comment.get("target"), 40)
    defect = _s(comment.get("defect") or comment.get("missing"), 200)
    fix = _s(comment.get("fix"), 160)
    for existing in questions:
        if not str(existing.get("question") or "").startswith(target + "："):
            continue
        if defect and defect not in existing["question"]:
            existing["question"] = (existing["question"] + "；另外：" + defect)[:300]
        if fix and not any(o.get("label") == fix for o in existing.get("options") or []):
            existing.setdefault("options", []).append({"label": fix,
                                                       "impact": "按批注建议改"})
        if note and not existing.get("default"):
            existing["default"] = _s(note, 200)
        existing.setdefault("sources", []).append(comment["id"])
        return existing
    question = {
        "id": _next_id(questions, "Q"),
        "question": "%s：%s" % (target, defect),
        "options": ([{"label": fix, "impact": "按批注建议改"}] if fix else []),
        "default": _s(note or fix, 200),
        "kind": "decision", "source": comment["id"], "sources": [comment["id"]],
    }
    questions.append(question)
    return question


def apply_actions(draft, comments, actions, errors=None):
    """把 PM 的收口动作落到草案上；返回可读的处理日志。

    errors 传进来时，会把**不合规**的动作追加进去：这类动作不改文档，
    调用方据此打回 PM 重做一次——宁可重做，也不许假修复流过去。
    """
    errors = errors if errors is not None else []
    by_id = {c["id"]: c for c in comments}
    log = []
    for action in actions or []:
        if not isinstance(action, dict):
            continue
        cid = _s(action.get("comment"), 20)
        item = by_id.get(cid)
        if not item:
            log.append("未知批注 %s，已忽略" % cid)
            errors.append("%s：未知批注 ID" % (cid or "（空）"))
            continue
        if item.get("state") not in OPEN_STATES:
            log.append("%s 已经关闭，动作忽略" % cid)
            continue
        act = _s(action.get("action"), 12).lower()
        level = item.get("level")
        if act == "reject":
            if level != "ADVISORY":
                msg = "%s 是 %s，PM 不能驳回（只能改，或转人工）" % (cid, level)
                log.append(msg)
                errors.append(msg)
                continue
            item["state"] = "rejected"
            item["close"] = {"action": "reject", "note": _s(action.get("note"), 300),
                             "by": "pm", "at": _now()}
            log.append("%s 已驳回（建议类）" % cid)
            continue
        if act == "defer":
            note = _s(action.get("note"), 300)
            kind = _s(action.get("kind"), 12).lower()
            if kind not in ("business", "technical"):
                kind = comment_kind(item)
            if kind == "technical" and len(note) < 4:
                msg = ("%s 是技术问题（不是业务取舍），defer 必须用 note 写清你采用的"
                       "行业默认值；技术问题不能留给人" % cid)
                log.append(msg)
                errors.append(msg)
                continue
            trigger, err = validate_recheck(action.get("recheck"), draft)
            if err:
                trigger = {"kind": "field_present", "target": item["target"],
                           "field": "text"}
                log.append("%s 的复查条件不合规（%s），按「该处一被补写就复查」处理"
                           % (cid, err))
            question = _question_from_comment(draft, item, note)
            question["kind"] = kind
            question["recheck"] = trigger
            item["state"] = "deferred"
            item["close"] = {"action": "defer", "question": question["id"], "note": note,
                             "by": "pm", "at": _now(), "recheck": trigger}
            log.append("%s 转人工决策（%s，%s）" % (cid, question["id"], kind))
            continue
        if act != "accept":
            msg = "%s 用了未知动作 %s" % (cid, act or "（空）")
            log.append(msg)
            errors.append(msg)
            continue
        if level == "VETO":
            msg = "%s 是 VETO，只有人能处理" % cid
            log.append(msg)
            errors.append(msg)
            continue
        resolved = _s(action.get("resolved_how"), 400)
        if len(resolved) < 8:
            msg = "%s 的补丁被拒绝：没写 resolved_how（说清改在哪儿、为什么够了）" % cid
            log.append(msg)
            errors.append(msg)
            continue
        patch = action.get("patch")
        target = _s((patch or {}).get("target"), 40) if isinstance(patch, dict) else ""
        field = _s((patch or {}).get("field"), 20) if isinstance(patch, dict) else ""
        # 假修复的第一道防线：批注指的是哪一处，就必须改那一处
        if item.get("target", "").startswith("AC-") and target != item.get("target"):
            msg = "%s 指的是 %s，补丁却改 %s（必须改被批注的那一处）" % (
                cid, item.get("target"), target or "（空）")
            log.append(msg)
            errors.append(msg)
            continue
        if item.get("target", "").startswith("AC-") and field not in ("text", "measure", "probe"):
            msg = "%s 的验收条款只能靠改 text/measure/probe 解决，改 %s 不算修" % (
                cid, field or "（空）")
            log.append(msg)
            errors.append(msg)
            continue
        _kind, obj = _target_obj(draft, target)
        before = _s((obj or {}).get(field), 600) if isinstance(obj, dict) else ""
        error, touched = apply_patch(draft, patch)
        if error:
            msg = "%s 的补丁被拒绝：%s" % (cid, error)
            log.append(msg)
            errors.append(msg)
            continue
        after = _s((obj or {}).get(field), 600) if isinstance(obj, dict) else ""
        item["state"] = "closed"
        item["close"] = {"action": "patch", "patch": patch, "before": before,
                         "after": after, "resolved_how": resolved, "by": "pm",
                         "at": _now(),
                         "recheck": {"kind": "ac_text_changed", "target": touched,
                                     "hash": _hash8(_target_text(draft, touched))}}
        log.append("%s 已修：%s" % (cid, resolved[:60]))
    return log


def answer_decisions(draft, comments, answers, decisions, by="人工"):
    """人工回答决策卡：C:xx 关掉批注，Qx 移出待确认问题并记一条决策。"""
    by_comment = {c["id"]: c for c in comments or []}
    log = []
    for answer in answers or []:
        if not isinstance(answer, dict):
            continue
        key = _s(answer.get("id"), 40)
        if not key:
            continue
        choice = _s(answer.get("choice") or answer.get("note"), 500)
        note = _s(answer.get("note"), 300)
        if not choice and not note:
            log.append("%s 没给选择，跳过" % key)
            continue
        if key.startswith("C:"):
            item = by_comment.get(key[2:])
            if not item or item.get("state") not in OPEN_STATES:
                log.append("%s 不是未关闭批注，跳过" % key)
                continue
            item["state"] = "closed"
            item["stuck"] = False
            item["close"] = {"action": "human",
                             "note": (choice + ("｜" + note if note else ""))[:400],
                             "by": by, "at": _now()}
            decisions.append({"id": _next_id(decisions, "D"), "question_id": key,
                              "question": _s(item.get("defect"), 200),
                              "choice": choice[:300], "note": note,
                              "by": by, "at": _now()})
            log.append("%s 人工判定：%s" % (key, choice[:40]))
        else:
            question = next((q for q in draft.get("open_questions") or []
                             if q.get("id") == key), None)
            if not question:
                log.append("找不到待确认问题 %s，跳过" % key)
                continue
            draft["open_questions"] = [q for q in draft.get("open_questions") or []
                                       if q is not question]
            decisions.append({"id": _next_id(decisions, "D"), "question_id": key,
                              "question": _s(question.get("question"), 200),
                              "choice": choice[:300], "note": note,
                              "by": by, "at": _now()})
            log.append("%s 已回答：%s" % (key, choice[:40]))
    return log


def build_decision_card(draft, comments, gate, limit=8):
    """决策卡：未关闭的阻断批注 + 草案里的待确认问题，一题一条。

    卡片一次只铺前 limit 条（人能读完的量），其余用 overflow 计数提示；
    「接受剩余风险」可以把剩下的整批关掉，所以不会真卡死。
    """
    items = []
    pending = [item for item in comments or []
               if item.get("state") in OPEN_STATES
               and item.get("level") in ("VETO", "BLOCKING")]
    for item in pending[:limit]:
        detail = _s(item.get("defect") or item.get("missing"), 200)
        evidence = _s(item.get("evidence") or item.get("counterexample"), 200)
        options = []
        if item.get("fix"):
            options.append({"label": _s(item.get("fix"), 160),
                            "impact": "按批注建议改"})
        items.append({"id": "C:" + item["id"], "source": "comment",
                      "comment": item["id"], "level": item.get("level"),
                      "question": "%s（%s）：%s%s" % (item.get("target"),
                                                      item.get("level"), detail,
                                                      "｜证据：" + evidence if evidence else ""),
                      "options": options, "default": _s(item.get("fix"), 200)})
    questions = (draft or {}).get("open_questions") or []
    for question in questions:
        items.append({"id": question.get("id"), "source": "question",
                      "question": _s(question.get("question"), 300),
                      "options": question.get("options") or [],
                      "default": question.get("default") or "",
                      "kind": question.get("kind") or "decision"})
    return {"items": items,
            "overflow": {"comments": max(0, len(pending) - min(limit, len(pending))),
                         "questions": 0},
            "blockers": (gate or {}).get("blockers") or [],
            "counts": (gate or {}).get("counts") or {}}


def draft_brief(draft, with_ids=True):
    """草案压成提示词上下文：带 ID，够判断，不灌全文。"""
    if not draft:
        return "（草案还没有生成）"
    lines = ["名称：%s" % draft.get("name", ""),
             "摘要：%s" % draft.get("summary", "")]
    if draft.get("apis"):
        lines.append("\n接口约定：")
        for index, api in enumerate(draft.get("apis") or [], 1):
            lines.append("  - [API-%d] %s" % (index, api))
    for module in draft.get("modules") or []:
        lines.append("\n[%s] %s（%s）目标：%s" % (module.get("id"), module.get("name"),
                                                module.get("priority"),
                                                module.get("goal")))
        for ac in module.get("acceptance") or []:
            lines.append("  - [%s] %s" % (ac.get("id"), ac.get("text")))
            if ac.get("measure"):
                lines.append("    验证：%s" % ac.get("measure"))
            if ac.get("source"):
                lines.append("    来源：%s" % ac.get("source"))
    if draft.get("constraints"):
        lines.append("\n全局约束：")
        for item in draft["constraints"]:
            lines.append("  - [%s] %s｜验证：%s" % (item.get("id"), item.get("text"),
                                                   item.get("measure") or "（缺）"))
    if draft.get("out_of_scope"):
        lines.append("\n不做：" + "；".join(i.get("text", "") for i in draft["out_of_scope"]))
    if draft.get("open_questions"):
        lines.append("\n待确认：")
        for question in draft["open_questions"]:
            options = "；".join("%s（%s）" % (o.get("label"), o.get("impact"))
                               for o in question.get("options") or [])
            lines.append("  - [%s] %s%s" % (question.get("id"), question.get("question"),
                                            "｜可选项：" + options if options else ""))
    return "\n".join(lines)[:12000]


def comments_brief(comments):
    lines = []
    for item in comments or []:
        lines.append("[%s] %s target=%s 问题：%s%s%s" % (
            item.get("id"), item.get("level"), item.get("target"),
            _s(item.get("defect"), 160),
            "｜证据：" + _s(item.get("evidence") or item.get("counterexample"), 160)
            if (item.get("evidence") or item.get("counterexample")) else "",
            "｜缺：" + _s(item.get("missing"), 120) if item.get("missing") else ""))
    return "\n".join(lines)[:8000]


def human_notes_text(session):
    notes = [n for n in (session.get("human_notes") or []) if str(n).strip()]
    if not notes:
        return ""
    return "\n\n【人工要求，优先级最高】\n" + "\n".join("· " + str(n)[:300] for n in notes[-4:])


def render_requirements(draft, decisions, gate, version=1):
    """把草案渲染成规格（确定性，不再让模型重写一遍）。"""
    ac_total = len(_all_acceptance(draft))
    lines = ["# %s" % draft.get("name", ""), "",
             draft.get("summary", ""), "", "## 范围与不做的事", ""]
    if draft.get("out_of_scope"):
        lines += ["- 这次不做：%s" % item.get("text") for item in draft["out_of_scope"]]
    else:
        lines.append("- 这次不做：（草案未列出，视为只做下面模块里写到的事）")
    lines += ["", "## 模块与验收", ""]
    for module in draft.get("modules") or []:
        lines += ["### %s %s（%s）" % (module.get("id"), module.get("name"),
                                      module.get("priority")),
                  "", "目标：%s" % module.get("goal"), "",
                  "| 验收编号 | 验收条款 | 验证方式 | 探针 | 来源 |",
                  "| --- | --- | --- | --- | --- |"]
        for ac in module.get("acceptance") or []:
            lines.append("| %s | %s | %s | %s | %s |" % (
                ac.get("id"), ac.get("text"), ac.get("measure") or "（缺）",
                ("`%s`" % ac.get("probe")) if ac.get("probe") else "—",
                ac.get("source") or "—"))
        lines.append("")
    if draft.get("apis"):
        lines += ["## 接口约定", ""]
        for api in draft.get("apis") or []:
            lines.append("- %s" % api)
        lines.append("")
    if draft.get("constraints"):
        lines += ["## 全局约束", ""]
        for item in draft["constraints"]:
            lines.append("- %s：%s（验证：%s）" % (item.get("id"), item.get("text"),
                                                 item.get("measure") or "（缺）"))
        lines.append("")
    if decisions:
        lines += ["## 已确定的决策", ""]
        for item in decisions:
            lines.append("- %s → %s（%s，%s）" % (item.get("question"),
                                                 item.get("choice"),
                                                 item.get("by") or "人工",
                                                 item.get("at") or ""))
        lines.append("")
    lines += ["## 这份文档是怎么来的", "",
              "- 机器门禁：通过（无未关闭阻断批注；%d 条验收都有可执行验证方式；无待确认问题）"
              % ac_total,
              "- 机器门禁只保证「能实施、能验收」，不保证业务判断正确；"
              "业务正确性由上面「已确定的决策」和批注记录里的人签字负责。",
              "- 版本：v%d" % version, ""]
    body = "\n".join(lines)[:48000]

    modules = []
    for module in draft.get("modules") or []:
        acceptance = []
        for ac in module.get("acceptance") or []:
            text = ac.get("text") or ""
            measure = ac.get("measure") or ""
            acceptance.append(("%s；验证：%s" % (text, measure)) if measure else text)
        modules.append({"id": module.get("id"), "name": (module.get("name") or "")[:60],
                        "goal": (module.get("goal") or "")[:200],
                        "priority": module.get("priority") or "P1",
                        "acceptance": acceptance[:10], "deps": []})
    constraints = []
    for item in draft.get("constraints") or []:
        text = item.get("text") or ""
        measure = item.get("measure") or ""
        constraints.append(("%s（验证：%s）" % (text, measure)) if measure else text)
    document = {"name": draft.get("name"), "summary": draft.get("summary")[:200],
                "body": body, "modules": modules, "constraints": constraints[:20],
                "open_questions": []}
    document["requirements"] = {
        "status": "frozen", "version": version, "gate": "machine_precheck",
        "frozen_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "frozen_by": "AI 讨论 + 人工决策",
        "decisions": [{k: v for k, v in item.items() if k in
                       ("id", "question", "choice", "by", "at", "note")}
                      for item in decisions or []],
        "acceptance_total": ac_total,
        "gate_counts": (gate or {}).get("counts") or {},
        "draft": draft,
    }
    return document


def _is_simple_draft(draft):
    """单模块、也不含接口/状态机/并发/迁移/鉴权/同步/离线关键词 → 只跑 tester 专项。

    只看要做的部分（模块与约束）；out_of_scope 里提到「不做多机同步」不该算复杂。
    """
    modules = (draft or {}).get("modules") or []
    if len(modules) != 1:
        return False
    chunks = []
    for module in modules:
        chunks += [module.get("name") or "", module.get("goal") or ""]
        for ac in module.get("acceptance") or []:
            chunks += [ac.get("text") or "", ac.get("measure") or ""]
    for item in (draft or {}).get("constraints") or []:
        chunks += [item.get("text") or "", item.get("measure") or ""]
    text = "\n".join(chunks)
    keys = ("接口", "状态机", "并发", "迁移", "鉴权", "权限", "同步", "离线",
            "多端", "兼容", "队列", "缓存", "事务", "回调", "定时")
    return not any(key in text for key in keys)


def _format_comments_note(role_label, fresh):
    if not fresh:
        return "%s 没有意见（NO_REPLY）" % role_label
    top = sorted(fresh, key=lambda x: -LEVEL_RANK.get(x.get("level"), 0))[:3]
    summary = "；".join("%s %s" % (c.get("level"), _s(c.get("defect"), 60)) for c in top)
    return "%s 提了 %d 条批注：%s" % (role_label, len(fresh), summary)


def _dump_truncated(session, raw):
    """把被截断的原文留一份到 data/plan_errors/，方便事后看模型写到了哪一步。"""
    try:
        folder = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "plan_errors")
        os.makedirs(folder, exist_ok=True)
        name = "%s-%s.txt" % (session.get("id") or "session", int(time.time()))
        path = os.path.join(folder, name)
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(raw or "")
        return path
    except Exception:
        return ""


def _str_list(value, limit=8, each=200):
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, list):
        return []
    out = []
    for item in value:
        s = str(item).strip()
        if s:
            out.append(s[:each])
        if len(out) >= limit:
            break
    return out


def _safe_files(value):
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, list):
        return []
    out = []
    for item in value:
        s = str(item).strip().replace("\\", "/")
        if not s or s.startswith("/") or ".." in s.split("/") or re.match(r"^[A-Za-z]:", s):
            continue
        out.append(s[:120])
        if len(out) >= 6:
            break
    return out


PART_IDS = ("skeleton", "data", "api", "feature", "test", "review",
            "integrate", "delivery")
PART_ALIAS = {"骨架": "skeleton", "基础设施": "skeleton", "设计": "skeleton",
              "数据": "data", "数据模型": "data", "迁移": "data",
              "接口": "api", "接口实现": "api", "api": "api",
              "功能": "feature", "功能实现": "feature", "编码": "feature",
              "测试": "test", "验证": "test",
              "评审": "review", "代码评审": "review",
              "集成": "integrate", "联调": "integrate", "集成验收": "integrate",
              "交付": "delivery", "文档": "delivery"}


def _norm_part(value, phase, kind, title):
    """任务分组：模型写的 part 优先，其次按阶段/标题细化。"""
    raw_part = str(value or "").strip().lower()
    if raw_part in PART_IDS:
        return raw_part
    if raw_part in PART_ALIAS:
        return PART_ALIAS[raw_part]
    text = title or ""
    if "数据模型" in text or "迁移" in text:
        return "data"
    if "接口" in text:
        return "api"
    return {"设计": "skeleton", "测试": "test", "评审": "review",
            "交付": "delivery"}.get(phase, "feature")


def _norm_phase(value, role_hint, title):
    text = "%s %s" % (value or "", title or "")
    for phase in PHASES:
        if phase in text:
            return phase
    if role_hint in ("测试", "tester"):
        return "测试"
    if role_hint in ("评审", "reviewer"):
        return "评审"
    if "交付" in (title or "") or "上线" in (title or ""):
        return "交付"
    if "设计" in (title or "") or "方案" in (title or ""):
        return "设计"
    return "编码"


def _norm_steps(value, title):
    steps = []
    if isinstance(value, list):
        for i, item in enumerate(value, 1):
            if isinstance(item, dict):
                t = str(item.get("title") or item.get("name") or "").strip()
                how = str(item.get("how") or item.get("detail") or "").strip()
                if t or how:
                    steps.append({"title": (t or ("步骤%d" % i))[:60], "how": how[:200]})
            else:
                s = str(item).strip()
                if s:
                    steps.append({"title": s[:60], "how": ""})
    elif isinstance(value, str) and value.strip():
        steps.append({"title": value.strip()[:60], "how": ""})
    return steps[:4]


def normalize_tasks(raw, spec, template="default"):
    """把模型给的任务清单修成系统能用的形状。

    返回 (tasks, fixes)：`tasks` 为空表示模型没给出可用结果，调用方应回退到规则分解。
    `fixes` 是给人看的修正记录（补了什么字段、丢了哪条坏依赖、断了哪个环）。
    """
    items = raw.get("tasks") if isinstance(raw, dict) else raw
    if not isinstance(items, list):
        return [], ["模型没有返回 tasks 数组"]
    fixes = []
    picked = []
    for item in items[:40]:
        if not isinstance(item, dict):
            continue
        title = str(item.get("title") or item.get("name") or "").strip()
        if not title:
            fixes.append("丢弃 1 条没有标题的任务")
            continue
        picked.append((str(item.get("id") or item.get("key") or "T%d" % (len(picked) + 1)).strip(),
                       title, item))
    if not picked:
        return [], fixes or ["模型返回的任务清单为空"]

    # 第一遍：编号 + 角色/阶段/字段归一
    idmap, tasks = {}, []
    for idx, (key, title, item) in enumerate(picked, 1):
        tid = "T%d" % idx
        idmap[key] = tid
        role_raw = str(item.get("role") or item.get("owner") or "").strip()
        role = ROLE_ALIAS.get(role_raw.lower(), ROLE_ALIAS.get(role_raw, ""))
        phase = _norm_phase(item.get("phase"), role_raw, title)
        if not role:
            role = {"设计": "架构师", "测试": "测试", "评审": "评审",
                    "交付": "产品经理"}.get(phase, "后端")
            fixes.append("%s 未写角色，按「%s」阶段定为 %s" % (tid, phase, role))
        if role not in TASK_ROLES:
            role = "后端"
        kind = KIND_OF.get(phase, "implementation")
        priority = str(item.get("priority") or "P1").upper()
        if priority not in PRIORITIES:
            priority = "P1"
        try:
            estimate = max(1, min(20, int(item.get("estimate") or 2)))
        except Exception:
            estimate = 2
        what = str(item.get("what") or "").strip()
        how = str(item.get("how") or "").strip()
        acceptance = _str_list(item.get("acceptance"), limit=8)
        if not what:
            what = title + ("（验收：%s）" % "；".join(acceptance[:2]) if acceptance else "")
            fixes.append("%s 补了「做什么」" % tid)
        if not how:
            files_hint = "、".join(_safe_files(item.get("files"))[:2])
            how = "按规格实现%s；完成后自测并补充测试" % (
                ("，落在 " + files_hint) if files_hint else "")
            fixes.append("%s 补了「怎么做」" % tid)
        steps = _norm_steps(item.get("steps"), title)
        if not steps:
            steps = [{"title": "实现", "how": how[:120]},
                     {"title": "自测", "how": "运行测试命令，确认全部通过"}]
            fixes.append("%s 补了子步骤" % tid)
        deps_raw = item.get("depends_on") or item.get("deps") or []
        tasks.append({
            "id": tid, "title": title[:80], "phase": phase, "phase_id": phase,
            "role": role, "agent": ROLE_TO_AGENT.get(role, "coder"),
            "kind": kind, "out_schema": SCHEMA_OF.get(kind, "code-result-v1"),
            "priority": priority, "estimate": estimate,
            "what": what[:300], "how": how[:300],
            "files": _safe_files(item.get("files")),
            "steps": steps, "acceptance": acceptance or ["按规格完成「%s」" % title[:40]],
            "module": item.get("module") or "",
            "part": _norm_part(item.get("part"), phase, kind, title),
            "ai": str(item.get("ai") or "").strip()[:40],
            "_deps_raw": deps_raw if isinstance(deps_raw, list) else [],
            "source": "ai-discussion",
        })

    # 第二遍：依赖重映射 + 去自环 + 去环
    for t in tasks:
        deps = []
        for d in t.pop("_deps_raw")[:6]:
            key = str(d).strip()
            mapped = idmap.get(key) or (key if key in {x["id"] for x in tasks} else None)
            if mapped and mapped != t["id"] and mapped not in deps:
                deps.append(mapped)
            elif mapped == t["id"]:
                fixes.append("%s 依赖了自己，已丢弃" % t["id"])
            elif mapped is None:
                fixes.append("%s 的依赖「%s」不存在，已丢弃" % (t["id"], key))
        t["depends_on"] = deps

    # 断环：按编号顺序，若加入边会回到自己就丢掉这条边
    order = {t["id"]: i for i, t in enumerate(tasks)}
    for t in tasks:
        keep = []
        for d in t["depends_on"]:
            if order.get(d, 99) < order.get(t["id"], 99):
                keep.append(d)
            else:
                fixes.append("%s→%s 会造成循环依赖，已断开" % (d, t["id"]))
        t["depends_on"] = keep

    if not any(t["kind"] == "implementation" for t in tasks):
        fixes.append("模型没给编码任务，已按规格补占位任务")
        tasks.append({
            "id": "T%d" % (len(tasks) + 1), "title": "按规格完成功能实现",
            "phase": "编码", "phase_id": "编码", "role": "后端", "agent": "coder",
            "kind": "implementation", "out_schema": "code-result-v1",
            "priority": "P0", "estimate": 5,
            "what": "实现规格中各模块的功能", "how": "按模块拆分文件实现，写完自测",
            "files": [], "steps": [{"title": "实现", "how": "按模块写代码"},
                                   {"title": "自测", "how": "运行测试"}],
            "acceptance": ["规格中的验收条款全部满足"], "module": "",
            "depends_on": [], "source": "ai-discussion",
        })
    if not any(t["kind"] in ("verification", "review") for t in tasks):
        fixes.append("模型没给测试/评审任务，已补")
        tasks.append({
            "id": "T%d" % (len(tasks) + 1), "title": "测试与评审",
            "phase": "测试", "phase_id": "测试", "role": "测试", "agent": "tester",
            "kind": "verification", "out_schema": "test-v1",
            "priority": "P0", "estimate": 2,
            "what": "对实现跑测试并评审", "how": "运行测试命令，检查验收条款",
            "files": [], "steps": [{"title": "跑测试", "how": "执行测试命令"}],
            "acceptance": ["测试全部通过"], "module": "",
            "depends_on": [t["id"] for t in tasks if t["kind"] == "implementation"][:3],
            "source": "ai-discussion",
        })
    return tasks, fixes


class PlanManager:
    """讨论会话管理：一个会话一个线程，前端轮询进度。

    没有引入队列/WebSocket：讨论是一次性、时长以分钟计的任务，轮询 700ms 足够，
    而且不会影响现有运行事件通道（SSE 只服务运行状态，不该被规划流量污染）。
    """

    def __init__(self, client, settings, emitter=None):
        self.client = client
        self.settings = settings
        self.emitter = emitter or (lambda *a, **k: None)
        self.sessions = {}
        self.lock = __import__("threading").RLock()

    # ------------------------------------------------------------------ 会话
    def start(self, spec, template="default", options=None):
        options = options or {}
        sid = "PL-%d" % int(time.time() * 1000)
        session = {
            "id": sid, "spec_id": spec.get("id"), "spec_name": spec.get("name"),
            "template": template, "mode": options.get("mode") or "workflow",
            "max_rounds": normalize_discussion_rounds(
                options.get("max_rounds", DEFAULT_DISCUSSION_ROUNDS)),
            "status": "running", "stage": "准备",
            "started_at": time.time(), "minutes": [], "tasks": [], "trace": [],
            "requirements": None, "requirements_meta": None,
            # 需求 v2：结构化草案 / 批注 / 人工决策 / 门禁 / 决策卡
            "draft": None, "comments": [], "decisions": [], "gate": None,
            "decision_card": None, "human_notes": [], "requirements_version": 1,
            "fixes": [], "error": None, "fallback": False, "usage": {},
            "spec_revision": spec.get("revision"),
            # 群聊状态：表决 / 人工指令 / 未决异议 / 主持人日志 / 共识
            "votes": [], "humans": [], "objections": [], "manager_log": [],
            "consensus": {"status": "none", "unresolved": [], "agree": [],
                          "revise": [], "block": []},
            "round": 1, "human_decision": None,
            # 每个讨论角色可以用不同的 AI：{"pm": "ai-1", ...}
            "role_ais": resolve_discussion_role_ais(
                self.settings, options.get("role_ais")),
            "_spec": spec, "_lock": self.lock,
            "_alive": (lambda: self._alive(session)),
        }
        with self.lock:
            self.sessions[sid] = session
        t = __import__("threading").Thread(target=self._run, args=(session, spec),
                                           name="plan-%s" % sid, daemon=True)
        t.start()
        return session

    def get(self, sid):
        with self.lock:
            s = self.sessions.get(sid)
            if not s:
                return None
            # 内部字段（锁、存活判断、原始规格）不对外，也不能被 JSON 序列化
            safe = {k: v for k, v in s.items() if not k.startswith("_")}
            return json.loads(json.dumps(safe, default=str))

    def cancel(self, sid):
        with self.lock:
            s = self.sessions.get(sid)
            if not s:
                return False
            s["cancelled"] = True
            if s["status"] == "running":
                s["status"] = "cancelled"
                s["stage"] = "已取消"
            return True

    def _max_tokens(self, default):
        # SettingsStore 用 dict 存配置，这里给个带兜底的读取
        try:
            return int(self.settings.data.get("max_tokens") or default)
        except Exception:
            return default

    def _alive(self, session):
        return not session.get("cancelled")

    def _push(self, session, item):
        with self.lock:
            session["minutes"].append(item)

    # ------------------------------------------------------------------ 群聊
    def _say(self, session, spec, role, round_no, reason, extra=""):
        """一个成员发言：看到全部纪要 + 人工指令，输出结论 + 要点 + 立场。"""
        label = ROLE_BY_KEY[role]["label"]
        brief = _role_brief(role)
        # 只有"这次发言真的看过"的人工指令才算被回应：
        # 取快照，避免发言途中新插入的指令被这条（其实没看到的）发言标成已回应
        humans = [h for h in session.get("humans", []) if not h.get("addressed")]
        human_note = ""
        if humans:
            human_note = ("\n\n【人工指令，必须优先回应】\n%s\n"
                          "请直接在发言里说明：这条要求你怎么落实、和原方案哪里不同。"
                          % "\n".join("· " + h["text"][:200] for h in humans[-2:]))
        near = session["minutes"][-8:]
        transcript = "\n".join("%s%s：%s" % (
            "【人工】" if m.get("kind") == "human" else "", m["label"],
            m["content"][:220]) for m in near) or "（你是第一个发言）"
        purpose = ("本场目标是讨论用户构想并完善成可执行、可验收的需求规格；"
                   "请指出缺失信息，提出必要澄清，不要提前输出任务清单或代码。\n"
                   if session.get("mode") == "requirements" else "")
        messages = [
            {"role": "system", "content":
             "你正在参加一场多智能体评审会（群聊）。%s\n"
             "%s"
             "规则：只讲你负责的那一段，中文，不超过 160 字；先给一句结论，"
             "再用 2-3 条「- 」开头的要点；不要重复别人说过的；不要输出 JSON。"
             % (brief, purpose)},
            {"role": "user", "content":
             "%s\n\n群聊纪要（最近 8 条）：\n%s%s\n\n"
             "主持人请你发言（第 %d 轮，原因：%s）。%s"
             % (_ctx_brief(spec, session["template"]), transcript, human_note,
                round_no, reason, extra)},
        ]
        ai_id = _ai_of(session, role)
        reply = self.client.chat(messages, temperature=0.4,
                                 max_tokens=min(900, self._max_tokens(900)),
                                 ai_id=ai_id or None)
        speech = _parse_speech(reply.get("content") or "")
        _bump(session, reply.get("usage"))
        item = {"role": role, "label": label, "round": round_no,
                "content": speech["content"], "points": speech["points"],
                "at": _now(), "why": reason,
                "ai": ai_id, "ai_label": _ai_label(self.settings, ai_id)}
        self._push(session, item)
        with self.lock:
            session["manager_log"].append({"round": round_no, "role": role,
                                           "label": label, "why": reason,
                                           "at": item["at"]})
            for h in humans:
                if (h.get("to") or "") in ("", role):
                    h["addressed"] = True
            for o in session["objections"]:
                if not o.get("answered") and o.get("owner") == role:
                    o["answered"] = True
        return item

    def say(self, sid, text, to=""):
        """人插话：讨论中排队（主持人下一位就回应）；已结束则续议。"""
        import threading
        text = (text or "").strip()
        if not text:
            return {"ok": False, "message": "内容为空"}
        with self.lock:
            s = self.sessions.get(sid)
            if not s:
                return {"ok": False, "message": "讨论会话不存在"}
            entry = {"text": text[:500], "to": to or "", "at": _now(),
                     "addressed": False}
            s["humans"].append(entry)
            s["minutes"].append({"role": "human", "label": "人工", "round": s.get("round", 1),
                                 "content": text[:500], "points": [], "at": entry["at"],
                                 "kind": "human"})
            running = s["status"] == "running"
            is_requirements = s.get("mode") == "requirements"
            if not running:
                s.setdefault("_alive", lambda: True)
                s["status"] = "running"
                s["stage"] = ("人工介入 · 按你的要求收口" if is_requirements
                              else "人工介入 · 重新讨论")
                s["error"] = None
            if is_requirements:
                # 需求 v2 没有“群聊”，人的话就是最高优先级的收口要求
                s.setdefault("human_notes", []).append(text[:500])
        if not running and is_requirements:
            t = threading.Thread(target=self._resume_requirements, args=(s,),
                                 name="plan-req-resume-%s" % sid, daemon=True)
            t.start()
            return {"ok": True, "session_id": sid, "running": True,
                    "message": "收到，已按你的要求重新收口并重跑门禁"}
        if not running:
            t = threading.Thread(target=self._resume, args=(s, s.get("_spec")),
                                 name="plan-resume-%s" % sid, daemon=True)
            t.start()
        return {"ok": True, "session_id": sid, "running": True,
                "message": "已加入讨论，主持人会在下一位让对口的角色回应" if running
                           else "已重新开始讨论"}

    def decide(self, sid, action="accept", note="", answers=None):
        """共识没达成时由人拍板：accept=采纳当前产物；resume=继续讨论。

        需求 v2 多一个入口：answers 回答决策卡，答完立刻重跑门禁。
        """
        with self.lock:
            s = self.sessions.get(sid)
        if not s:
            return {"ok": False, "message": "讨论会话不存在"}
        if s.get("mode") == "requirements" and s.get("draft"):
            # 老会话（升级前启动、只有 consensus 没有 draft）继续走下面的旧路径
            if answers:
                return self.decide_answers(sid, answers, note)
            if action == "accept":
                gate = requirements_gate(s.get("draft") or {},
                                         s.get("comments") or [],
                                         s.get("decisions") or [])
                if not gate.get("ok"):
                    return {"ok": False,
                            "message": "门禁还没过，不能采纳：%s"
                                       % "；".join(b["detail"] for b in
                                                   (gate.get("blockers") or [])[:3])}
                result = self.decide_answers(sid, [], note)
                if not result.get("ok"):
                    return result
                with self.lock:
                    cur = self.sessions.get(sid) or {}
                    problems = list(cur.get("contract_problems") or [])
                    frozen = cur.get("status") == "done" and not problems
                if frozen:
                    return {"ok": True,
                            "message": "门禁与契约校验通过，需求文档可冻结",
                            "session": result.get("session")}
                return {"ok": True,
                        "message": "已采纳当前需求草案，但契约校验未通过"
                                   "（%d 个冲突），需继续修订"
                                   % len(problems),
                        "errors": problems,
                        "session": result.get("session")}
            if action == "resume":
                return self.say(sid, note or "把未关闭的批注处理掉")
            return {"ok": False, "message": "需求讨论只支持 accept / resume / answers"}
        with self.lock:
            s = self.sessions.get(sid)
            if not s:
                return {"ok": False, "message": "讨论会话不存在"}
            if action == "accept":
                s["human_decision"] = {"action": "accept", "note": note[:200],
                                      "at": _now()}
                s["consensus"]["status"] = "adopted"
                s["stage"] = ("人工拍板 · 采纳当前需求草案"
                              if s.get("mode") == "requirements"
                              else "人工拍板 · 按当前清单生成")
                message = ("已采纳当前需求草案" if s.get("mode") == "requirements"
                           else "已采纳当前清单")
                return {"ok": True, "message": message}
        if action == "resume":
            return self.say(sid, note or "继续讨论未解决的分歧，给出可执行的结论")
        return {"ok": False, "message": "未知操作"}

    # ------------------------------------------------------ 需求 v2（草稿收敛）
    def _note(self, session, role, text, points=None):
        label = ROLE_BY_KEY.get(role, {}).get("label") or role
        self._push(session, {"role": role, "label": label, "kind": "note",
                             "round": session.get("round") or 1,
                             "content": text, "points": points or [],
                             "at": _now()})

    def _pending_blocking(self, session):
        with self.lock:
            return [c for c in session.get("comments") or []
                    if c.get("state") in OPEN_STATES
                    and c.get("level") in ("VETO", "BLOCKING")]

    def _requirements_flow(self, session, idea):
        """草案 → 批注 → 收口 → 复核（只验不改）→ 冷读审计 → 门禁 → 冻结/等人决策。

        收口的三条硬规矩：
        ① 每条批注只能走「改好（带复查条件）／转人工（带默认值）／驳回」；
        ② 第 2 轮是**验证轮**，原批注人只回答改没改到点上，不许提新问题；
        ③ 每轮收口后未关闭数必须下降，否则判这轮无效并直接停机（不空转烧 token）。
        """
        with self.lock:
            session["stage"] = "起草 · 产品经理出结构化草案"
        draft = self._draft(session, idea)
        if draft is None:
            return
        with self.lock:
            session["draft"] = draft
            session["comments"] = []
            session["decisions"] = []
            session["round"] = 1
            session["stop_reason"] = ""
            session["no_progress"] = 0
        self._note(session, "pm", "草案 v1：%d 个模块 / %d 条验收 / %d 个待确认问题"
                   % (len(draft["modules"]), len(_all_acceptance(draft)),
                      len(draft["open_questions"])))
        simple = _is_simple_draft(draft)
        roles = ("tester",) if simple else ANNOTATE_ROLES
        if simple:
            self._note(session, "pm", "只有 1 个模块、没有接口/并发/迁移类内容："
                                      "只跑测试的验收可执行性专项检查，省掉另外三路批注")
        with self.lock:
            session["stage"] = "第 1 轮 · %d 路批注" % len(roles)
        self._annotate(session, draft, 1, roles)
        if not self._alive(session):
            return
        with self.lock:
            session["stage"] = "第 1 轮 · 产品经理按批注收口"
        self._close_round(session, draft, "第 1 轮")
        # 验证轮：只核对「说改好了」是否真改到点上，不许长出新问题
        if not simple and self._alive(session) and self._pending_blocking(session) \
                and not session.get("stop_reason"):
            with self.lock:
                session["round"] = 2
                session["stage"] = "第 2 轮 · 原批注人逐条核对"
            confirmed, reopened = self._verify(session, draft)
            if reopened and self._alive(session):
                with self.lock:
                    session["stage"] = "第 2 轮 · 复核未通过的再收口一次"
                self._close_round(session, draft, "复核后")
            elif confirmed:
                self._note(session, "pm", "第 2 轮：%d 条已确认改到点上" % confirmed)
        if not self._alive(session):
            return
        with self.lock:
            session["stage"] = "冷读 · 没参加过讨论的验收执行者"
        added = self._cold_read(session, draft)
        if added and self._alive(session):
            with self.lock:
                session["stage"] = "冷读后收口"
            self._close_round(session, draft, "冷读后")
        if not self._alive(session):
            return
        self._gate_repair(session, draft)
        if not self._alive(session):
            return
        self._settle(session, requirements_gate(
            draft, session.get("comments") or [],
            session.get("decisions") or []))

    def _draft(self, session, idea):
        user = ("【用户构想】\n%s\n\n【流程模板】%s\n%s\n\n请写出结构化草案（只输出 JSON）。"
                % ((idea or {}).get("body") or "", session.get("template") or "default",
                   human_notes_text(session)))
        budget = max(4096, int(self._max_tokens(4096)))
        ai_id = _summary_ai(session)
        errors = []
        for attempt in range(3):
            if not self._alive(session):
                return None
            try:
                raw = _chat_json(self.client, session, DRAFT_SYSTEM, user,
                                 max_tokens=budget, temperature=0.2 if attempt == 0 else 0.1,
                                 ai_id=ai_id)
                draft, errors = normalize_draft(raw)
            except Exception as exc:
                raw, draft, errors = None, None, [str(exc)]
            if draft:
                return draft
            budget = min(32000, budget * 2)
            user += ("\n\n上一次草案不合格：%s。请修正后重新输出完整草案（只输出 JSON）。"
                     % "；".join(errors or ["输出不是合法 JSON"]))
        raise ValueError("模型没有产出合格的草案：%s" % "；".join(errors or ["格式错误"]))

    def _comment_id(self, session):
        """批注编号单调递增，避免并发/跳号后出现两条 C21。"""
        with self.lock:
            seq = int(session.get("comment_seq") or 0)
            if not seq:
                for item in session.get("comments") or []:
                    try:
                        seq = max(seq, int(str(item.get("id") or "")[1:] or 0))
                    except (TypeError, ValueError):
                        continue
            seq += 1
            session["comment_seq"] = seq
            return "C%d" % seq

    def _annotate(self, session, draft, round_no, roles, open_only=False):
        base = draft_brief(draft) + human_notes_text(session)
        if open_only:
            with self.lock:
                pending = [c for c in session["comments"]
                           if c.get("state") in OPEN_STATES
                           and c.get("level") in ("VETO", "BLOCKING")]
            tail = ("\n\n【第 2 轮】下面这些批注上一轮没被关掉，请确认是否仍然成立；"
                    "已经不成立就不要再提：\n%s" % comments_brief(pending))
        else:
            tail = "\n\n只针对上面的草案提批注；没意见就输出 {\"comments\":[]}。"

        def ask(role):
            system = ANNOTATE_SYSTEM % ANNOTATE_LENS.get(role, "")
            try:
                raw = _chat_json(self.client, session, system, base + tail,
                                 max_tokens=1800, temperature=0.2,
                                 ai_id=_ai_of(session, role) or None, thinking=False)
                return role, raw, ""
            except Exception as exc:
                return role, None, str(exc)

        try:
            from concurrent.futures import ThreadPoolExecutor
            with ThreadPoolExecutor(max_workers=max(1, len(roles))) as pool:
                results = list(pool.map(ask, roles))
        except Exception:
            results = [ask(role) for role in roles]

        # 第 2 轮只审「上一轮没被关掉」的批注：新 target 的一律降级成参考意见，
        # 否则每轮都能长出新阻断项，讨论永远收不了口。
        open_targets = set()
        if open_only:
            with self.lock:
                open_targets = {c.get("target") for c in session["comments"]
                                if c.get("state") in OPEN_STATES
                                and c.get("level") in ("VETO", "BLOCKING")}
        fresh_all = []
        vetos_used = 0
        for role, raw, error in results:
            label = ROLE_BY_KEY.get(role, {}).get("label") or role
            if error:
                self._note(session, role, "%s 批注失败（本轮少一路意见）：%s"
                           % (label, error[:160]))
                continue
            if isinstance(raw, dict):
                items = raw.get("comments")
                if items is None:
                    self._note(session, role, "%s 的回复缺 comments 字段，按没意见处理" % label)
                    items = []
            else:
                # 解析失败 ≠ 没意见：必须区分，否则静默失败会被当成全员认可
                self._note(session, role, "%s 的批注没能解析成 JSON（本轮少一路意见）" % label)
                continue
            cleaned = []
            for item in items or []:
                comment, _why = _clean_comment(item, draft, role, round_no,
                                               self._comment_id(session))
                if not comment:
                    continue
                if open_only and comment.get("target") not in open_targets:
                    comment["level"] = "ADVISORY"
                if comment["level"] == "VETO":
                    if vetos_used >= 2:
                        comment["level"] = "BLOCKING"
                    else:
                        vetos_used += 1
                cleaned.append(comment)
            cleaned.sort(key=lambda x: -LEVEL_RANK.get(x.get("level"), 0))
            cleaned = cleaned[:MAX_COMMENTS_PER_ROUND]
            fresh_all.extend(cleaned)
            self._note(session, role, _format_comments_note(label, cleaned))
        if fresh_all:
            _add_comments(session, fresh_all)

    def _verify(self, session, draft):
        """验证轮：原批注人只核对「我提的那条改没改到点上」，不许提新问题。

        返回 (confirmed, reopened)。没有原文引用的 true 一律按假修复处理。
        """
        with self.lock:
            mine = [c for c in session.get("comments") or []
                    if c.get("state") == "closed"
                    and (c.get("close") or {}).get("action") == "patch"
                    and not c.get("verified")
                    and c.get("role") in ANNOTATE_ROLES]
        if not mine:
            self._note(session, "pm", "验证轮：没有需要复核的已修批注")
            return 0, 0
        by_role = {}
        for item in mine:
            by_role.setdefault(item.get("role"), []).append(item)

        def ask(role, items):
            lines = []
            for item in items:
                close = item.get("close") or {}
                patch = close.get("patch") or {}
                lines.append("[%s] 我提的问题：%s\n  我建议的改法：%s\n  被改的字段：%s\n"
                             "  改动前：%s\n  改动后：%s\n  产品经理解释：%s" % (
                                 item["id"], _s(item.get("defect"), 200),
                                 _s(item.get("fix"), 160) or "（没给）",
                                 patch.get("field") or "（未知）",
                                 _s(close.get("before"), 300) or "（空）",
                                 _s(close.get("after"), 300) or "（空）",
                                 _s(close.get("resolved_how"), 200)))
            user = ("【需求草案（当前版本，用于核对原文）】\n%s\n\n【我要核对的批注】\n%s"
                    % (draft_brief(draft), "\n\n".join(lines)))
            try:
                raw = _chat_json(self.client, session, VERIFY_SYSTEM, user,
                                 max_tokens=1200, temperature=0.0,
                                 ai_id=_ai_of(session, role) or None, thinking=False)
                return role, raw, ""
            except Exception as exc:
                return role, None, str(exc)

        try:
            from concurrent.futures import ThreadPoolExecutor
            with ThreadPoolExecutor(max_workers=max(1, len(by_role))) as pool:
                results = list(pool.map(lambda key: ask(key, by_role[key]), list(by_role)))
        except Exception:
            results = [ask(key, by_role[key]) for key in by_role]

        confirmed = 0
        reopened = 0
        for role, raw, error in results:
            role_label = ROLE_BY_KEY.get(role, {}).get("label") or role
            if error:
                self._note(session, role, "%s 的复核没跑起来（那几条按未验证处理）：%s"
                           % (role_label, error[:140]))
                continue
            verdicts = (raw or {}).get("verdicts") if isinstance(raw, dict) else None
            if not isinstance(verdicts, list):
                self._note(session, role, "%s 的复核没给出 verdicts（那几条按未验证处理）"
                           % role_label)
                continue
            by_id = {c["id"]: c for c in by_role[role]}
            points = []
            for verdict in verdicts:
                if not isinstance(verdict, dict):
                    continue
                item = by_id.get(_s(verdict.get("id"), 20))
                if not item:
                    continue
                close = item.get("close") or {}
                patch = close.get("patch") or {}
                quote = _s(verdict.get("quote"), 200)
                text = _target_text(draft, patch.get("target") or item.get("target"))
                ok = (verdict.get("resolved") is True and len(quote) >= 4
                      and quote in text)
                if ok:
                    item["verified"] = role
                    item["verified_quote"] = quote
                    item["state"] = "closed"
                    confirmed += 1
                    points.append("· %s 已确认改到点上" % item["id"])
                    continue
                # 假修复：说改好了，但改动没落到这一处，或引不到现存原文
                item["fake_fix"] = int(item.get("fake_fix") or 0) + 1
                item["state"] = "open"
                item["close"] = None
                if item["fake_fix"] >= MAX_FAKE_FIX:
                    item["stuck"] = True
                reason = _s(verdict.get("why"), 160)
                if not reason:
                    reason = ("引用的原文在草案里找不到" if verdict.get("resolved") is True
                              else "改动没落到我指的那一处")
                item["defect"] = ("复核未通过：%s" % reason)[:300]
                reopened += 1
                points.append("· %s 未通过：%s" % (item["id"], reason[:80]))
            self._note(session, role, "%s 复核：确认 %d 条 / 打回 %d 条"
                       % (role_label, len(verdicts) - reopened, reopened), points=points)
        return confirmed, reopened

    def _close_round(self, session, draft, label="收口"):
        """收口一轮：合规打回一次 + 单调性检查（未关闭数不降就停机）。"""
        before = len(self._pending_blocking(session))
        result = self._close(session, draft, label=label)
        after = len(self._pending_blocking(session))
        if before and after >= before:
            with self.lock:
                session["no_progress"] = int(session.get("no_progress") or 0) + 1
                no_progress = session["no_progress"]
                if no_progress > MAX_NO_PROGRESS:
                    session["stop_reason"] = (
                        "%s：处理了 %d 条动作，未关闭阻断从 %d 变成 %d（没有下降），"
                        "判定这轮无效，不再重试，直接交给人工"
                        % (label, result.get("actions", 0), before, after))
                    session["stage"] = "收口无进展 · 转人工"
            if session.get("stop_reason"):
                self._note(session, "pm", session["stop_reason"])
        return after

    def _gate_repair(self, session, draft):
        """门禁说「这条验收验不了」时，让 PM 针对这几条再补一次可执行的验证方式。

        这是收口之后的最后一道自愈：否则文档永远差这一口气，人只能去手改。
        最多两遍，两遍都不行就带着门禁结论交给人工。
        """
        for attempt in (1, 2):
            if not self._alive(session):
                return
            gate = requirements_gate(draft, session.get("comments") or [],
                                     session.get("decisions") or [])
            bad = [b for b in gate.get("blockers") or [] if b.get("rule") == "measure"]
            if not bad:
                return
            ids = [self._comment_id(session) for _ in bad]
            with self.lock:
                for cid, blocker in zip(ids, bad):
                    session["comments"].append({
                        "id": cid,
                        "target": blocker.get("target"),
                        "level": "BLOCKING",
                        "role": "gate",
                        "round": session.get("round") or 1,
                        "defect": _s(blocker.get("detail"), 200),
                        "evidence": "机器门禁试跑：这条验收没法直接判过不过",
                        "missing": "能直接执行的验证方式",
                        "fix": "把 measure 写成一条能跑的命令，或补一条 probe（退出码即判据）",
                        "state": "open",
                        "at": _now(),
                    })
            self._note(session, "pm", "门禁：%d 条验收没法直接跑，让产品经理补可执行的验证方式（第 %d 次）"
                       % (len(bad), attempt),
                       points=["· %s %s" % (b.get("target"), _s(b.get("detail"), 110))
                               for b in bad[:5]])
            with self.lock:
                session["stage"] = "门禁修复 · 把验不了的验收改成能直接跑"
            self._close_round(session, draft, "门禁修复" if attempt == 1 else "门禁修复（第二次）")
            if session.get("stop_reason"):
                return

    def _close(self, session, draft, label="收口"):
        """让 PM 逐条处理未关闭批注；不合规的动作回灌一次，要求重做。"""
        with self.lock:
            pending = [c for c in session["comments"]
                       if c.get("state") in OPEN_STATES]
        if not pending:
            self._note(session, "pm", "%s：没有未关闭批注" % label)
            return {"actions": 0, "errors": 0, "remaining": 0}
        user = ("【草案】\n%s\n\n【未关闭批注】\n%s\n%s\n\n请逐条给出处理动作。"
                % (draft_brief(draft), comments_brief(pending),
                   human_notes_text(session)))
        actions = []
        errors = []
        for attempt in range(2):
            try:
                raw = _chat_json(self.client, session, CLOSE_SYSTEM, user,
                                 max_tokens=1800, temperature=0.2,
                                 ai_id=_summary_ai(session), thinking=False)
            except Exception as exc:
                self._note(session, "pm", "%s 收口失败：%s" % (label, str(exc)[:160]))
                return {"actions": 0, "errors": 0, "remaining": len(pending)}
            actions = (raw or {}).get("actions") if isinstance(raw, dict) else None
            errors = []
            log = apply_actions(draft, session["comments"], actions or [], errors)
            if not errors or attempt:
                break
            self._note(session, "pm", "%s：%d 个动作不合规，已打回重做一次"
                       % (label, len(errors)), points=[e[:120] for e in errors[:5]])
            user += ("\n\n【上一次这些动作不合规，必须重做（其余已经处理，不用重复）】\n"
                     + "\n".join("· " + e for e in errors[:8]))
        with self.lock:
            remaining = len([c for c in session["comments"]
                             if c.get("state") in OPEN_STATES])
        head = "%s：%d 个动作，剩余未关闭 %d 条" % (label, len(actions or []), remaining)
        if errors:
            head += "（%d 个动作不合规）" % len(errors)
        self._note(session, "pm", head, points=log[:6])
        return {"actions": len(actions or []), "errors": len(errors),
                "remaining": remaining}


    def _cold_read(self, session, draft):
        """冷读 = 验收审计 + 改动核对。

        审计只允许指「已有验收条款的 measure 照文档跑不通/与其它条款矛盾」，
        不许提新需求、不许新开 target：冷读最坏也就打回一轮，不会拖住状态机。
        拿到旧格式（verdict + comments）时仍兼容。
        """
        try:
            raw = _chat_json(self.client, session, COLD_AUDIT_SYSTEM,
                             "【需求草案】\n" + draft_brief(draft)
                             + human_notes_text(session),
                             max_tokens=1800, temperature=0.1,
                             ai_id=_summary_ai(session), thinking=False)
        except Exception as exc:
            self._note(session, "reviewer", "冷读没跑起来（不阻塞冻结）：%s"
                       % str(exc)[:160])
            raw = None
        added = 0
        audit = (raw or {}).get("audit") if isinstance(raw, dict) else None
        if isinstance(audit, list):
            cleaned = []
            skipped = 0
            for entry in audit[:3]:
                if not isinstance(entry, dict) or entry.get("ok") is True:
                    continue
                ac_id = _s(entry.get("ac"), 40)
                if _target_obj(draft, ac_id)[0] != "ac":
                    skipped += 1
                    continue
                reason = _s(entry.get("reason"), 300)
                comment, _why = _clean_comment(
                    {"level": "BLOCKING", "target": ac_id, "evidence": reason,
                     "defect": "冷读：%s" % (reason or "这条验收照文档做不出来"),
                     "fix": _s(entry.get("fix"), 200)}, draft, "cold_read", 0,
                    self._comment_id(session))
                if comment:
                    cleaned.append(comment)
            if cleaned:
                added = len(_add_comments(session, cleaned))
                self._note(session, "reviewer",
                           "冷读审计：%d 条验收照文档做不出来 / 与其它条款矛盾" % added,
                           points=["[%s] %s" % (c["target"], c["defect"][:100])
                                   for c in cleaned])
            else:
                self._note(session, "reviewer",
                           "冷读审计通过：每条验收都能被没参与讨论的人照着跑一遍")
            if skipped:
                self._note(session, "reviewer",
                           "%d 条审计意见指向不存在的验收条款，已丢弃（冷读不许新开条目）"
                           % skipped)
        else:
            # 兼容旧格式：verdict + comments
            verdict = _s((raw or {}).get("verdict"), 12).upper() if isinstance(raw, dict) else ""
            if verdict in ("OK", "PASS", "PASSED", "APPROVED", "LGTM", "YES"):
                verdict = "APPROVE"
            elif verdict in ("REJECT", "REJECTED", "FAIL", "FAILED", "BLOCKED", "NO"):
                verdict = "BLOCK"
            if verdict == "BLOCK":
                cleaned = []
                for item in (raw.get("comments") or [])[:3]:
                    comment, _why = _clean_comment(item, draft, "cold_read", 0,
                                                   self._comment_id(session))
                    if comment:
                        comment["defect"] = "冷读：%s" % comment["defect"]
                        cleaned.append(comment)
                if cleaned:
                    added = len(_add_comments(session, cleaned))
                    self._note(session, "reviewer", "冷读判 BLOCK：%d 条硬伤" % added,
                               points=["[%s] %s" % (c["level"], c["defect"][:100])
                                       for c in cleaned])
            elif verdict == "APPROVE":
                self._note(session, "reviewer", "冷读判 APPROVE：照这份文档可以直接实施")
            else:
                self._note(session, "reviewer",
                           "冷读没给出明确结论（回复没解析成 audit/APPROVE/BLOCK，"
                           "不阻塞冻结，但这次冷读等于没做）")

        with self.lock:
            closed = [c for c in session["comments"]
                      if c.get("state") == "closed"
                      and (c.get("close") or {}).get("resolved_how")]
        if not closed:
            return added
        lines = ["[%s] target=%s 说明：%s" % (
            c["id"], c.get("target"),
            _s((c.get("close") or {}).get("resolved_how"), 200)) for c in closed]
        try:
            raw2 = _chat_json(self.client, session, COLD_CHECK_SYSTEM,
                              "【需求草案】\n%s\n\n【改动清单】\n%s\n\n逐条判断。"
                              % (draft_brief(draft), "\n".join(lines)),
                              max_tokens=1600, temperature=0.1,
                              ai_id=_summary_ai(session), thinking=False)
        except Exception:
            return added
        checks = (raw2 or {}).get("checks") if isinstance(raw2, dict) else None
        if not checks:
            return added
        with self.lock:
            by_id = {c["id"]: c for c in session["comments"]}
        missed = []
        for check in checks:
            if not isinstance(check, dict):
                continue
            item = by_id.get(_s(check.get("comment"), 10))
            if not item:
                continue
            if check.get("ok") is False:
                item["state"] = "open"
                item["level"] = "BLOCKING"
                item["stuck"] = True
                item["close"] = None
                item["defect"] = ("冷读复核：说明的修改在草案里看不到（%s）"
                                  % _s(check.get("why"), 120))
                missed.append(item["id"])
            else:
                item["verified"] = _s(check.get("path"), 60)
        if missed:
            added += len(missed)
            self._note(session, "reviewer",
                       "%d 条「说改好了」在文档里找不到，已重新打开" % len(missed),
                       points=["· " + item_id for item_id in missed])
        return added

    @staticmethod
    def _api_declaration_signature(text):
        pairs = contract_mod._api_route_pairs(str(text or ""))
        if not pairs:
            return None
        return tuple(sorted((method, contract_mod._api_path_key(path))
                            for method, path in pairs))

    def _normalize_api_declarations(self, values):
        if isinstance(values, str):
            values = values.splitlines()
        if not isinstance(values, list):
            return []
        out, seen = [], set()
        for item in values:
            if isinstance(item, dict):
                text = _s(item.get("text") or item.get("endpoint") or
                          item.get("declaration"), 500)
            else:
                text = _s(item, 500)
            if not text:
                continue
            signature = self._api_declaration_signature(text)
            if not signature or signature in seen:
                continue
            seen.add(signature)
            out.append(text)
        return out

    def _repair_contract(self, session, draft, problems):
        """把契约冲突回传给 AI，只让它修接口声明与相关验收。"""
        decisions = session.get("decisions") or []
        decision_text = "\n".join(
            "- %s → %s" % (item.get("question") or "", item.get("choice") or "")
            for item in decisions) or "（无）"
        user = ("【需求草案】\n%s\n\n【人工已确定决策】\n%s\n%s\n\n"
                "【契约校验冲突】\n%s\n\n请修正接口声明与验收条款，"
                "让每条验收都只引用已声明的方法和路径并写出状态码。"
                % (draft_brief(draft), decision_text, human_notes_text(session),
                   "\n".join("· " + p for p in problems[:12])))
        try:
            raw = _chat_json(self.client, session, CONTRACT_REPAIR_SYSTEM, user,
                             max_tokens=max(3000, int(self._max_tokens(3000))),
                             temperature=0.1, ai_id=_summary_ai(session),
                             thinking=False)
        except Exception as exc:
            self._note(session, "pm", "契约修订 AI 调用失败：%s" % str(exc)[:160])
            return None
        if not isinstance(raw, dict):
            self._note(session, "pm", "契约修订 AI 没有返回 JSON 对象")
            return None

        revised = copy.deepcopy(draft)
        changed = 0
        if "apis" in raw and isinstance(raw.get("apis"), (list, str)):
            declarations = self._normalize_api_declarations(raw.get("apis"))
            if declarations != list(revised.get("apis") or []):
                revised["apis"] = declarations
                changed += 1
        if "apis_add" in raw and isinstance(raw.get("apis_add"), (list, str)):
            current = list(revised.get("apis") or [])
            seen = {self._api_declaration_signature(item) for item in current}
            for text in self._normalize_api_declarations(raw.get("apis_add")):
                signature = self._api_declaration_signature(text)
                if signature and signature not in seen:
                    current.append(text)
                    seen.add(signature)
                    changed += 1
            revised["apis"] = current

        fixes = raw.get("fixes") or raw.get("acceptance_fixes") or []
        if isinstance(fixes, dict):
            fixes = [fixes]
        if not isinstance(fixes, list):
            fixes = []
        acs = {}
        for module in revised.get("modules") or []:
            for ac in module.get("acceptance") or []:
                if ac.get("id"):
                    acs[ac["id"]] = ac
        for fix in fixes:
            if not isinstance(fix, dict):
                continue
            ac = acs.get(_s(fix.get("id") or fix.get("target"), 40))
            if not ac:
                continue
            for field, limit in (("text", 2000), ("measure", 2000), ("probe", 1000)):
                if field not in fix:
                    continue
                raw_value = fix.get(field)
                if field == "text" and not raw_value:
                    raw_value = fix.get("new")
                value = _s(raw_value, limit)
                if value and value != ac.get(field):
                    ac[field] = value
                    changed += 1
        if not changed:
            self._note(session, "pm", "契约修订 AI 没有给出有效改动",
                       points=[p[:160] for p in problems[:5]])
            return None
        self._note(session, "pm", "契约修订：更新 %d 处接口声明/验收" % changed)
        return revised

    def _settle(self, session, gate):
        draft = session.get("draft") or {}
        comments = session.get("comments") or []
        invariants = converged(draft, comments)
        hard = [p for p in invariants
                if p["rule"] in ("open_blocking", "technical_without_default")]
        with self.lock:
            session["gate"] = gate
            session["convergence"] = {"violations": invariants[:12],
                                      "count": len(invariants),
                                      "hard": len(hard)}
        if not (gate.get("ok") and not hard):
            card = build_decision_card(draft, comments, gate)
            with self.lock:
                session["status"] = "needs_decision"
                if session.get("stop_reason"):
                    session["stage"] = ("待人工决策 · 收口已停止（%s），剩 %d 个阻塞项"
                                        % ("未关闭数没有下降", len(card["items"])))
                else:
                    session["stage"] = "待人工决策 · %d 个阻塞项" % len(card["items"])
                session["decision_card"] = card
                session["trace"] = self._flow_trace(session, gate, frozen=False)
            self.emitter("plan.needs_decision", {"session": session["id"],
                                                 "items": len(card["items"])})
            return

        version = int(session.get("requirements_version") or 1)
        repaired = 0
        problems = []
        document = None
        while True:
            document = render_requirements(draft, session.get("decisions") or [],
                                           gate, version)
            if session.get("reopen_history"):
                document["requirements"]["reopen_history"] = list(session["reopen_history"])
            problems = contract_mod.spec_contract_problems(document)
            with self.lock:
                session["contract_problems"] = list(problems)
            if not problems:
                break
            if repaired >= 2 or not self._alive(session):
                break
            repaired += 1
            with self.lock:
                session["contract_repair_rounds"] = int(
                    session.get("contract_repair_rounds") or 0) + 1
                session["stage"] = ("契约校验 · 第 %d 轮回传 AI 修订（%d 个冲突）"
                                    % (repaired, len(problems)))
            self._note(session, "reviewer",
                       "契约校验发现 %d 个冲突，回传 AI 修订" % len(problems),
                       points=[p[:160] for p in problems[:6]])
            revised = self._repair_contract(session, draft, problems)
            if not revised or revised == draft:
                break
            draft = revised
            with self.lock:
                session["draft"] = draft
            comments = session.get("comments") or []
            gate = requirements_gate(draft, comments,
                                     session.get("decisions") or [])
            invariants = converged(draft, comments)
            hard = [p for p in invariants
                    if p["rule"] in ("open_blocking", "technical_without_default")]
            with self.lock:
                session["gate"] = gate
                session["convergence"] = {"violations": invariants[:12],
                                          "count": len(invariants),
                                          "hard": len(hard)}
            if not gate.get("ok") or hard:
                document = render_requirements(draft, session.get("decisions") or [],
                                               gate, version)
                problems = contract_mod.spec_contract_problems(document)
                with self.lock:
                    session["contract_problems"] = list(problems)
                break

        if not problems and gate.get("ok") and not hard:
            with self.lock:
                session["requirements"] = document
                session["requirements_meta"] = document.get("requirements")
                session["status"] = "done"
                session["stage"] = ("完成 · 三条门禁与契约校验通过，"
                                    "需求文档可冻结为 v%d" % version)
                session["finished_at"] = time.time()
                session["human_decision"] = {"action": "freeze", "at": _now(),
                                             "note": ""}
                session["decision_card"] = {"items": [],
                                            "blockers": [],
                                            "counts": gate.get("counts") or {},
                                            "contract_problems": []}
                trace = self._flow_trace(session, gate, frozen=True)
                trace.append("契约校验：通过（0 个冲突）")
                if repaired:
                    trace.append("契约修订：%d 轮" % repaired)
                session["trace"] = trace
                session["contract_problems"] = []
            self.emitter("plan.done", {"session": session["id"], "requirements": True})
            return

        card = build_decision_card(draft, comments, gate)
        for index, problem in enumerate(problems):
            card.setdefault("blockers", []).append({"detail": problem})
            card.setdefault("items", []).append({
                "id": "CONTRACT-%d" % (index + 1),
                "question": "契约校验未通过：" + problem,
                "level": "BLOCKING",
                "options": [],
                "default": "",
                "kind": "contract",
            })
        card["contract_problems"] = list(problems)
        with self.lock:
            session["status"] = "needs_decision"
            if gate.get("ok") and not hard:
                session["stage"] = ("待处理 · 契约校验未通过（%d 个冲突，"
                                    "已回传 AI 修订 %d 轮）"
                                    % (len(problems), repaired))
            else:
                session["stage"] = ("待处理 · 门禁未通过，%d 个阻塞项"
                                    % len(card.get("items") or []))
            if problems:
                session["stage"] += "；契约校验未通过 %d 个冲突" % len(problems)
            session["decision_card"] = card
            trace = self._flow_trace(session, gate, frozen=False)
            if problems:
                trace.append("契约校验：未通过（%d 个冲突，AI 修订 %d 轮）"
                             % (len(problems), repaired))
            else:
                trace.append("契约校验：通过（0 个冲突，AI 修订 %d 轮）"
                             % repaired)
            session["trace"] = trace
        self.emitter("plan.needs_decision", {"session": session["id"],
                                             "items": len(card.get("items") or [])})

    def _flow_trace(self, session, gate, frozen):
        comments = session.get("comments") or []
        draft = session.get("draft") or {}
        counts = gate.get("counts") or {}
        trace = [
            "草案：%d 个模块 / %d 条验收" % (len(draft.get("modules") or []),
                                            counts.get("acceptance_total", 0)),
            "批注：%d 条（关闭 %d / 转人工 %d / 驳回 %d / 重开 %d）" % (
                len(comments),
                len([c for c in comments if c.get("state") == "closed"]),
                len([c for c in comments if c.get("state") == "deferred"]),
                len([c for c in comments if c.get("state") == "rejected"]),
                len([c for c in comments if c.get("state") == "reopened"])),
            ("门禁：通过（无未关闭阻断批注 / 验收都有验证方式 / 无待确认问题）"
             if frozen else
             "门禁未通过：未关闭阻断 %d 条，验收缺验证 %d/%d 条，待确认问题 %d 个"
             % (counts.get("open_blocking", 0), counts.get("acceptance_bad", 0),
                counts.get("acceptance_total", 0), counts.get("open_questions", 0))),
            "人工决策：%d 条" % len(session.get("decisions") or []),
        ]
        verified = len([c for c in comments if c.get("verified")])
        fake = len([c for c in comments if c.get("fake_fix")])
        seen_again = len([c for c in comments if c.get("seen_again")])
        if verified or fake or seen_again:
            trace.append("复核：确认 %d 条 / 判为假修复 %d 条 / 复述旧问题不再新开 %d 条"
                         % (verified, fake, seen_again))
        conv = session.get("convergence") or {}
        if conv:
            trace.append("收口不变量：%s" % (
                "全部满足（每条批注都已改好并带复查条件，或转人工且带默认值）"
                if not conv.get("count") else
                "违反 %d 项（%s）" % (conv.get("count"),
                                     "、".join(sorted({p["rule"] for p in conv.get("violations") or []})))))
        if session.get("stop_reason"):
            trace.append("停机原因：%s" % session["stop_reason"])
        return trace

    def decide_answers(self, sid, answers, note=""):
        """人工回答决策卡：关批注 / 回答待确认问题，然后立刻重跑门禁。"""
        with self.lock:
            s = self.sessions.get(sid)
            if not s:
                return {"ok": False, "message": "讨论会话不存在"}
            if s.get("mode") != "requirements":
                return {"ok": False, "message": "这个会话不是需求讨论"}
            if s.get("status") == "running":
                return {"ok": False, "message": "讨论还在进行，等它停下来再回答"}
            if not s.get("draft"):
                return {"ok": False, "message": "还没有草案可供决策"}
            log = answer_decisions(s.get("draft") or {}, s.get("comments") or [],
                                   answers or [], s.setdefault("decisions", []),
                                   by="人工")
            s["status"] = "running"
            s["stage"] = "按人工决策重跑门禁"
        self._settle(s, requirements_gate(s.get("draft") or {},
                                          s.get("comments") or [],
                                          s.get("decisions") or []))
        return {"ok": True, "message": "；".join(log) or "已记录决策",
                "session": self.get(sid)}

    def human_patch(self, sid, patch):
        """人工直接改草案的一个字段：草案出不来或 PM 改不动时的兜底。"""
        with self.lock:
            s = self.sessions.get(sid)
            if not s:
                return {"ok": False, "message": "讨论会话不存在"}
            if s.get("mode") != "requirements" or not s.get("draft"):
                return {"ok": False, "message": "这个会话没有草案可改"}
            if s.get("status") == "running":
                return {"ok": False, "message": "讨论还在进行，等它停下来再改"}
            error, touched = apply_patch(s.get("draft") or {}, patch or {})
            if error:
                return {"ok": False, "message": "改不了：%s" % error}
            s.setdefault("decisions", []).append({
                "id": _next_id(s.get("decisions") or [], "D"),
                "question_id": touched,
                "question": "人工直接修改 %s.%s" % (touched, _s((patch or {}).get("field"), 20)),
                "choice": _s((patch or {}).get("new"), 200), "note": "",
                "by": "人工", "at": _now()})
            s["status"] = "running"
            s["stage"] = "人工改字段后重跑门禁"
        self._settle(s, requirements_gate(s.get("draft") or {},
                                          s.get("comments") or [],
                                          s.get("decisions") or []))
        return {"ok": True, "message": "已改 %s，门禁：%s"
                % (touched, "通过" if (s.get("gate") or {}).get("ok") else "仍有阻塞"),
                "session": self.get(sid)}

    def accept_defaults(self, sid, note=""):
        """一键接受默认值：把还有默认值的待确认问题按默认值答掉，剩下的留给人工。"""
        with self.lock:
            s = self.sessions.get(sid)
            if not s:
                return {"ok": False, "message": "讨论会话不存在"}
            if s.get("mode") != "requirements" or not s.get("draft"):
                return {"ok": False, "message": "这个会话没有草案可决策"}
            if s.get("status") == "running":
                return {"ok": False, "message": "讨论还在进行，等它停下来再操作"}
            questions = (s.get("draft") or {}).get("open_questions") or []
            answers = []
            for question in questions:
                default = _s(question.get("default"), 300)
                if default:
                    answers.append({"id": question.get("id"), "choice": default,
                                    "note": "按建议默认值接受"})
            if not answers:
                return {"ok": False, "message": "没有带默认值的待确认问题，只能逐题回答"}
        result = self.decide_answers(sid, answers, note)
        left = [q.get("id") for q in (s.get("draft") or {}).get("open_questions") or []]
        if result.get("ok") and left:
            result["message"] = ("%s；还有 %d 个问题没有默认值需要你定：%s"
                                 % (result.get("message") or "", len(left),
                                    "、".join(left[:8])))
        return result

    def accept_risk(self, sid, note=""):
        """人工接受剩余风险：把还开着的 VETO/BLOCKING 一次关掉并记进决策。

        VETO 本来就只能由人处理，这就是那条人工通道；关掉后门禁应立刻三绿。
        """
        with self.lock:
            s = self.sessions.get(sid)
            if not s:
                return {"ok": False, "message": "讨论会话不存在"}
            if s.get("mode") != "requirements" or not s.get("draft"):
                return {"ok": False, "message": "这个会话没有草案可决策"}
            if s.get("status") == "running":
                return {"ok": False, "message": "讨论还在进行，等它停下来再操作"}
            pending = [c for c in s.get("comments") or []
                       if c.get("state") in OPEN_STATES
                       and c.get("level") in ("VETO", "BLOCKING")]
            if not pending:
                return {"ok": False, "message": "没有待处理的阻断项"}
            reason = _s(note, 300) or "人工确认：这些风险已知，按当前文档继续实施"
            for comment in pending:
                comment["state"] = "closed"
                comment["close"] = {"by": "人工", "at": _now(), "how": "accept_risk",
                                    "resolved_how": reason}
                s.setdefault("decisions", []).append({
                    "id": _next_id(s.get("decisions") or [], "D"),
                    "question_id": "C:" + comment["id"],
                    "question": _s(comment.get("defect"), 200),
                    "choice": "接受风险：%s" % reason, "note": "",
                    "by": "人工", "at": _now()})
            s["status"] = "running"
            s["stage"] = "人工接受风险后重跑门禁"
        self._settle(s, requirements_gate(s.get("draft") or {},
                                          s.get("comments") or [],
                                          s.get("decisions") or []))
        return {"ok": True, "message": "已接受 %d 条风险，门禁：%s"
                % (len(pending),
                   "通过（可以冻结）" if (s.get("gate") or {}).get("ok") else "仍有阻塞"),
                "session": self.get(sid)}

    def _resume_requirements(self, session):
        try:
            draft = session.get("draft")
            if not draft:
                # 草案还没出来就被打断（首次起草失败/进程刚起来）：从头重跑一次，
                # 不能把会话永远卡在 running。
                with self.lock:
                    session["status"] = "running"
                    session["stage"] = "重新起草 · 产品经理出结构化草案"
                    session["error"] = None
                self._requirements_flow(session, session.get("_spec") or {})
                return
            with self.lock:
                # 已经冻结过又被人叫回来 → 这是一次"重开"，版本必须往上走，
                # 否则下游拿到的 v1 无法区分"首次冻结"和"改过之后再冻结"。
                if session.get("requirements"):
                    session["requirements_version"] = int(
                        session.get("requirements_version") or 1) + 1
                note = (session.get("human_notes") or [""])[-1]
                if note:
                    session.setdefault("reopen_history", []).append(
                        "%s %s" % (_now(), _s(note, 200)))
                session["stage"] = "人工介入 · 按你的要求收口"
            self._close(session, draft, label="人工介入后")
            # 人工插话常用于补「验证方式不可执行」这类门禁阻塞：这类阻塞在
            # comments 为空时不会被 _close 处理，必须再跑一次门禁自愈，否则
            # PM 只会回复"没有未关闭批注"然后原样卡住。
            self._gate_repair(session, draft)
            self._settle(session, requirements_gate(
            draft, session.get("comments") or [],
            session.get("decisions") or []))
        except Exception as exc:
            with self.lock:
                session["status"] = "error"
                session["stage"] = "人工介入后处理失败"
                session["error"] = {"code": getattr(exc, "code", "E-AGENT"),
                                    "message": str(exc)}
            self.emitter("plan.failed", {"session": session["id"],
                                         "message": str(exc)})

    def _run(self, session, spec):
        try:
            if session.get("mode") == "requirements":
                self._requirements_flow(session, spec)
            else:
                self._discuss(session, spec)
        except Exception as exc:      # 网络、鉴权、格式……都收敛成一个可读错误
            with self.lock:
                session["status"] = "error"
                session["stage"] = "讨论失败"
                session["error"] = {"code": getattr(exc, "code", "E-AGENT"),
                                    "message": str(exc)}
            self.emitter("plan.failed", {"session": session["id"],
                                         "message": str(exc)})

    def _discuss(self, session, spec):
        manager = ChatManager(self.client, max_rounds=session.get("max_rounds"))
        with self.lock:
            session["stage"] = "第 1 轮 · 群体讨论"
            session["round"] = 1
        for round_no in range(1, manager.max_rounds + 1):
            if not self._alive(session):
                return
            with self.lock:
                session["round"] = round_no
                session["stage"] = ("第 %d 轮 · 群体讨论" % round_no if round_no == 1
                                    else "第 %d 轮 · 收敛异议" % round_no)
            while self._alive(session):
                role, reason = manager.select(session, spec)
                if role is None:
                    with self.lock:
                        session["manager_log"].append({"round": round_no, "role": "",
                                                       "label": "主持人", "why": reason,
                                                       "at": _now()})
                    break
                extra = ""
                if round_no > 1 and session.get("consensus", {}).get("unresolved"):
                    extra = ("上一轮没达成共识，分歧是：%s。请针对这些分歧给结论，不要重复方案。"
                             % "；".join(session["consensus"]["unresolved"][:4]))
                self._say(session, spec, role, round_no, reason, extra)
            if not self._alive(session):
                return
            with self.lock:
                session["stage"] = "第 %d 轮 · 表决" % round_no
            manager.vote(session, spec, round_no)
            verdict = manager.conclude(session)
            with self.lock:
                session["consensus"] = verdict
                pending = [h for h in session["humans"] if not h.get("addressed")]
                if verdict["status"] == "reached" and not pending:
                    break
                session["objections"] = [{"text": x, "answered": False,
                                          "owner": self._owner_of(x)}
                                         for x in verdict["unresolved"]]
            if not self._alive(session):
                return
            if pending and round_no >= manager.max_rounds:
                # 轮次用完了但人还没被回应：单独补一轮回应人工，不再硬凑共识
                with self.lock:
                    session["stage"] = "回应人工指令"
                for _ in range(2):
                    role, reason = manager.select(session, spec)
                    if role is None:
                        break
                    self._say(session, spec, role, round_no, reason)
                manager.vote(session, spec, round_no)
                with self.lock:
                    session["consensus"] = manager.conclude(session)
                break
        self._finish(session, spec, manager)

    def _owner_of(self, text):
        best, score = "pm", 0
        for g in GROUP:
            sc = sum(1 for w in g["focus"] if w in (text or ""))
            if sc > score:
                best, score = g["key"], sc
        return best

    def _finish(self, session, spec, manager):
        if session.get("mode") == "requirements":
            return self._finish_requirements(session, spec)
        with self.lock:
            session["stage"] = "汇总 · 生成任务清单"
        try:
            raw = self._decide(session, spec)
        except OutputTruncated as exc:
            path = _dump_truncated(session, exc.raw)
            with self.lock:
                session["fallback"] = True
                session["stage"] = "模型输出被截断"
                session["status"] = "error"
                session["error"] = {"code": getattr(exc, "code", "E-TRUNCATED"),
                                    "message": str(exc),
                                    "raw_path": path,
                                    "raw": exc.raw[:20000]}
                session["finished_at"] = time.time()
            self.emitter("plan.failed", {"session": session["id"],
                                         "message": str(exc)})
            return
        tasks, fixes = normalize_tasks(raw, spec, session["template"])
        consensus = session.get("consensus") or {"status": "none", "unresolved": []}
        if not tasks:
            with self.lock:
                session["fallback"] = True
                session["stage"] = "模型没有给出可用任务"
                session["status"] = "error"
                session["error"] = {"code": "E-FORMAT",
                                    "message": "模型没有返回可用的任务清单（可改用「分解预览」走离线规则分解）"}
                session["fixes"] = fixes or ["模型输出不可用"]
                session["finished_at"] = time.time()
            self.emitter("plan.failed", {"session": session["id"],
                                         "message": "模型没有给出可用任务"})
            return
        rounds = len(session.get("votes") or [])
        with self.lock:
            session["tasks"] = tasks
            session["fixes"] = fixes
            session["status"] = "done"
            session["stage"] = ("完成 · 已达成共识" if consensus["status"] in
                                ("reached", "adopted") else "完成 · 未完全达成共识")
            session["finished_at"] = time.time()
            session["trace"] = [
                "群体讨论：%d 轮 / %d 条发言（%d 次表决）"
                % (rounds, len([m for m in session["minutes"] if m.get("kind") != "human"]),
                   rounds),
                "共识：%s%s" % (CONSENSUS_LABEL.get(consensus["status"], consensus["status"]),
                              "（同意 %d 人）" % len(consensus.get("agree") or [])),
                "人工介入：%d 次" % len(session.get("humans") or []),
                "产出任务 %d 条（模型提案 + 代码归一）" % len(tasks),
                "阶段分布：" + "、".join("%s %d" % (p, sum(1 for t in tasks if t["phase"] == p))
                                       for p in PHASES
                                       if any(t["phase"] == p for t in tasks)),
            ] + (["未解决：" + x for x in consensus.get("unresolved") or []][:4]) \
              + ["修正：" + f for f in fixes[:6]]
        self.emitter("plan.done", {"session": session["id"], "tasks": len(tasks)})

    def _finish_requirements(self, session, idea):
        with self.lock:
            session["stage"] = "汇总 · 生成需求文档"
        try:
            requirements = self._decide_requirements(session, idea)
        except OutputTruncated as exc:
            path = _dump_truncated(session, exc.raw)
            with self.lock:
                session["fallback"] = True
                session["stage"] = "需求文档输出被截断"
                session["status"] = "error"
                session["error"] = {"code": exc.code, "message": str(exc),
                                    "raw_path": path, "raw": exc.raw[:20000]}
                session["finished_at"] = time.time()
            self.emitter("plan.failed", {"session": session["id"],
                                         "message": str(exc)})
            return
        except Exception as exc:
            with self.lock:
                session["status"] = "error"
                session["stage"] = "需求文档生成失败"
                session["error"] = {"code": getattr(exc, "code", "E-FORMAT"),
                                    "message": str(exc)}
                session["finished_at"] = time.time()
            self.emitter("plan.failed", {"session": session["id"],
                                         "message": str(exc)})
            return
        consensus = session.get("consensus") or {"status": "none", "unresolved": []}
        problems = contract_mod.spec_contract_problems(requirements)
        if problems:
            card = {"items": [], "blockers": [], "counts": {},
                    "contract_problems": list(problems)}
            for index, problem in enumerate(problems):
                card["blockers"].append({"detail": problem})
                card["items"].append({
                    "id": "CONTRACT-%d" % (index + 1),
                    "question": "契约校验未通过：" + problem,
                    "level": "BLOCKING", "options": [], "default": "",
                    "kind": "contract"})
            with self.lock:
                session["requirements"] = requirements
                session["contract_problems"] = list(problems)
                session["decision_card"] = card
                session["status"] = "needs_decision"
                session["stage"] = ("契约校验未通过 · %d 个冲突，请让 AI 按冲突修订"
                                    % len(problems))
                session["finished_at"] = time.time()
            self.emitter("plan.needs_decision", {"session": session["id"],
                                                 "items": len(problems)})
            return
        with self.lock:
            session["requirements"] = requirements
            session["contract_problems"] = []
            session["status"] = "done"
            session["stage"] = ("完成 · 已达成共识" if consensus["status"] in
                                ("reached", "adopted") else "完成 · 需求草案待确认")
            session["finished_at"] = time.time()
            summary_ai = _summary_ai(session)
            summary_label = (_ai_label(self.settings, summary_ai) if summary_ai
                             else (self.settings.data.get("model") or "默认主模型"))
            session["requirements_ai"] = summary_label
            session["trace"] = [
                "群体讨论：%d 条发言 / %d 次表决"
                % (len([m for m in session["minutes"] if m.get("kind") != "human"]),
                   len(session.get("votes") or [])),
                "共识：%s" % CONSENSUS_LABEL.get(consensus["status"],
                                                  consensus["status"]),
                "需求文档汇总模型：%s" % summary_label,
                "产出需求文档：%d 个模块 / %d 条验收 / %d 条全局约束"
                % (len(requirements["modules"]),
                   sum(len(item["acceptance"]) for item in requirements["modules"]),
                   len(requirements["constraints"])),
            ] + (["待确认：" + item for item in requirements["open_questions"][:6]]
                 + ["仍有分歧：" + item
                    for item in consensus.get("unresolved") or []][:6])
        self.emitter("plan.done", {"session": session["id"],
                                   "requirements": True})

    def _decide_requirements(self, session, idea):
        system = (
            "你是需求工程师，负责把多角色讨论结果整理成一份可落地、可验收的需求规格。"
            "严格依据用户构想和讨论，不得擅自添加关键业务规则；无法确定的内容列入 open_questions。"
            "将目标拆成 1-20 个模块，每个模块必须有清晰目标和至少一条可通过测试验证的验收条款。"
            "验收条款必须描述可观察的输入、行为或结果，避免“功能正常”“体验良好”等空泛表述。"
            "body 用中文 Markdown 写完整文档，包含背景与目标、用户/使用场景、范围与不做事项、"
            "核心业务流程、功能需求、非功能要求、依赖/风险、假设与待确认问题。"
            "技术设计只写经讨论确认且有必要的约束，不要把臆测当作既定方案。"
            "只输出 JSON 对象，不要 Markdown 围栏或解释。格式："
            "{\"name\":\"规格名称\",\"summary\":\"简明摘要\","
            "\"body\":\"完整需求文档 Markdown\","
            "\"constraints\":[\"全局约束\"],"
            "\"modules\":[{\"name\":\"模块名\",\"goal\":\"模块目标\","
            "\"priority\":\"P0|P1|P2\",\"acceptance\":[\"可验证验收条款\"]}],"
            "\"open_questions\":[\"尚未确认的问题\"]}"
        )
        transcript = "\n".join(
            "%s（第%d轮）：%s" % (item.get("label") or item.get("role"),
                                  item.get("round") or 1,
                                  item.get("content") or "")
            for item in session.get("minutes") or [])
        user = ("【用户原始构想】\n%s\n\n【多角色讨论纪要】\n%s\n\n"
                "【未解决分歧】\n%s\n\n"
                "请汇总成需求规格。对未解决分歧不要擅自选边，应记录为待确认问题。"
                % (idea.get("body") or "", transcript or "（无）",
                   "\n".join(session.get("consensus", {}).get("unresolved") or []) or "（无）"))
        budget = max(8192, int(self._max_tokens(8192)))
        last_text = ""
        for attempt in range(3):
            reply = self.client.chat(
                [{"role": "system", "content": system},
                 {"role": "user", "content": user}],
                temperature=0.2 if not attempt else 0.1,
                force_json=True, max_tokens=budget, ai_id=_summary_ai(session))
            _bump(session, reply.get("usage"))
            last_text = reply.get("content") or ""
            if str(reply.get("finish") or "").lower() == "length":
                budget = min(32000, max(16000, budget * 2))
                continue
            document, errors = normalize_requirements(_as_json_object(last_text))
            if document:
                unresolved = ((session.get("consensus") or {}).get("unresolved") or [])
                questions = document["open_questions"]
                for item in unresolved:
                    question = str(item).strip()[:300]
                    if question and question not in questions:
                        questions.append(question)
                if len(questions) > 20:
                    del questions[20:]
                missing = [question for question in questions
                           if question not in document["body"]]
                if missing:
                    if "待确认问题" not in document["body"]:
                        document["body"] += "\n\n## 待确认问题"
                    document["body"] += "\n" + "\n".join(
                        "- " + question for question in missing)
                    document["body"] = document["body"][:16000]
                return document
            if attempt < 2:
                user += ("\n\n上一次文档校验失败：%s。请修正 JSON 后重新输出完整文档。"
                         % "；".join(errors))
        raise ValueError("模型未生成合格的需求文档：%s"
                         % ("；".join(errors) if 'errors' in locals()
                            else "输出被截断或格式错误"))

    def _resume(self, session, spec):
        """人工介入后的续议：先回应人，再重新表决并生成当前模式的产物。"""
        try:
            if not spec:
                raise RuntimeError("原始规格已不存在，无法续议")
            manager = ChatManager(self.client)
            round_no = int(session.get("round") or 1) + 1
            with self.lock:
                session["round"] = round_no
                session["stage"] = "第 %d 轮 · 回应人工指令" % round_no
            for _ in range(3):
                if not self._alive(session):
                    return
                role, reason = manager.select(session, spec)
                if role is None:
                    break
                self._say(session, spec, role, round_no, reason)
            with self.lock:
                session["stage"] = "第 %d 轮 · 表决" % round_no
            manager.vote(session, spec, round_no)
            with self.lock:
                session["consensus"] = manager.conclude(session)
                session["objections"] = [{"text": x, "answered": False,
                                          "owner": self._owner_of(x)}
                                         for x in session["consensus"]["unresolved"]]
            self._finish(session, spec, manager)
        except Exception as exc:
            with self.lock:
                session["status"] = "error"
                session["stage"] = "续议失败"
                session["error"] = {"code": getattr(exc, "code", "E-AGENT"),
                                    "message": str(exc)}
            self.emitter("plan.failed", {"session": session["id"], "message": str(exc)})

    def _decide(self, session, spec):
        sys_prompt = (
            "你是这场评审会的主持人。把讨论结果写成**任务清单 JSON**，供编排器生成工作流。\n"
            "只输出一个 JSON 对象，不要解释、不要 Markdown、不要代码块围栏。\n"
            "格式：{\"tasks\":[{\"id\":\"T1\",\"title\":\"…\",\"phase\":\"设计|编码|测试|评审|交付\","
            "\"role\":\"产品经理|架构师|后端|前端|测试|评审\",\"priority\":\"P0|P1|P2\","
            "\"estimate\":3,\"what\":\"做什么（含验收口径）\",\"how\":\"怎么做（用什么实现、写哪个文件、跑什么命令）\","
            "\"files\":[\"src/x.py\"],\"steps\":[{\"title\":\"步骤\",\"how\":\"做法\"}],"
            "\"acceptance\":[\"可验证的验收条款\"],\"depends_on\":[\"T1\"]}]}\n"
            "要求：\n"
            "1. 5-14 条任务；必须有工程骨架、每个模块的实现、测试、评审、集成验收；\n"
            "2. what 和 how 必须具体（写清文件与做法），不要写「按需实现」这类空话；\n"
            "3. depends_on 只能引用本清单里的 id，不能自环，不能有环；\n"
            "4. 阶段只用 设计/编码/测试/评审/交付 五个值。")
        user_prompt = (
            "%s\n\n讨论纪要：\n%s\n\n请输出任务清单 JSON。"
            % (_ctx_brief(spec, session["template"]),
               "\n".join("%s（第%d轮）：%s" % (m["label"], m["round"], m["content"])
                         for m in session["minutes"])))
        # 输出预算：不再写死 3000，至少 8192；被截断就翻倍重试。
        budget = max(8192, int(self._max_tokens(8192)))
        last_text, truncated, attempts = "", False, 0
        for attempt in range(3):
            attempts = attempt + 1
            messages = [
                {"role": "system", "content": sys_prompt},
                {"role": "user", "content": user_prompt},
            ]
            if attempt:
                messages.append({"role": "user", "content":
                                 "【警告：上一次输出被截断，请精简思考过程，直接输出完整的 JSON，不要任何解释。】"})
            reply = self.client.chat(messages, temperature=0.2 if not attempt else 0.1,
                                     force_json=True, max_tokens=budget,
                                     ai_id=_summary_ai(session))
            _bump(session, reply.get("usage"))
            last_text = reply.get("content") or ""
            truncated = str(reply.get("finish") or "").lower() == "length"
            obj = None if truncated else _as_json_object(last_text)
            if obj and isinstance(obj.get("tasks"), list) and obj["tasks"]:
                return obj
            if truncated:
                budget = min(32000, max(16000, budget * 2))
        if truncated:
            raise OutputTruncated(
                "模型输出超出长度限制被截断（已尝试 %d 次，最后一次 max_tokens=%d，只收到 %d 字符）"
                % (attempts, budget, len(last_text)), last_text)
        return {"tasks": []}
