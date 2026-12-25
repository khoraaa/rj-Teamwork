# -*- coding: utf-8 -*-
"""需求讨论 v2 纯函数回归：门禁、补丁、批注、决策卡、渲染。

只测不调模型的部分，跑法：
    python -X utf8 tools/requirements_v2_test.py
"""
import os
import sys
import threading

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)

import multi_agent as ma  # noqa: E402
import contract  # noqa: E402

PASSED = []
FAILED = []


def check(name, cond, detail=""):
    if cond:
        PASSED.append(name)
    else:
        FAILED.append("%s%s" % (name, ("：" + detail) if detail else ""))


def eq(name, got, want):
    check(name, got == want, "得到 %r，期望 %r" % (got, want))


def raw_draft():
    return {
        "name": "计时提醒",
        "summary": "给运维用的到点提醒，单机可跑",
        "modules": [{
            "name": "计时内核",
            "goal": "到点后可靠地发出一條提醒",
            "priority": "P0",
            "acceptance": [{
                "text": "到点后 1 秒内发出提醒",
                "measure": "运行 pytest tests/test_timer.py::test_fire，断言 200 且耗时 <1s",
                "source": "构想：到点要立刻提醒",
            }],
        }],
        "constraints": [{"text": "单机可跑，不依赖外部服务",
                         "measure": "在干净机器执行 python -m pip install -r requirements.txt 后启动"}],
        "out_of_scope": ["多机同步"],
        "open_questions": [],
    }


def make_draft():
    draft, errors = ma.normalize_draft(raw_draft())
    assert draft, errors
    return draft


def make_comment(draft, cid="C1", level="BLOCKING", target="AC-1.1",
                 defect="缺边界", evidence="原文没写超时怎么办"):
    item, err = ma._clean_comment(
        {"level": level, "target": target, "defect": defect,
         "evidence": evidence, "fix": "补一条超时分支"},
        draft, "reviewer", 1, cid)
    assert item, err
    return item


def test_normalize_draft():
    draft, errors = ma.normalize_draft(raw_draft())
    eq("normalize_draft 无错误", errors, [])
    eq("模块 ID", draft["modules"][0]["id"], "M1")
    eq("验收 ID", draft["modules"][0]["acceptance"][0]["id"], "AC-1.1")
    eq("约束 ID", draft["constraints"][0]["id"], "C1")
    eq("不做的事 ID", draft["out_of_scope"][0]["id"], "OOS1")

    bad = raw_draft()
    bad["modules"][0]["acceptance"] = []
    draft2, errors2 = ma.normalize_draft(bad)
    check("缺验收被拦", draft2 is None and errors2, str(errors2))

    bad2 = raw_draft()
    bad2.pop("name")
    draft3, errors3 = ma.normalize_draft(bad2)
    check("缺 name 被拦", draft3 is None and errors3, str(errors3))

    # 纯字符串写法也要能吃
    loose = {"name": "n", "summary": "s",
             "modules": [{"goal": "g", "acceptance": ["a1", "a2"]}]}
    draft4, errors4 = ma.normalize_draft(loose)
    eq("松散写法的验收数", len(draft4["modules"][0]["acceptance"]), 2)


