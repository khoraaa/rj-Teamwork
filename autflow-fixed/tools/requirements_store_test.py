# -*- coding: utf-8 -*-
"""规格库侧的需求元数据回归：冻结保留、被改降级、重开、白名单。

    python -X utf8 tools/requirements_store_test.py
"""
import json
import os
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)

import server as srv  # noqa: E402

PASSED = []
FAILED = []


def check(name, cond, detail=""):
    if cond:
        PASSED.append(name)
    else:
        FAILED.append("%s%s" % (name, ("：" + detail) if detail else ""))


def eq(name, got, want):
    check(name, got == want, "得到 %r，期望 %r" % (got, want))


def frozen_meta(version=1, status="frozen"):
    return {"status": status, "version": version, "gate": "machine_precheck",
            "frozen_at": "2026-12-15 10:00:00", "frozen_by": "AI 讨论 + 人工决策",
            "decisions": [{"id": "D1", "question": "要不要重试", "choice": "重试 3 次",
                           "by": "人工", "at": "2026-12-15 09:59:00", "note": ""}],
            "acceptance_total": 1, "gate_counts": {"open_blocking": 0,
                                                   "acceptance_total": 1,
                                                   "acceptance_bad": 0,
                                                   "open_questions": 0},
            "reopen_history": [], "draft": {"modules": [{"id": "M1"}]},
            "unknown_field": "应被丢掉"}


def body(name="计时提醒", summary="给运维用的到点提醒", version=1, status="frozen"):
    return {"name": name, "summary": summary,
            "body": "# 计时提醒\n\n到点提醒。",
            "modules": [{"id": "M1", "name": "计时内核", "goal": "到点发出提醒",
                         "priority": "P0", "acceptance": ["到点后 1 秒内发出提醒；验证：pytest"]}],
            "constraints": ["单机可跑"],
            "requirements": frozen_meta(version, status)}


def main():
    tmp = tempfile.mkdtemp(prefix="spec-store-")
    path = os.path.join(tmp, "specs.json")
    store = srv.SpecStore(path)

    spec = store.create(body())
    check("创建后带需求元数据", bool(spec.get("requirements")), str(spec.keys()))
    eq("状态是 frozen", spec["requirements"]["status"], "frozen")
    check("未知字段被丢", "unknown_field" not in spec["requirements"],
          str(spec["requirements"].keys()))
    check("草案原文保留", spec["requirements"]["draft"]["modules"][0]["id"] == "M1")

    listed = [x for x in store.list() if x["id"] == spec["id"]][0]
    eq("list 暴露状态", listed.get("requirements_status"), "frozen")
    eq("list 暴露版本", listed.get("requirements_version"), 1)

    # 表单保存不带 requirements：冻结记录不能丢
    kept = store.update(spec["id"], {"name": "计时提醒", "summary": "给运维用的到点提醒",
                                     "body": "# 计时提醒\n\n到点提醒。",
                                     "modules": body()["modules"],
                                     "constraints": ["单机可跑"]})[0]
    check("保存不清空冻结记录", bool(kept.get("requirements")), str(kept.get("keys")))
    eq("内容没变仍 frozen", kept["requirements"]["status"], "frozen")
    eq("版本没被降", kept["requirements"]["version"], 1)

    # 改了已冻结的内容：降级 stale 并记一条
    edited = store.update(spec["id"], {"name": "计时提醒", "summary": "改了范围：加多机同步",
                                       "body": "# 计时提醒\n\n改过。",
                                       "modules": body()["modules"],
                                       "constraints": ["单机可跑"]})[0]
    eq("内容改了降为 stale", edited["requirements"]["status"], "stale")
    check("降级写了原因", bool(edited["requirements"]["reopen_history"]),
          str(edited["requirements"]["reopen_history"]))

    # stale 不能再重开
    _, err = store.reopen_requirements(spec["id"], "再开一次")
    check("stale 不允许再重开", err is not None and "待重开" in err, str(err))

    # 重新冻结一版，再走人工重开
    again = store.update(spec["id"], body(summary="又改回来", version=2))[0]
    eq("重新冻结版本", again["requirements"]["version"], 2)
    opened, err2 = store.reopen_requirements(spec["id"], "验收阈值写错了，要改 0.5 秒")
    check("冻结版可以重开", opened is not None and err2 is None, str(err2))
    eq("重开后状态", opened["requirements"]["status"], "stale")
    eq("重开记一条决策", opened["requirements"]["decisions"][-1]["id"], "R1")
    check("重开原因进历史", any("验收阈值" in x for x in opened["requirements"]["reopen_history"]),
          str(opened["requirements"]["reopen_history"]))
    check("重开增加 revision", opened["revision"] > again["revision"],
          "%r vs %r" % (opened.get("revision"), again.get("revision")))

    # 不是从需求讨论来的规格，不给重开
    plain = store.create({"name": "手写规格", "summary": "人写的", "body": "正文",
                          "modules": [], "constraints": []})
    _, err3 = store.reopen_requirements(plain["id"], "x")
    check("手写规格不可重开", err3 is not None and "不是从需求讨论" in err3, str(err3))

    # 白名单：非法 status 直接丢弃
    eq("非法状态被丢", srv._norm_requirements_meta({"status": "weird"}), None)
    eq("非对象被丢", srv._norm_requirements_meta("frozen"), None)
    meta = srv._norm_requirements_meta(frozen_meta())
    eq("旧字段保留", meta["edited_at"], "")

    with open(path, "r", encoding="utf-8") as fh:
        on_disk = json.load(fh)
    check("落盘含需求元数据",
          bool(on_disk[spec["id"]].get("requirements")))

    print("通过 %d 项" % len(PASSED))
    if FAILED:
        print("失败 %d 项：" % len(FAILED))
        for line in FAILED:
            print("  - " + line)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
