# -*- coding: utf-8 -*-
"""生成「里程碑视图」效果预览（单文件 HTML + 内联 SVG）。

用途：在不改动现有应用的前提下，用真实的 data/workflows.json 草稿数据，
按方案里的聚合规则渲染一张目标画布，供对比评审。

聚合规则（与方案文档一致）：
  1) 模块阶段任务（编码/测试/评审）→ 按模块依赖波次聚合：每波 ≤4 个模块的同类任务
  2) 设计阶段任务（每模块 1 条）→ 合并为 1 个「模块设计包」
  3) 模板收尾链路（质量门/回归/修复/合并/集成测试）→ 合并为 1 个「验收闭环」
  4) 其余节点（start/pm/审批/安全评审/交付/end）保持独立
运行：python tools/gen_milestone_preview.py
"""
import json, io, math, os, collections

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SRC = os.path.join(ROOT, "data", "workflows.json")
OUT = os.path.join(ROOT, "preview", "milestone-preview.html")

NW, NH = 200, 62
PHASE_PAD, PHASE_GAP, ROW_GAP = 18, 32, 38
PAD = 44
PHASES = ["设计", "编码", "测试", "评审", "交付"]
PHASE_COLOR = {"设计": "#0ea5e9", "编码": "#2563eb", "测试": "#14b8a6", "评审": "#a855f7", "交付": "#64748b"}
KIND_COLOR = {"design": "#0ea5e9", "implementation": "#2563eb", "verification": "#14b8a6",
              "review": "#a855f7", "integration": "#f59e0b", "delivery": "#64748b",
              "foundation": "#64748b", "approval": "#d97706", "gate": "#ef4444"}
ROLE_LABEL = {"pm": "产品经理", "architect": "架构师", "coder": "开发者", "tester": "测试",
              "reviewer": "评审", "qa": "质量", "human": "人工", "system": "系统", "module": "模块"}

# 收尾链路合并名单（名称精确匹配）
GATE_BUNDLE = ["质量门判定", "回归测试", "针对性修复与重构", "合并验证", "集成测试执行与结果汇总"]
# 全局节点固定归列
GLOBAL_PHASE = {
    "需求输入": "设计", "需求分析与拆分": "设计", "需求与任务确认": "设计",
    "架构与接口设计": "设计", "技术方案评审": "设计", "工程骨架与环境搭建": "设计",
    "验收闭环": "测试", "测试结果审核": "测试",
    "安全与合规评审": "评审",
    "交付清单与上线说明": "交付", "交付审核": "交付", "交付完成": "交付",
}
MAX_WAVES = 4
# 只有当「模块×阶段」塔足够密时才值得聚合；否则聚合反而制造 '1/1 任务' 噪声
MIN_MODULES_FOR_TOWER = 6
MIN_TASKS_FOR_TOWER = 20


def load_draft():
    d = json.load(io.open(SRC, encoding="utf-8"))
    best = None
    for k, v in d.items():
        cand = v.get("draft") or (v.get("versions") or [{}])[-1]
        wf = cand.get("definition", cand)
        n = len(wf.get("nodes") or [])
        if best is None or n > best[1]:
            best = (wf, n, k)
    return best[0], best[2]