def test_measure():
    good = {"id": "AC-1.1", "text": "到点后 1 秒内发出提醒",
            "measure": "运行 pytest tests/test_timer.py::test_fire，断言 200 且耗时 <1s"}
    eq("合格 measure 过", ma.measure_problem(good), "")

    restate = {"id": "AC-1.1", "text": "页面加载快", "measure": "页面加载快"}
    check("复述被判不合格", "抄了一遍" in ma.measure_problem(restate),
          ma.measure_problem(restate))

    vague = {"id": "AC-1.1", "text": "交互体验", "measure": "体验良好即可"}
    check("空话被判不合格", bool(ma.measure_problem(vague)), ma.measure_problem(vague))

    empty = {"id": "AC-1.1", "text": "能登录", "measure": ""}
    check("空 measure 被判不合格", "验证方式" in ma.measure_problem(empty),
          ma.measure_problem(empty))

    # 有数字+单位，即使带一点形容词也算有落点
    numeric = {"id": "AC-1.1", "text": "点击开始后 0.2 秒内响应",
               "measure": "点击开始按钮，用 curl 打 POST /api/timer/start，返回 200 且耗时 <200ms"}
    eq("带命令/接口的 measure 过", ma.measure_problem(numeric), "")

    # 真实冒烟里被误判的两条（纯 shell 管道 / grep 计数）
    piped = {"id": "AC-3.3", "text": "同一天重复启动只留一条日志",
             "measure": "用同日两条启动记录跑 `cleanup --dry-run` 后，执行 "
                        "`sort out.txt | uniq -d | wc -l` 结果为 0"}
    eq("shell 管道算可执行手段", ma.measure_problem(piped), "")

    grepped = {"id": "AC-5.1", "text": "帮助里能看到 --dry-run",
               "measure": "运行 `cleanup --help` 后 `cleanup --help | grep -c -- '--dry-run'` 输出为 1"}
    eq("grep 计数算可执行手段", ma.measure_problem(grepped), "")

    # 放宽之后仍要拦住「形容词 + 弱证据」
    lazy = {"id": "AC-1.1", "text": "日志清楚",
            "measure": "日志内容清晰合理，人工看一下"}
    check("空话+弱证据仍被拦", bool(ma.measure_problem(lazy)), ma.measure_problem(lazy))


def test_gate():
    draft = make_draft()
    gate = ma.requirements_gate(draft, [])
    check("干净的草案过门禁", gate["ok"], str(gate["blockers"]))
    eq("验收计数", gate["counts"]["acceptance_total"], 1)
    eq("坏验收计数", gate["counts"]["acceptance_bad"], 0)

    open_block = make_comment(draft)
    gate2 = ma.requirements_gate(draft, [open_block])
    check("未关闭 BLOCKING 拦门禁", not gate2["ok"], str(gate2["blockers"]))
    eq("阻断计数", gate2["counts"]["open_blocking"], 1)

    closed = make_comment(draft, cid="C2")
    closed["state"] = "closed"
    check("已关闭批注不拦", ma.requirements_gate(draft, [closed])["ok"])

    draft_bad = make_draft()
    draft_bad["modules"][0]["acceptance"][0]["measure"] = "体验良好"
    gate3 = ma.requirements_gate(draft_bad, [])
    check("空话验收拦门禁", not gate3["ok"] and gate3["counts"]["acceptance_bad"] == 1,
          str(gate3["blockers"]))

    draft_q = make_draft()
    draft_q["open_questions"] = [{"id": "Q1", "question": "提醒失败要不要重试？",
                                  "options": [], "default": ""}]
    gate4 = ma.requirements_gate(draft_q, [])
    check("待确认问题拦门禁",
          not gate4["ok"] and gate4["counts"]["open_questions"] == 1,
          str(gate4["blockers"]))

    draft_d = make_draft()
    draft_d["modules"][0]["acceptance"][0]["text"] = "白名单学生登录成功后返回 200"
    gate5 = ma.requirements_gate(
        draft_d, [], [{"question": "登录方式", "choice": "任意学号+姓名假登录"}])
    check("已确认决策与验收冲突拦门禁",
          not gate5["ok"] and gate5["counts"]["decision_conflict"] == 1,
          str(gate5["blockers"]))
    gate6 = ma.requirements_gate(
        draft_d, [], [{"question": "登录方式", "choice": "白名单学号+姓名登录"}])
    check("一致的已确认决策不拦门禁", gate6["ok"], str(gate6["blockers"]))


def test_patch():
    draft = make_draft()
    err, touched = ma.apply_patch(draft, {"target": "M9", "field": "goal", "new": "x"})
    check("不认识的目标被拒", "不存在" in err, err)

    err2, _ = ma.apply_patch(draft, {"target": "M1", "field": "priority", "new": "P0"})
    check("非白名单字段被拒", "不能改" in err2, err2)

    err3, touched3 = ma.apply_patch(draft, {"target": "AC-1.1", "field": "measure",
                                           "new": "运行 pytest -k test_fire，耗时 <500ms"})
    eq("合法补丁命中目标", touched3, "AC-1.1")
    eq("补丁真的改了字段", draft["modules"][0]["acceptance"][0]["measure"],
       "运行 pytest -k test_fire，耗时 <500ms")

    err4, _ = ma.apply_patch(draft, {"target": "AC-1.1", "field": "measure",
                                     "new": "运行 pytest -k test_fire，耗时 <500ms"})
    check("空补丁被拒", "没有改动" in err4, err4)

    err5, _ = ma.apply_patch(draft, {"target": "M1", "field": "goal", "new": ""})
    check("空值被拒", "空的" in err5, err5)


