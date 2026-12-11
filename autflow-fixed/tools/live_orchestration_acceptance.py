#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""AutoFlow 真实 API 全流程验收。

验证链路：
设计规格 -> PM Agent 分割 -> DAG 编排 -> 真实模型生成代码 -> 测试审查与执行
-> AI 评审 -> 人工审批 -> 交付 SUCCESS。

本脚本只使用 Python 标准库。它连接已经启动的 AutoFlow 服务，不会读取或打印
API Key。完整运行会重置当前运行并替换当前工作流草稿，因此需要 --yes 或人工确认。

只检查环境（不改工作流）：
    python tools/live_orchestration_acceptance.py --preflight

执行完整验收：
    python tools/live_orchestration_acceptance.py --yes

继续当前已经启动的验收（不会重新导入规格）：
    python tools/live_orchestration_acceptance.py --resume
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import sys
import time
import traceback
import urllib.error
import urllib.request


HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
DEFAULT_SPEC = os.path.join(HERE, "fixtures", "live-api-test-sdd.md")
TERMINAL = {"SUCCESS", "FAILED", "CANCELLED"}
ACTIVE = {"RUNNING", "PAUSED", "WAITING_HUMAN", "WAITING_REVIEW", "RECONCILING"}


class AcceptanceError(RuntimeError):
    """带有可读现场的验收失败。"""


class ApiClient:
    def __init__(self, base: str, timeout: int = 60):
        self.base = base.rstrip("/")
        self.timeout = timeout

    def call(self, path: str, body=None, method: str | None = None, timeout=None):
        raw = None
        if body is not None:
            raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
        request = urllib.request.Request(
            self.base + path,
            data=raw,
            headers={"Content-Type": "application/json; charset=utf-8"},
            method=method or ("POST" if raw is not None else "GET"),
        )
        try:
            with urllib.request.urlopen(request, timeout=timeout or self.timeout) as response:
                text = response.read().decode("utf-8", "replace")
                return response.status, json.loads(text or "{}")
        except urllib.error.HTTPError as exc:
            text = exc.read().decode("utf-8", "replace")
            try:
                payload = json.loads(text or "{}")
            except ValueError:
                payload = {"message": text}
            return exc.code, payload
        except urllib.error.URLError as exc:
            raise AcceptanceError(
                "无法连接 AutoFlow：%s。请先运行 start.bat，并确认地址是 %s"
                % (exc.reason, self.base)
            ) from exc

    def require(self, path: str, body=None, method: str | None = None, timeout=None):
        status, payload = self.call(path, body, method, timeout)
        if status < 200 or status >= 300 or payload.get("ok") is False:
            message = payload.get("message") or payload.get("error") or str(payload)
            raise AcceptanceError("%s %s 失败（HTTP %s）：%s" % (
                method or ("POST" if body is not None else "GET"),
                path, status, message,
            ))
        return payload


