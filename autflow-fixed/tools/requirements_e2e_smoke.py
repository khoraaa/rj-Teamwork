# -*- coding: utf-8 -*-
"""冒烟：POST /api/specs/discuss 后轮询，打印阶段、批注、门禁、决策卡。

    python -X utf8 tools/_smoke_requirements.py "构想文本" [超时秒数]
"""
import json
import sys
import time
import urllib.request

BASE = "http://127.0.0.1:8010"


def post(path, body):
    req = urllib.request.Request(BASE + path, data=json.dumps(body).encode("utf-8"),
                                 headers={"Content-Type": "application/json"},
                                 method="POST")
    with urllib.request.urlopen(req, timeout=60) as r:
        return json.loads(r.read().decode("utf-8"))


def get(path):
    with urllib.request.urlopen(BASE + path, timeout=60) as r:
        return json.loads(r.read().decode("utf-8"))


IDEA = ("给命令行清理工具加一个 --dry-run 开关：开启后只打印将要删除的文件清单和总大小，"
        "不真正删除任何文件；关闭时保持现在的行为。要求：清单按文件大小降序；"
        "总大小用人类可读单位；有文件被跳过时说明原因；退出码在干跑模式下恒为 0。")


def main():
    idea = sys.argv[1] if len(sys.argv) > 1 else IDEA
    limit = int(sys.argv[2]) if len(sys.argv) > 2 else 420
    started = post("/api/specs/discuss",
                   {"idea": idea, "max_rounds": 2, "template": "default"})
    sid = started.get("sid") or (started.get("session") or {}).get("id")
    print("sid=%s" % sid)
    if not sid:
        print(json.dumps(started, ensure_ascii=False)[:600])
        return 1
    with open("smoke_sid.txt", "w", encoding="utf-8") as fh:
        fh.write(sid)

    seen = None
    last_minutes = 0
    t0 = time.time()
    session = {}
    while time.time() - t0 < limit:
        time.sleep(3)
        try:
            session = get("/api/plan/" + sid)["session"]
        except Exception as exc:  # noqa: BLE001
            print("轮询失败：%r" % (exc,))
            continue
        minutes = session.get("minutes") or []
        for m in minutes[last_minutes:]:
            print("  [%s|%s] %s" % (m.get("kind"), m.get("role") or "-",
                                    (m.get("content") or "")[:110].replace("\n", " ")))
        last_minutes = len(minutes)
        if session.get("stage") != seen:
            seen = session.get("stage")
            print("阶段：%s" % (seen or ""))
        if session.get("status") != "running":
            break

    comments = session.get("comments") or []
    by_level = {}
    for c in comments:
        by_level[c.get("level")] = by_level.get(c.get("level"), 0) + 1
    gate = session.get("gate") or {}
    print("=" * 70)
    print("status=%s stage=%s" % (session.get("status"), session.get("stage")))
    print("批注 %d 条 %s" % (len(comments), by_level))
    for c in comments:
        print("  %s %s %s %s" % (c.get("id"), c.get("level"), c.get("target"),
                                 (c.get("defect") or "")[:90]))
    print("门禁=%s" % json.dumps({
        "ok": gate.get("ok"), "counts": gate.get("counts"),
        "blockers": [b.get("detail", "")[:80] for b in (gate.get("blockers") or [])][:6]
    }, ensure_ascii=False))
    draft = session.get("draft") or {}
    print("草案：%s 个模块 / %s 条验收" % (
        len(draft.get("modules") or []),
        sum(len(m.get("acceptance") or []) for m in (draft.get("modules") or []))))
    card = session.get("decision_card") or {}
    print("决策卡 %d 项：%s" % (len(card.get("items") or []),
                                [i.get("id") for i in (card.get("items") or [])]))
    print("usage=%s" % json.dumps(session.get("usage") or {}, ensure_ascii=False))
    print("trace：")
    for line in session.get("trace") or []:
        print("  - " + str(line)[:160])
    with open("smoke_session.json", "w", encoding="utf-8") as fh:
        json.dump(session, fh, ensure_ascii=False, indent=2)
    return 0 if session.get("status") != "error" else 1


if __name__ == "__main__":
    sys.exit(main())
