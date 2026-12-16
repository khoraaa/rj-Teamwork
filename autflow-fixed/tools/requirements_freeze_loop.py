# -*- coding: utf-8 -*-
"""闭环检查：决策卡 → 三绿 → 冻结进规格库 → 重开降 stale。

    python -X utf8 tools/_loop_check.py [sid]
"""
import json
import os
import sys
import time
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
BASE = "http://127.0.0.1:8010"
sid = sys.argv[1] if len(sys.argv) > 1 else ""
if not sid:
    with open(os.path.join(ROOT, "smoke_sid.txt"), "r", encoding="utf-8") as fh:
        sid = fh.read().strip()


def call(method, path, body=None):
    data = json.dumps(body or {}).encode("utf-8") if method != "GET" else None
    req = urllib.request.Request(BASE + path, data=data,
                                 headers={"Content-Type": "application/json"},
                                 method=method)
    try:
        with urllib.request.urlopen(req, timeout=120) as r:
            return json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        return json.loads(e.read().decode("utf-8"))


def show(label, ok, extra=""):
    print("%-28s %s %s" % (label, "PASS" if ok else "FAIL", extra))


s = call("GET", "/api/plan/" + sid).get("session") or {}
print("sid=%s status=%s stage=%s" % (sid, s.get("status"), s.get("stage")))
cards = (s.get("decision_card") or {}).get("items") or []
print("决策卡 %d 项：%s" % (len(cards), [c.get("id") for c in cards]))

r = call("POST", "/api/plan/%s/decide" % sid, {"accept_defaults": True})
print("accept_defaults →", r.get("message"))
time.sleep(1)
r2 = call("POST", "/api/plan/%s/decide" % sid,
          {"accept_risk": True, "note": "冒烟验证：接受剩余风险"})
print("accept_risk →", r2.get("message"))

s = (r2.get("session") or {}).get("session") or call("GET", "/api/plan/" + sid).get("session") or {}
gate = s.get("gate") or {}
show("门禁三绿", bool(gate.get("ok")), json.dumps(gate.get("counts") or {}, ensure_ascii=False))

if not gate.get("ok"):
    print("门禁未通过，停止：", json.dumps(gate.get("blockers") or [], ensure_ascii=False)[:400])
    sys.exit(1)

frozen = call("POST", "/api/plan/" + sid, {})
print("冻结 →", frozen.get("message"))
spec = frozen.get("spec") or {}
req = spec.get("requirements") or {}
show("规格 requirements.status=frozen", req.get("status") == "frozen",
     "version=%s id=%s" % (req.get("version"), spec.get("id")))

spec_id = spec.get("id") or ""
if spec_id:
    opened = call("POST", "/api/specs/%s/reopen" % spec_id, {"reason": "冒烟：重开验证"})
    after = (opened.get("spec") or {}).get("requirements") or {}
    show("重开后 status=stale", after.get("status") == "stale",
         "reopened=%s history=%s" % (after.get("reopened_at"), len(after.get("reopen_history") or [])))