class LiveOrchestrationAcceptance:
    def __init__(self, args):
        self.args = args
        self.api = ApiClient(args.base)
        self.checks = []
        self.run_id = ""
        self.spec_id = ""
        self.last_state = None
        self.started_at = time.time()
        stamp = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
        self.out_dir = os.path.abspath(args.out or os.path.join(
            ROOT, "acceptance-results", "live-" + stamp))

    def check(self, condition, label, detail=""):
        passed = bool(condition)
        self.checks.append({"passed": passed, "label": label, "detail": detail})
        suffix = ("：" + detail) if detail else ""
        print(("  [通过] " if passed else "  [失败] ") + label + suffix, flush=True)
        if not passed:
            raise AcceptanceError(label + suffix)
        return passed

    @staticmethod
    def nodes(state):
        return state.get("nodes") or []

    @staticmethod
    def run(state):
        return state.get("run") or {}

    def preflight(self, probe=True):
        print("\n[1/7] 检查服务、真实执行开关和模型配置")
        health = self.api.require("/api/health", timeout=5)
        self.check(health.get("ok"), "AutoFlow 服务健康")

        agents = self.api.require("/api/agents")
        self.check(agents.get("local_code_execution") is True,
                   "已开启本机真实代码执行")
        settings = agents.get("settings") or {}
        self.check(settings.get("active") is True,
                   "当前主模型已配置并启用")
        if probe:
            probe_result = self.api.require("/api/settings/probe", {}, timeout=120)
            probe_data = probe_result.get("probe") or {}
            model = str(probe_data.get("model") or settings.get("model") or "已配置模型")
            self.check(probe_result.get("ok"), "模型连接探针成功", model)
        return agents

    def reset_current_run(self):
        state = self.api.require("/api/state")
        status = self.run(state).get("status") or "UNKNOWN"
        if status in ACTIVE:
            print("  当前运行状态为 %s，将终止该运行并开始独立验收。" % status)
        self.api.require("/api/run/reset", {})
        self.check(True, "当前运行已重置")

    def attach_current_run(self):
        print("\n[2/7] 继续当前真实模型运行")
        state = self.api.require("/api/state")
        run = self.run(state)
        self.run_id = str(run.get("run_id") or "")
        self.spec_id = str(run.get("spec_id") or "")
        self.last_state = state
        self.check(bool(self.run_id), "当前存在可继续的运行", self.run_id)
        self.check(run.get("status") in ACTIVE,
                   "当前运行仍处于可继续状态", str(run.get("status")))
        self.check(run.get("mode") == "llm" and run.get("agent") == "llm",
                   "当前运行使用真实模型", "%s / %s" %
                   (run.get("mode"), run.get("agent")))

    def import_spec(self):
        print("\n[2/7] 导入并解析设计规格")
        if not os.path.isfile(self.args.spec):
            raise AcceptanceError("找不到设计规格：%s" % self.args.spec)
        with open(self.args.spec, encoding="utf-8") as stream:
            source = stream.read()
        self.check(len(source.strip()) > 500, "设计规格不是空文件",
                   "%d 个字符" % len(source))

        imported = self.api.require("/api/specs/import", {
            "name": "TaskFlow Mini - 真实 API 全流程验收",
            "text": source,
        })
        spec = imported.get("spec") or {}
        modules = spec.get("modules") or []
        self.check(len(modules) >= 3, "规格解析出模块", "%d 个模块" % len(modules))
        acceptance = [item for module in modules for item in (module.get("acceptance") or [])]
        self.check(bool(acceptance), "规格解析出验收条款", "%d 条" % len(acceptance))

        saved = self.api.require("/api/specs", {
            "name": spec.get("name") or "TaskFlow Mini",
            "summary": spec.get("summary") or "",
            "body": spec.get("body") or source,
            "modules": modules,
            "constraints": spec.get("constraints") or [],
        })
        self.spec_id = str((saved.get("spec") or {}).get("id") or "")
        self.check(bool(self.spec_id), "设计规格已保存", self.spec_id)

    def decompose(self):
        print("\n[3/7] 调用 PM Agent 分割任务")
        result = self.api.require("/api/specs/%s/decompose" % self.spec_id, {})
        tasks = result.get("tasks") or []
        self.check(len(tasks) >= 10, "PM 已分割出任务", "%d 条任务" % len(tasks))
        missing = [task.get("id") for task in tasks
                   if not task.get("title") or not task.get("acceptance")]
        self.check(not missing, "每个任务都有名称和验收条款",
                   "缺失任务：%s" % (missing[:5] or "无"))
        kinds = {str(task.get("kind") or "") for task in tasks}
        self.check({"implementation", "verification", "review"} <= kinds,
                   "任务覆盖实现、测试和评审", "、".join(sorted(kinds)))
        return tasks

    def plan(self, tasks):
        print("\n[4/7] 生成并校验 DAG 编排")
        planned = self.api.require("/api/specs/%s/plan" % self.spec_id,
                                   {"template": "default"})
        self.check(planned.get("ok"), "任务编排成功")
        editor = self.api.require("/api/editor")
        definition = ((editor.get("draft") or {}).get("definition") or {})
        nodes = definition.get("nodes") or []
        task_nodes = [node for node in nodes if node.get("task_id")]
        self.check(len(task_nodes) == len(tasks), "每条 PM 任务都对应画布节点",
                   "任务 %d，任务节点 %d" % (len(tasks), len(task_nodes)))
        self.check(all(node.get("acceptance") for node in task_nodes),
                   "所有任务节点都带验收条款")
        validated = self.api.require("/api/validate", {"workflow": definition})
        self.check(validated.get("valid"), "DAG 无环且依赖合法",
                   json.dumps(validated.get("errors") or [], ensure_ascii=False))
        return definition

    def start(self):
        print("\n[5/7] 使用真实模型启动运行")
        configured = self.api.require("/api/config", {
            "speed": self.args.speed,
            "demo": False,
            "qa_mode": "pass",
            "fail_mode": "off",
            "agent": "llm",
        })
        self.check(configured.get("ok"), "已关闭演示和故障注入，并切换到真实模型")
        started = self.api.require("/api/run/start", {
            "speed": self.args.speed,
            "demo": False,
            "qa_mode": "pass",
            "review_policy": "off",
            "ai_review": "on",
        })
        self.run_id = str(started.get("run_id") or "")
        self.check(bool(self.run_id), "工作流已启动", self.run_id)

    @staticmethod
    def review_report(node):
        return node.get("ai_report") or node.get("output") or {}

    @staticmethod
    def blocking_findings(report):
        blocking = report.get("blocking")
        if isinstance(blocking, bool):
            if not blocking:
                return []
            return ["评审报告标记 blocking=true"]
        if isinstance(blocking, list):
            return [str(item) for item in blocking if item]
        if isinstance(blocking, str) and blocking.strip():
            return [blocking.strip()]
        findings = report.get("findings") or []
        return [str(item.get("message") or item.get("title") or item)
                for item in findings if isinstance(item, dict)
                and str(item.get("severity") or "").lower() in
                {"critical", "blocker", "严重", "阻断"}]

    def approve_waiting_nodes(self, state):
        """只放行证据满足要求的节点；真实失败绝不自动跳过。"""
        for node in self.nodes(state):
            node_id = str(node.get("id") or "")
            status = node.get("status")
            kind = str(node.get("kind") or "")
            name = str(node.get("name") or node_id)

            if status == "WAITING_REVIEW" and kind == "verification":
                phase = str(node.get("test_phase") or "")
                if phase != "review":
                    raise AcceptanceError(
                        "测试节点 %s 进入未知审查阶段：%s" % (name, phase or "空"))
                payload = self.api.require("/api/nodes/%s/test-review" % node_id)
                tests = (payload.get("tests") or payload.get("files")
                         or payload.get("code") or node.get("test_files") or [])
                if not tests:
                    raise AcceptanceError("测试节点 %s 没有生成测试代码，拒绝放行" % name)
                self.api.require("/api/nodes/%s/test-review" % node_id, {
                    "decision": "approve",
                    "comment": "真实 API 自动验收：测试代码存在，允许执行",
                })
                print("  [审查] 已放行测试代码：%s" % name, flush=True)
                continue

            if status == "WAITING_REVIEW":
                report = self.review_report(node)
                if kind == "review" or report.get("verdict"):
                    blocking = self.blocking_findings(report)
                    verdict = str(report.get("verdict") or "").lower()
                    if verdict == "fail" or blocking:
                        raise AcceptanceError(
                            "AI 评审 %s 存在阻断项，不能自动通过：%s" %
                            (name, "；".join(blocking[:5]) or verdict))
                self.api.require("/api/nodes/%s/review_approve" % node_id, {
                    "comment": "真实 API 自动验收：无阻断项，审核通过",
                    "by": "live_orchestration_acceptance.py",
                })
                print("  [审查] 已通过无阻断评审：%s" % name, flush=True)
                continue

            if status == "WAITING_HUMAN" and node.get("type") == "approval":
                self.api.require("/api/nodes/%s/approval" % node_id, {
                    "decision": "approve",
                    "comment": "真实 API 自动验收审批",
                })
                print("  [审批] 已批准：%s" % name, flush=True)
                continue

            if status == "WAITING_HUMAN":
                message = node.get("message") or node.get("error") or "需要人工处理"
                logs = node.get("logs") or []
                log_text = " | ".join(str(x) for x in logs[-8:])
                lowered = log_text.lower()
                if ("http 402" in lowered or "insufficient balance" in lowered
                        or "e-quota" in lowered):
                    raise AcceptanceError(
                        "模型账户余额不足（HTTP 402）。请充值、增加额度或在右上角切换"
                        "可用模型，然后对节点 %s 点击重试；这不是代码错误。" % name)
                raise AcceptanceError(
                    "节点 %s 因真实错误转人工，测试停止：%s\n最后日志：%s" %
                    (name, message, " | ".join(str(x) for x in logs[-5:])))

            if status == "UNCERTAIN":
                raise AcceptanceError("节点 %s 状态不确定，需要先核对崩溃恢复现场" % name)

    def progress_line(self, state):
        nodes = self.nodes(state)
        counts = {}
        for node in nodes:
            key = str(node.get("status") or "UNKNOWN")
            counts[key] = counts.get(key, 0) + 1
        active_names = [str(node.get("name") or node.get("id")) for node in nodes
                        if node.get("status") in
                        {"RUNNING", "WAITING_REVIEW", "WAITING_HUMAN", "FAILED"}]
        return "run=%s | %s | 当前：%s" % (
            self.run(state).get("status"),
            " ".join("%s=%s" % item for item in sorted(counts.items())),
            "、".join(active_names[:4]) or "等待调度",
        )

    def wait_for_delivery(self):
        print("\n[6/7] 等待编码、测试、评审和交付")
        deadline = time.time() + self.args.timeout
        last_line = ""
        while time.time() < deadline:
            state = self.api.require("/api/state")
            self.last_state = state
            run = self.run(state)
            if self.run_id and run.get("run_id") != self.run_id:
                raise AcceptanceError("当前 Run ID 发生变化，可能有人在页面启动了另一轮运行")
            line = self.progress_line(state)
            if line != last_line:
                print("  " + line, flush=True)
                last_line = line

            status = str(run.get("status") or "")
            if status in TERMINAL:
                return state
            self.approve_waiting_nodes(state)
            time.sleep(self.args.poll)
        raise AcceptanceError(
            "等待交付超时（%d 秒）。最后现场：%s" %
            (self.args.timeout, self.progress_line(self.last_state or {})))

    def validate_delivery(self, state):
        print("\n[7/7] 校验真实产物、测试报告、AI 评审和交付状态")
        run = self.run(state)
        self.check(run.get("status") == "SUCCESS", "工作流最终到达 SUCCESS",
                   str(run.get("failure_reason") or run.get("status")))
        self.check(run.get("mode") == "llm" and run.get("agent") == "llm",
                   "本次运行确实使用真实模型", "%s / %s" %
                   (run.get("mode"), run.get("agent")))

        nodes = self.nodes(state)
        bad = ["%s:%s" % (node.get("id"), node.get("status")) for node in nodes
               if node.get("status") in {"FAILED", "CANCELLED", "UNCERTAIN"}]
        self.check(not bad, "没有失败、取消或不确定节点", "、".join(bad) or "无")

        verification = [node for node in nodes if node.get("kind") == "verification"]
        self.check(bool(verification), "编排中存在测试节点", "%d 个" % len(verification))
        invalid_tests = []
        for node in verification:
            output = node.get("output") or {}
            total = int(output.get("total") or 0)
            passed = int(output.get("passed") or 0)
            failed = int(output.get("failed") or 0)
            report_path = output.get("test_report_path") or node.get("test_report_path")
            if total <= 0 or passed != total or failed != 0 or not report_path:
                invalid_tests.append(str(node.get("id")))
        self.check(not invalid_tests, "所有测试节点都有全绿的结构化报告",
                   "异常节点：%s" % (invalid_tests or "无"))

        reviews = [node for node in nodes if node.get("kind") == "review"]
        self.check(bool(reviews), "编排中存在 AI 评审节点", "%d 个" % len(reviews))
        invalid_reviews = []
        for node in reviews:
            report = self.review_report(node)
            reviewed = report.get("reviewed") or {}
            if (not report.get("verdict") or self.blocking_findings(report)
                    or not (reviewed.get("files") or reviewed.get("nodes"))):
                invalid_reviews.append(str(node.get("id")))
        self.check(not invalid_reviews, "AI 评审读取了真实文件且没有阻断项",
                   "异常节点：%s" % (invalid_reviews or "无"))

        files = self.api.require("/api/runs/%s/files" % self.run_id)
        listed = files.get("files") or []
        code_files = [item for item in listed
                      if str(item.get("path") or "").endswith((".py", ".js", ".ts"))
                      and int(item.get("bytes") or 0) > 0]
        self.check(bool(code_files), "运行工作区存在真实非空源码",
                   "%d 个代码文件" % len(code_files))

        end_nodes = [node for node in nodes if node.get("type") == "end"]
        self.check(end_nodes and all(node.get("status") == "SUCCESS" for node in end_nodes),
                   "交付结束节点完成")

    def write_report(self, error=""):
        os.makedirs(self.out_dir, exist_ok=True)
        state = self.last_state or {}
        passed = not error and all(item["passed"] for item in self.checks)
        report = {
            "status": "PASS" if passed else "FAIL",
            "base_url": self.args.base,
            "run_id": self.run_id,
            "spec_id": self.spec_id,
            "duration_seconds": round(time.time() - self.started_at, 2),
            "error": error,
            "checks": self.checks,
            "run": self.run(state),
            "nodes": [{
                "id": node.get("id"),
                "name": node.get("name"),
                "kind": node.get("kind"),
                "status": node.get("status"),
                "message": node.get("message"),
                "error": node.get("error"),
                "logs_tail": (node.get("logs") or [])[-10:],
            } for node in self.nodes(state)],
        }
        json_path = os.path.join(self.out_dir, "report.json")
        with open(json_path, "w", encoding="utf-8") as stream:
            json.dump(report, stream, ensure_ascii=False, indent=2)
        md_path = os.path.join(self.out_dir, "summary.md")
        with open(md_path, "w", encoding="utf-8") as stream:
            stream.write("# AutoFlow 真实 API 编排验收\n\n")
            stream.write("- 结果：**%s**\n" % report["status"])
            stream.write("- Run ID：`%s`\n" % (self.run_id or "未启动"))
            stream.write("- Spec ID：`%s`\n" % (self.spec_id or "未创建"))
            stream.write("- 用时：%.2f 秒\n" % report["duration_seconds"])
            if error:
                stream.write("- 失败原因：%s\n" % error.replace("\n", " "))
            stream.write("\n| 检查项 | 结果 | 说明 |\n|---|---:|---|\n")
            for item in self.checks:
                stream.write("| %s | %s | %s |\n" % (
                    item["label"].replace("|", "\\|"),
                    "PASS" if item["passed"] else "FAIL",
                    str(item["detail"]).replace("|", "\\|").replace("\n", " "),
                ))
        return md_path

    def execute(self):
        self.preflight(probe=not self.args.skip_probe)
        if self.args.preflight:
            print("\n预检查通过：服务、真实执行开关和模型连接均正常。")
            return
        if self.args.resume:
            self.attach_current_run()
        else:
            self.reset_current_run()
            self.import_spec()
            tasks = self.decompose()
            self.plan(tasks)
            self.start()
        state = self.wait_for_delivery()
        self.validate_delivery(state)