def module_waves(wf):
    tasks = wf.get("tasks") or []
    task_mod = {t["id"]: (t.get("module_id") or t.get("module") or "") for t in tasks}
    mods = [m for m in dict.fromkeys(task_mod.values()) if m]
    adj = {m: [] for m in mods}
    indeg = {m: 0 for m in mods}
    for t in tasks:
        m = task_mod.get(t["id"], "")
        if m not in adj:
            continue
        for dep in t.get("depends_on") or []:
            dm = task_mod.get(dep, "")
            if dm and dm != m and dm in adj and m not in adj[dm]:
                adj[dm].append(m)
                indeg[m] += 1
    rank = {m: 0 for m in mods}
    deg = dict(indeg)
    q = [m for m in mods if deg[m] == 0]
    order = []
    while q:
        c = q.pop(0)
        order.append(c)
        for nx in adj[c]:
            deg[nx] -= 1
            if deg[nx] == 0:
                q.append(nx)
    for m in order:
        for nx in adj[m]:
            rank[nx] = max(rank[nx], rank[m] + 1)
    # 波次 = 显示分桶（不是并发保证）：
    #   1) 先按模块依赖 rank 排序，保证桶内/桶间的先后顺序有意义；
    #   2) 再把有序列表切成 ≤MAX_WAVES 个等长块。
    # 旧实现按 batch 在「同一 rank」内切，rank 层数多时会出 14 个波次（MAX_WAVES 失效）；
    # 而 wf_login_001 的模块其实全是 rank 0（没有任何跨模块依赖），旧实现的 4 个波次
    # 纯粹是 14÷4 的等分，不是依赖推导出来的——所以这里必须用「排序后等分」。
    n_waves = max(1, min(MAX_WAVES, len(mods)))
    size = int(math.ceil(len(mods) / float(n_waves))) if mods else 1
    ordered = sorted(mods, key=lambda m: (rank[m], mods.index(m)))
    wave_of = {m: min(n_waves - 1, i // size) for i, m in enumerate(ordered)}
    tower_ok = len(mods) >= MIN_MODULES_FOR_TOWER and len(tasks) >= MIN_TASKS_FOR_TOWER
    return wave_of, task_mod, tower_ok


def gate_bundle_ids(nodes):
    """结构化识别收尾闭环，不依赖中文节点名。

    规则：从 type == 'condition' 的门节点出发，沿出边 BFS 其后代，
    遇到 approval 节点（人工审核边界）即停止扩张；把门 + 已访问集合作为闭环。
    比按名字精确匹配 '质量门判定/回归测试/...' 稳健：改名、换语言都不会失效。
    """
    ntype = {n["id"]: n.get("type") for n in nodes}
    npart = {n["id"]: n.get("part") for n in nodes}
    out = collections.defaultdict(list)
    for n in nodes:
        for d in n.get("deps") or []:
            out[d].append(n["id"])           # deps 是「上游 → 我」的反向边
    ids = set()
    for n in nodes:
        if n.get("type") != "condition":
            continue
        seen, stack = set(), [n["id"]]
        while stack:
            cur = stack.pop()
            if cur in seen:
                continue
            seen.add(cur)
            for nx in out.get(cur, []):
                # 边界：人工审批节点，以及评审类节点（part=review / 安全合规等），
                # 它们本身是里程碑，不能被卷进闭环里消失
                if ntype.get(nx) == "approval" or npart.get(nx) == "review":
                    continue
                stack.append(nx)
        if len(seen) > 1:
            ids |= seen
    return ids


def build(wf):
    wave_of, task_mod, tower_ok = module_waves(wf)
    tasks = {t["id"]: t for t in wf.get("tasks") or []}
    nodes = wf.get("nodes") or []
    to_view, view, groups = {}, [], collections.OrderedDict()
    gate_ids = gate_bundle_ids(nodes)

    def ensure(key, phase, name, kind, hint=""):
        if key not in groups:
            g = {"id": key, "type": "milestone", "role": "module", "name": name,
                 "phase": phase, "kind": kind, "children": [], "tasks": [], "hint": hint}
            groups[key] = g
            view.append(g)
        return groups[key]

    for n in nodes:
        t = tasks.get(n.get("task_id") or "")
        mod = task_mod.get(t["id"], "") if t else ""
        phase = (t or {}).get("phase") or ""
        if t and tower_ok and mod in wave_of:
            if phase == "设计":
                g = ensure("BUNDLE_DESIGN", "设计", "模块设计包", "design")
            else:
                w = wave_of[mod]
                g = ensure("W%d_%s" % (w, phase), phase, "第%d波 · %s" % (w + 1, phase),
                           (t.get("kind") or ""))
            g["children"].append(n["id"])
            g["tasks"].append(t["id"])
            to_view[n["id"]] = g["id"]
            continue
        name = n.get("name") or ""
        if n["id"] in gate_ids or name in GATE_BUNDLE:
            g = ensure("BUNDLE_GATE", "测试", "验收闭环", "gate",
                       "质量门 · 回归 · 修复 · 合并 · 集成")
            g["children"].append(n["id"])
            to_view[n["id"]] = g["id"]
            continue
        g = ensure(n["id"], GLOBAL_PHASE.get(name, phase or "设计"), name,
                   "approval" if n.get("type") == "approval" else
                   ("gate" if n.get("type") == "condition" else
                    ("start" if n.get("type") == "start" else
                     ("end" if n.get("type") == "end" else (t.get("kind") if t else "")))))
        g["children"].append(n["id"])
        if t:
            g["tasks"].append(t["id"])
        to_view[n["id"]] = g["id"]

    for g in view:
        if g["id"] == "BUNDLE_DESIGN":
            mods = [tasks[t].get("module") or "" for t in g["tasks"]]
            mods = list(dict.fromkeys([m for m in mods if m]))
            g["name"] = "模块设计包"
            g["hint"] = "%d 个模块" % len(mods)
        if g["id"] == "BUNDLE_GATE":
            g["hint"] = "质量门→回归→修复→合并→集成"
        if g.get("tasks") and g["id"].startswith("W"):
            mods = list(dict.fromkeys([tasks[t].get("module") or "" for t in g["tasks"]
                                       if tasks[t].get("module")]))
            g["hint"] = "、".join(mods[:2]) + ("等%d个" % len(mods) if len(mods) > 2 else "")
        g["total"] = max(1, len(g["tasks"]))
        g["done"] = 0

    edges, seen = [], set()
    for e in wf.get("edges") or []:
        a, b = to_view.get(e["source"]), to_view.get(e["target"])
        if not a or not b or a == b:
            continue
        k = (a, b)
        if k in seen:
            continue
        seen.add(k)
        edges.append({"source": a, "target": b, "label": e.get("label")})
    return view, edges, tasks


def rank_map(view, edges):
    inc = collections.defaultdict(list)
    for e in edges:
        inc[e["target"]].append(e["source"])
    rank, order = {}, []

    def r(nid, seen=()):
        if nid in rank:
            return rank[nid]
        if nid in seen:
            return 0
        prev = [r(s, seen + (nid,)) for s in inc[nid]]
        rank[nid] = (max(prev) + 1) if prev else 0
        order.append(nid)
        return rank[nid]
    for n in view:
        r(n["id"])
    return rank


def edge_path(s, t):
    sx, sy = s[0] + NW / 2, s[1] + NH
    tx, ty = t[0] + NW / 2, t[1]
    dy = max(30, (ty - sy) * 0.42)
    return "M %.1f %.1f C %.1f %.1f, %.1f %.1f, %.1f %.1f" % (sx, sy, sx, sy + dy, tx, ty - dy, tx, ty - 4)


def esc(s):
    return (s or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def truncate(s, n):
    s = s or ""
    return s if len(s) <= n else s[:n] + "…"


def render(wf):
    view, edges, tasks = build(wf)
    rank = rank_map(view, edges)
    cols = collections.defaultdict(list)
    for n in view:
        cols[PHASES.index(n["phase"])].append(n)

    pos, rowstep = {}, NH + ROW_GAP
    maxrows = 1
    for ci, items in sorted(cols.items()):
        # 列内：start 最先；其余按拓扑 rank；同 rank 里程碑按波次
        def keyf(n):
            return (0 if n.get("kind") == "start" else 1,
                    rank[n["id"]],
                    n["name"])
        items.sort(key=keyf)
        maxrows = max(maxrows, len(items))
        for ri, n in enumerate(items):
            pos[n["id"]] = (PAD + ci * (NW + PHASE_PAD * 2 + PHASE_GAP) + PHASE_PAD,
                            PAD + 46 + ri * rowstep)
    world_w = PAD * 2 + 5 * (NW + PHASE_PAD * 2 + PHASE_GAP)
    world_h = PAD * 2 + 46 + (maxrows - 1) * rowstep + NH + 40

    parts = []
    parts.append('<svg xmlns="http://www.w3.org/2000/svg" width="%d" height="%d" viewBox="0 0 %d %d">'
                 % (world_w, world_h, world_w, world_h))
    parts.append('<defs><marker id="ar" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="6" '
                 'markerHeight="6" orient="auto-start-reverse"><path d="M0,0 L10,5 L0,10 z" '
                 'fill="#cbd5e1"/></marker></defs>')
    parts.append('<g id="phases">')
    for ci in range(5):
        items = cols.get(ci) or []
        if not items:
            continue
        ys = [pos[n["id"]][1] for n in items]
        top, bot = min(ys) - 40, max(ys) + NH + PHASE_PAD
        x = PAD + ci * (NW + PHASE_PAD * 2 + PHASE_GAP)
        c = PHASE_COLOR[PHASES[ci]]
        total_tasks = sum(len(n.get("children") or []) for n in items)
        parts.append('<rect x="%d" y="%.1f" width="%d" height="%.1f" rx="16" fill="%s" '
                     'fill-opacity="0.05" stroke="%s" stroke-opacity="0.55" stroke-width="1.5" '
                     'stroke-dasharray="6 4"/>' % (x, top, NW + PHASE_PAD * 2, bot - top, c, c))
        label = "阶段%d · %s · %d项任务" % (ci + 1, PHASES[ci], total_tasks)
        parts.append('<text x="%d" y="%.1f" font-size="12" fill="%s" font-weight="600">%s</text>'
                     % (x + 12, top + 22, c, esc(label)))
    parts.append('</g><g id="edges">')
    for e in edges:
        s, t = pos.get(e["source"]), pos.get(e["target"])
        if not s or not t:
            continue
        parts.append('<path d="%s" fill="none" stroke="#cbd5e1" stroke-width="1.3" '
                     'marker-end="url(#ar)"/>' % edge_path(s, t))
    parts.append('</g><g id="nodes">')
    for n in view:
        x, y = pos[n["id"]]
        kind = n.get("kind") or ""
        bar = {"start": "#16a34a", "end": "#0ea5e9", "approval": "#d97706",
               "gate": "#ef4444"}.get(kind) or KIND_COLOR.get(kind, "#64748b")
        dash = ' stroke-dasharray="5 3"' if kind == "approval" else ""
        parts.append('<g transform="translate(%d,%.1f)">' % (x, y))
        parts.append('<rect x="0" y="0" width="%d" height="%d" rx="12" fill="#fff" stroke="%s" '
                     'stroke-width="1.4"%s/>' % (NW, NH, bar, dash))
        parts.append('<rect x="0" y="9" width="4" height="%d" rx="2" fill="%s"/>' % (NH - 18, bar))
        parts.append('<text x="14" y="25" font-size="13" fill="#0f172a" font-weight="600">%s</text>'
                     % esc(truncate(n.get("name"), 12)))
        is_bundle = n["id"].startswith(("W", "BUNDLE"))
        if is_bundle:
            parts.append('<text x="14" y="43" font-size="11" fill="#64748b">%s</text>'
                         % esc(truncate(n.get("hint") or "", 16)))
            parts.append('<text x="%d" y="%d" font-size="12" fill="%s" text-anchor="end" '
                         'font-weight="600">%d/%d 任务</text>'
                         % (NW - 12, NH - 8, bar, n["done"], n["total"]))
        else:
            parts.append('<text x="14" y="43" font-size="11" fill="#64748b">%s</text>'
                         % esc(truncate(n.get("hint") or n["id"], 18)))
            parts.append('<text x="%d" y="%d" font-size="11" fill="#94a3b8" text-anchor="end">等待</text>'
                         % (NW - 12, NH - 8))
        parts.append('</g>')
    parts.append('</g></svg>')
    return "".join(parts), len(view), len(edges), maxrows


def main():
    wf, wid = load_draft()
    svg, ncount, ecount, maxrows = render(wf)
    os.makedirs(os.path.dirname(OUT), exist_ok=True)
    html = """<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">
<title>里程碑视图预览 · %s</title>
<style>
 body{margin:0;background:#f7f9fc;font-family:"Microsoft YaHei","PingFang SC",system-ui,sans-serif}
 .wrap{padding:18px 22px}
 h1{font-size:16px;margin:0 0 4px;color:#0f172a}
 p.sub{margin:0 0 14px;font-size:12px;color:#64748b}
 .card{background:#fff;border:1px solid #e2e8f0;border-radius:14px;padding:10px;overflow:auto}
</style></head><body><div class="wrap">
<h1>里程碑视图预览（模块 × 阶段 → 波次 × 阶段 聚合）</h1>
<p class="sub">数据源 data/workflows.json 草稿 · 原 %d 节点 → 聚合后 %d 节点 / %d 条边 · 单列最多 %d 行 · 仅用于方案对比，未改动应用</p>
<div class="card">%s</div></div></body></html>""" % (
        wid, len(wf.get("nodes") or []), ncount, ecount, maxrows, svg)
    io.open(OUT, "w", encoding="utf-8").write(html)
    print("written:", OUT)
    print("nodes:", len(wf.get("nodes") or []), "->", ncount, "edges ->", ecount, "maxrows", maxrows)


if __name__ == "__main__":
    main()