def test_clean_comment():
    draft = make_draft()
    soft, err = ma._clean_comment({"level": "VETO", "target": "AC-1.1",
                                   "defect": "我觉得不行"}, draft, "reviewer", 1, "C1")
    check("没证据的 VETO 降为 ADVISORY", soft and soft["level"] == "ADVISORY",
          str((soft or {}).get("level")))

    hard, _ = ma._clean_comment({"level": "BLOCKING", "target": "ac-1.1",
                                 "defect": "缺阈值", "missing": "阈值"},
                                draft, "tester", 1, "C2")
    eq("target 大小写被归一", hard["target"], "AC-1.1")

    bad, err2 = ma._clean_comment({"level": "BLOCKING", "target": "AC-9.9",
                                   "defect": "x", "evidence": "y"}, draft, "coder", 1, "C3")
    check("不存在 target 被丢弃", bad is None and "不存在" in err2, err2)

    cold, _ = ma._clean_comment({"level": "ADVISORY", "target": "DOC",
                                 "defect": "范围没写清", "evidence": "x"},
                                draft, "cold_read", 9, "C4")
    eq("冷读强制 BLOCKING", cold["level"], "BLOCKING")


def test_add_comments_dedupe():
    draft = make_draft()
    session = {"_lock": threading.RLock(), "comments": []}
    a = make_comment(draft, cid="C1")
    b = make_comment(draft, cid="C2")   # 同 target + 同 defect
    fresh = ma._add_comments(session, [a, b])
    eq("同 target+defect 去重", len(fresh), 1)
    eq("会话里只留一条", len(session["comments"]), 1)


def test_apply_actions():
    draft = make_draft()
    c1 = make_comment(draft, cid="C1")
    c2 = make_comment(draft, cid="C2", level="ADVISORY", defect="建议补个日志")
    c3 = make_comment(draft, cid="C3", defect="要不要重试得人定")
    c4 = make_comment(draft, cid="C4", level="VETO", defect="这条路走不通",
                      evidence="反例：离线环境拿不到时间")
    comments = [c1, c2, c3, c4]

    log = ma.apply_actions(draft, comments, [
        {"comment": "C1", "action": "accept",
         "patch": {"target": "AC-1.1", "field": "measure", "new": "运行 pytest -k fire"}}])
    check("accept 缺 resolved_how 被拒", any("resolved_how" in x for x in log), str(log))
    eq("缺 resolved_how 时不关闭", c1["state"], "open")

    log2 = ma.apply_actions(draft, comments, [
        {"comment": "C1", "action": "accept", "resolved_how": "把阈值写进验收，测试可断言",
         "patch": {"target": "M1", "field": "priority", "new": "P0"}}])
    check("非法字段/改错地方的补丁被拒",
          any(("拒绝" in x) or ("必须改被批注的那一处" in x) for x in log2), str(log2))
    eq("非法补丁不关闭批注", c1["state"], "open")

    log3 = ma.apply_actions(draft, comments, [
        {"comment": "C1", "action": "accept", "resolved_how": "补了可执行的验证命令",
         "patch": {"target": "AC-1.1", "field": "measure",
                   "new": "运行 pytest -k test_fire，耗时 <1s 且返回 200"}}])
    eq("合法补丁关闭批注", c1["state"], "closed")
    eq("关闭动作类型", c1["close"]["action"], "patch")
    check("收口日志有记录", any("已修" in x for x in log3), str(log3))

    log4 = ma.apply_actions(draft, comments, [{"comment": "C1", "action": "reject"}])
    check("已关闭的批注动作被忽略", any("已经关闭" in x for x in log4), str(log4))

    log5 = ma.apply_actions(draft, comments, [
        {"comment": "C4", "action": "accept", "resolved_how": "我改了范围，应该够了",
         "patch": {"target": "M1", "field": "goal", "new": "换个目标"}}])
    check("VETO 不能被 PM 关闭", any("只有人能处理" in x for x in log5), str(log5))
    eq("VETO 仍 open", c4["state"], "open")

    log6 = ma.apply_actions(draft, comments, [{"comment": "C2", "action": "reject",
                                               "note": "这次不做"}])
    eq("ADVISORY 可以驳回", c2["state"], "rejected")

    before = len(draft.get("open_questions") or [])
    log7 = ma.apply_actions(draft, comments, [{"comment": "C3", "action": "defer",
                                               "note": "要不要重试要人定"}])
    eq("defer 关闭批注", c3["state"], "deferred")
    eq("defer 生成一个待确认问题", len(draft["open_questions"]), before + 1)
    eq("defer 记了问题 ID", c3["close"]["question"], draft["open_questions"][-1]["id"])
    check("defer 日志", any("转人工决策" in x for x in log7), str(log7))