def confirm_destructive_run(args):
    if args.preflight or args.resume or args.yes:
        return
    print("本测试会重置当前运行、导入测试规格并替换当前工作流草稿。")
    print("它还会调用已配置的真实模型，可能产生 API 费用。")
    answer = input("输入 RUN 才继续：").strip()
    if answer != "RUN":
        raise AcceptanceError("用户取消测试")


def parse_args():
    parser = argparse.ArgumentParser(description="AutoFlow 真实 API 编排全流程验收")
    parser.add_argument("--base", default="http://127.0.0.1:8010",
                        help="AutoFlow 地址，默认 http://127.0.0.1:8010")
    parser.add_argument("--spec", default=DEFAULT_SPEC,
                        help="要导入的 SDD Markdown 文件")
    parser.add_argument("--timeout", type=int, default=3600,
                        help="等待整条流程完成的最长秒数，默认 3600")
    parser.add_argument("--poll", type=float, default=1.0,
                        help="状态轮询间隔秒数，默认 1")
    parser.add_argument("--speed", type=float, default=8.0,
                        help="编排调度速度，默认 8")
    parser.add_argument("--out", default="", help="报告目录")
    parser.add_argument("--preflight", action="store_true",
                        help="只检查服务、真实执行开关和模型连接，不启动工作流")
    parser.add_argument("--resume", action="store_true",
                        help="继续并验收当前运行，不重置、不重新导入规格")
    parser.add_argument("--skip-probe", action="store_true",
                        help="跳过真实模型连接探针")
    parser.add_argument("--yes", action="store_true",
                        help="确认重置当前运行并执行完整验收")
    return parser.parse_args()


def main():
    args = parse_args()
    runner = LiveOrchestrationAcceptance(args)
    error = ""
    try:
        confirm_destructive_run(args)
        runner.execute()
    except (AcceptanceError, KeyboardInterrupt) as exc:
        error = str(exc) or "测试被中断"
        print("\n[验收失败] " + error, file=sys.stderr)
    except Exception as exc:  # 保留堆栈，平台自身异常不能被误报成普通业务失败
        error = "%s: %s" % (type(exc).__name__, exc)
        traceback.print_exc()
    report_path = runner.write_report(error)
    if error:
        print("失败报告：" + report_path)
        return 1
    if args.preflight:
        print("预检查报告：" + report_path)
    else:
        print("\n[验收通过] 设计规格到交付的真实模型流程完整跑通。")
        print("验收报告：" + report_path)
    return 0


if __name__ == "__main__":
    sys.exit(main())
