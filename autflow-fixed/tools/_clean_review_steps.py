"""一次性数据修复：清掉阶段4（评审）任务上残留的子步骤。

代码侧 `_steps_for()` 的 review 分支已显式 return []，但存量数据
（run_state.json / workflows.json / runs.json）里的评审任务仍带着
「核对：…」子步骤，前端画布因此还会显示「子步骤（N）」。

用法：
    python tools/_clean_review_steps.py            # 只报告，不写盘
    python tools/_clean_review_steps.py --apply    # 写盘（需先停服务）
"""
import io
import json
import os
import sys

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA = os.path.join(BASE, "data")


def _load(path):
    with io.open(path, encoding="utf-8") as f:
        return json.load(f)


def _dump(path, data, compact):
    tmp = path + ".tmp"
    with io.open(tmp, "w", encoding="utf-8") as f:
        if compact:
            json.dump(data, f, ensure_ascii=False)
        else:
            json.dump(data, f, ensure_ascii=False, indent=2)
        f.write("\n")
    os.replace(tmp, path)


def _is_review(task):
    kind = str(task.get("kind") or "").strip()
    title = str(task.get("title") or "")
    return kind == "review" or (not kind and title.endswith("评审"))


def _strip_tasks(tasks, where, report):
    n = 0
    for t in tasks or []:
        if not isinstance(t, dict) or not _is_review(t):
            continue
        steps = t.get("steps")
        if isinstance(steps, list) and steps:
            n += len(steps)
            t["steps"] = []
            report.append("%s %s「%s」清掉 %d 条子步骤" % (where, t.get("id"), t.get("title"), len(steps)))
    return n


def clean_run_state(report, apply):
    path = os.path.join(DATA, "run_state.json")
    if not os.path.exists(path):
        return 0
    raw = _load(path)
    run = raw.get("run") if isinstance(raw.get("run"), dict) else raw
    total = _strip_tasks(run.get("tasks"), "run_state.tasks", report)
    definition = run.get("definition") or {}
    total += _strip_tasks(definition.get("tasks"), "run_state.definition", report)
    # 节点上缓存的分步状态也一并清空，避免画布读到旧的步骤名。
    by_id = {}
    for t in run.get("tasks") or []:
        if isinstance(t, dict) and t.get("id"):
            by_id[t["id"]] = t
    for nid, node in (run.get("nodes") or {}).items():
        if not isinstance(node, dict):
            continue
        task = by_id.get(node.get("task_id")) or {}
        if _is_review(task) and node.get("steps_state"):
            node["steps_state"] = []
            report.append("run_state.nodes[%s] 清空 steps_state" % nid)
    if total and apply:
        _dump(path, raw, compact=True)
    return total


def clean_runs(report, apply):
    path = os.path.join(DATA, "runs.json")
    if not os.path.exists(path):
        return 0
    raw = _load(path)
    total = 0
    if isinstance(raw, list):
        runs = raw
    elif isinstance(raw, dict) and isinstance(raw.get("runs"), list):
        runs = raw["runs"]
    else:
        runs = list((raw or {}).values()) if isinstance(raw, dict) else []
    for run in runs or []:
        if not isinstance(run, dict):
            continue
        rid = run.get("id") or ""
        total += _strip_tasks(run.get("tasks"), "runs[%s].tasks" % rid, report)
        total += _strip_tasks((run.get("definition") or {}).get("tasks"),
                              "runs[%s].definition" % rid, report)
    if total and apply:
        _dump(path, raw, compact=True)
    return total


def clean_workflows(report, apply):
    path = os.path.join(DATA, "workflows.json")
    if not os.path.exists(path):
        return 0
    raw = _load(path)
    total = 0
    items = raw.items() if isinstance(raw, dict) else []
    for wid, wf in items:
        if not isinstance(wf, dict):
            continue
        total += _strip_tasks(wf.get("tasks"), "workflows[%s].tasks" % wid, report)
        total += _strip_tasks((wf.get("draft") or {}).get("tasks"),
                              "workflows[%s].draft" % wid, report)
    if total and apply:
        _dump(path, raw, compact=False)
    return total


def main():
    apply = "--apply" in sys.argv
    report = []
    total = 0
    total += clean_run_state(report, apply)
    total += clean_runs(report, apply)
    total += clean_workflows(report, apply)
    for line in report:
        print(line)
    print("共清掉 %d 条评审子步骤%s" % (total, "" if apply else "（未写盘，加 --apply 生效）"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