def test_reopen():
    draft = make_draft()
    first = make_comment(draft, cid="C1", defect="第一条")
    first["state"] = "closed"
    second = make_comment(draft, cid="C2", defect="第二条")
    log = []
    ma._reopen_related([first], second, "AC-1.1", log)
    eq("改同一处时旧批注重开", first["state"], "reopened")
    first["state"] = "closed"
    ma._reopen_related([first], second, "AC-1.1", log)
    first["state"] = "closed"
    ma._reopen_related([first], second, "AC-1.1", log)
    eq("重开次数耗尽转 open", first["state"], "open")
    check("耗尽后打上 stuck", first.get("stuck") is True, str(first.get("stuck")))

    untouched = make_comment(draft, cid="C3", defect="第三条")
    untouched["state"] = "closed"
    ma._reopen_related([untouched], second, "M1", [])
    eq("改别处不影响", untouched["state"], "closed")


def test_answer_decisions():
    draft = make_draft()
    c1 = make_comment(draft, cid="C1")
    draft["open_questions"] = [{"id": "Q1", "question": "失败要不要重试",
                                "options": [], "default": "重试 3 次"}]
    decisions = []
    log = ma.answer_decisions(
        draft, [c1],
        [{"id": "C:C1", "choice": "按建议补超时分支"},
         {"id": "Q1", "choice": "重试 3 次，间隔 1 秒"}],
        decisions)
    eq("批注被人工关闭", c1["state"], "closed")
    eq("人工关闭后不 stuck", c1.get("stuck"), False)
    eq("待确认问题被移出", draft["open_questions"], [])
    eq("产生两条决策", len(decisions), 2)
    eq("第一条决策挂在批注上", decisions[0]["question_id"], "C:C1")
    eq("第二条决策挂在问题上", decisions[1]["question_id"], "Q1")
    eq("决策编号", [d["id"] for d in decisions], ["D1", "D2"])
    check("回答日志", len(log) == 2, str(log))

    log2 = ma.answer_decisions(draft, [c1], [{"id": "C:C1", "choice": "再答一次"}], [])
    check("已关闭批注不再接受回答", any("跳过" in x for x in log2), str(log2))
    log3 = ma.answer_decisions(draft, [c1], [{"id": "Q9", "choice": "x"}], [])
    check("不存在的问题被跳过", any("找不到" in x for x in log3), str(log3))


def test_decision_card():
    draft = make_draft()
    c1 = make_comment(draft, cid="C1")
    c2 = make_comment(draft, cid="C2", level="ADVISORY", defect="小建议")
    draft["open_questions"] = [{"id": "Q1", "question": "失败要不要重试",
                                "options": [{"label": "重试", "impact": "更稳"}],
                                "default": "重试"}]
    gate = ma.requirements_gate(draft, [c1, c2])
    card = ma.build_decision_card(draft, [c1, c2], gate)
    ids = [it["id"] for it in card["items"]]
    check("阻断批注进卡片", "C:C1" in ids, str(ids))
    check("ADVISORY 不进卡片", "C:C2" not in ids, str(ids))
    check("待确认问题进卡片", "Q1" in ids, str(ids))
    check("卡片带计数", card["counts"]["acceptance_total"] == 1, str(card["counts"]))
    check("卡片带阻断详情", bool(card["blockers"]), str(card["blockers"]))


def test_render():
    draft = make_draft()
    decisions = [{"id": "D1", "question": "失败要不要重试", "choice": "重试 3 次",
                  "by": "人工", "at": "2026-12-15 10:00:00", "note": ""}]
    gate = ma.requirements_gate(draft, [])
    doc = ma.render_requirements(draft, decisions, gate, version=2)
    eq("渲染出的模块数", len(doc["modules"]), 1)
    eq("需求状态", doc["requirements"]["status"], "frozen")
    eq("需求版本", doc["requirements"]["version"], 2)
    eq("验收总数", doc["requirements"]["acceptance_total"], 1)
    check("正文写了依据", "机器门禁" in doc["body"], doc["body"][:80])
    check("正文带决策", "重试 3 次" in doc["body"], doc["body"][:80])
    check("模块验收带验证方式", "验证：" in doc["modules"][0]["acceptance"][0],
          doc["modules"][0]["acceptance"][0])
    check("草案原文留在元数据里", doc["requirements"]["draft"]["modules"][0]["id"] == "M1")


def test_question_dedupe():
    draft = make_draft()
    c1 = make_comment(draft, cid="C1", defect="缺超时分支")
    c2 = make_comment(draft, cid="C2", defect="缺重试上限")
    ma.apply_actions(draft, [c1, c2], [
        {"comment": "C1", "action": "defer", "kind": "business",
         "note": "超时要不要重试由人定"},
        {"comment": "C2", "action": "defer", "kind": "business", "note": ""}])
    eq("同一处只生成一个问题", len(draft["open_questions"]), 1)
    question = draft["open_questions"][0]
    check("第二个缺陷被并入", "缺重试上限" in question["question"], question["question"])
    eq("两个批注都记来源", question["sources"], ["C1", "C2"])
    eq("默认值取第一条的 note", question["default"], "超时要不要重试由人定")

    draft2 = make_draft()
    tech = make_comment(draft2, cid="C9", defect="缺重试上限（技术细节）")
    errs = []
    ma.apply_actions(draft2, [tech], [{"comment": "C9", "action": "defer"}], errs)
    eq("技术问题不给默认值不许转人工", tech["state"], "open")
    check("技术问题无默认值 defer 记为不合规", len(errs) == 1, str(errs))


def test_simple():
    draft = make_draft()
    check("单模块无接口关键词 → 走精简", ma._is_simple_draft(draft))
    check("out_of_scope 提到同步不算复杂", ma._is_simple_draft(draft))
    heavy = make_draft()
    heavy["modules"][0]["goal"] = "对外提供 HTTP 接口并处理并发"
    check("含接口/并发 → 全量批注", not ma._is_simple_draft(heavy))
    two = make_draft()
    two["modules"].append(dict(two["modules"][0]))
    check("多模块 → 全量批注", not ma._is_simple_draft(two))


def test_gate_empty():
    gate = ma.requirements_gate({}, [])
    eq("空文档不能通过门禁", gate["ok"], False)
    check("原因写明没有验收条款",
          any(b["rule"] == "empty" for b in gate["blockers"]), str(gate["blockers"]))


def contract_draft(api_text):
    raw = raw_draft()
    raw["apis"] = ["GET /api/bookings（成功 200）"]
    raw["modules"][0]["acceptance"] = [{
        "text": api_text,
        "measure": "运行 pytest tests/test_timer.py::test_fire，断言预期状态码",
        "source": "构想：预约列表",
    }]
    draft, errors = ma.normalize_draft(raw)
    assert draft, errors
    return draft


def test_contract_roundtrip_and_conflicts():
    good = contract_draft("调用 GET /api/bookings 返回 200 与列表")
    eq("normalize_draft 保留接口声明", good["apis"],
       ["GET /api/bookings（成功 200）"])
    doc = ma.render_requirements(good, [], {"ok": True, "counts": {}}, 1)
    check("正文写出接口约定章节", "## 接口约定" in doc["body"], doc["body"][:300])
    eq("合规规格契约 0 冲突", contract.spec_contract_problems(doc), [])

    bad_method = contract_draft("调用 POST /api/bookings 返回 201")
    doc2 = ma.render_requirements(bad_method, [], {"ok": True, "counts": {}}, 1)
    problems2 = contract.spec_contract_problems(doc2)
    check("未声明的成功方法被拦",
          any("未允许的方法" in p for p in problems2), str(problems2))

    no_api = contract_draft("调用 GET /api/bookings 返回 200 与列表")
    no_api["apis"] = []
    doc3 = ma.render_requirements(no_api, [], {"ok": True, "counts": {}}, 1)
    problems3 = contract.spec_contract_problems(doc3)
    check("验收引用接口但规格未声明接口时被拦",
          any("没有声明接口路由" in p for p in problems3), str(problems3))

    # 声明后正文里的 300 字截断不能吞掉后段路由/状态码
    long = contract_draft("调用 GET /api/bookings 返回 200 与列表")
    long["modules"][0]["acceptance"][0]["text"] = ("x" * 320) + " GET /api/bookings 返回 200"
    doc4 = ma.render_requirements(long, [], {"ok": True, "counts": {}}, 1)
    check("长验收仍保留完整路由与状态码",
          "GET /api/bookings 返回 200" in doc4["body"], doc4["body"][-400:])


def test_contract_parser_ignores_status_negative_wording():
    # 接口声明括号里的错误状态说明（如“教室不存在 404”）不是否定声明，
    # 不能因此把整条路由从已声明路由里吞掉，否则会误报“规格未声明”。
    draft = contract_draft("调用 POST /api/reservations 返回 201")
    draft["apis"] = [
        "POST /api/reservations（成功 201；参数不合法 400；教室不存在 404；"
        "时段冲突 409；未登录 401）",
        "POST /api/reservations/cancel（成功 200；预约不存在 404；"
        "非本人 403；已取消 409；未登录 401）",
    ]
    doc = ma.render_requirements(draft, [], {"ok": True, "counts": {}}, 1)
    eq("带‘不存在’错误说明的接口声明能被识别",
       contract.spec_contract_problems(doc), [])

    # 真正的否定声明仍不能当作已声明路由。
    negative = contract_draft("调用 POST /api/ghost 返回 201")
    negative["apis"] = [
        "GET /api/bookings（成功 200）",
        "不提供 POST /api/ghost（该接口不做）",
    ]
    doc2 = ma.render_requirements(negative, [], {"ok": True, "counts": {}}, 1)
    problems = contract.spec_contract_problems(doc2)
    check("否定声明仍不算已声明路由",
          any("/api/ghost" in p and ("未声明" in p or "没有声明接口路由" in p)
              for p in problems), str(problems))


def test_settle_repairs_contract_before_done():
    draft = contract_draft("调用 POST /api/bookings 返回 201")
    revised = contract_draft("调用 GET /api/bookings 返回 200 与列表")
    revised["apis"] = ["GET /api/bookings（成功 200）",
                       "POST /api/bookings（成功 201）"]
    gate = ma.requirements_gate(draft, [])
    check("测试草案先通过门禁", gate.get("ok"), str(gate.get("blockers")))

    manager = ma.PlanManager(None, object(), emitter=lambda *a, **k: None)
    calls = []
    manager._repair_contract = lambda session, cur, problems: (
        calls.append(list(problems)) or revised)
    session = {"id": "PL-contract", "draft": draft, "comments": [],
               "decisions": [], "minutes": [], "human_notes": [],
               "reopen_history": [], "requirements_version": 1,
               "status": "running", "stage": "", "error": None}
    manager._settle(session, gate)
    eq("契约冲突回传 AI 修订一次", len(calls), 1)
    eq("修复到 0 冲突后才完成", session.get("status"), "done")
    eq("完成会话不残留契约问题", session.get("contract_problems"), [])
    check("冻结正文包含修订后的接口声明",
          "POST /api/bookings" in (session.get("requirements") or {}).get("body", ""))

    unresolved = contract_draft("调用 POST /api/bookings 返回 201")
    manager2 = ma.PlanManager(None, object(), emitter=lambda *a, **k: None)
    manager2._repair_contract = lambda session, cur, problems: None
    session2 = {"id": "PL-contract-2", "draft": unresolved, "comments": [],
                "decisions": [], "minutes": [], "human_notes": [],
                "reopen_history": [], "requirements_version": 1,
                "status": "running", "stage": "", "error": None}
    manager2._settle(session2, ma.requirements_gate(unresolved, []))
    eq("修不好时不能置为完成", session2.get("status"), "needs_decision")
    problems = session2.get("contract_problems") or []
    check("未解决契约冲突仍保留", bool(problems), str(problems))
    card = session2.get("decision_card") or {}
    check("决策卡包含契约冲突项",
          any(it.get("kind") == "contract" for it in card.get("items") or []),
          str(card.get("items")))

    # 契约修好了但把门禁弄坏：也不能直接 done
    broken = contract_draft("调用 GET /api/bookings 返回 200 与列表")
    broken["modules"][0]["acceptance"][0]["measure"] = "先这样"
    gate_bad = ma.requirements_gate(broken, [])
    check("测试草案的门禁确实失败", not gate_bad.get("ok"),
          str(gate_bad.get("blockers")))
    manager3 = ma.PlanManager(None, object(), emitter=lambda *a, **k: None)
    manager3._repair_contract = lambda session, cur, problems: broken
    session3 = {"id": "PL-contract-3", "draft": draft, "comments": [],
                "decisions": [], "minutes": [], "human_notes": [],
                "reopen_history": [], "requirements_version": 1,
                "status": "running", "stage": "", "error": None}
    manager3._settle(session3, gate)
    eq("修复后门禁失败不能置为完成", session3.get("status"), "needs_decision")
    eq("门禁失败且契约无冲突时不残留契约问题",
       session3.get("contract_problems"), [])
    card3 = session3.get("decision_card") or {}
    check("决策卡保留门禁阻塞项",
          any(b.get("rule") == "measure" for b in card3.get("blockers") or []),
          str(card3.get("blockers")))
    check("门禁失败时不显示为可冻结",
          "可冻结" not in session3.get("stage", ""), session3.get("stage", ""))


def test_resume_requirements_triggers_gate_repair():
    raw = raw_draft()
    raw["modules"][0]["acceptance"][0]["measure"] = "页面看起来正常，用户能用就行"
    draft, errors = ma.normalize_draft(raw)
    assert draft, errors
    manager = ma.PlanManager(None, object())
    calls = []
    manager._close = lambda s, d, label=None: calls.append("close")
    manager._gate_repair = lambda s, d: calls.append("repair")
    manager._settle = lambda s, g: calls.append("settle")
    session = {"id": "PL-test", "draft": draft, "comments": [],
               "human_notes": ["请修改验证方式"], "requirements": None,
               "status": "running", "stage": "", "error": None,
               "reopen_history": [], "requirements_version": 1}
    manager._resume_requirements(session)
    eq("人工介入后依次收口、门禁修复、结算", calls,
       ["close", "repair", "settle"])
    eq("人工介入不把会话置为错误", session.get("status"), "running")


def main():
    for fn in (test_normalize_draft, test_measure, test_gate, test_gate_empty,
               test_patch, test_clean_comment, test_add_comments_dedupe,
               test_apply_actions, test_reopen, test_answer_decisions,
               test_decision_card, test_question_dedupe, test_render, test_simple,
               test_contract_roundtrip_and_conflicts,
               test_contract_parser_ignores_status_negative_wording,
               test_settle_repairs_contract_before_done,
               test_resume_requirements_triggers_gate_repair):
        try:
            fn()
        except Exception as exc:  # noqa: BLE001
            FAILED.append("%s 抛异常：%r" % (fn.__name__, exc))
    print("通过 %d 项" % len(PASSED))
    if FAILED:
        print("失败 %d 项：" % len(FAILED))
        for line in FAILED:
            print("  - " + line)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
