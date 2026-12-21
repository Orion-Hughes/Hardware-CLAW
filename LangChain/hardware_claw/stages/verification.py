"""Tool-driven whole-project engineering review and optional legacy test planner."""
import asyncio
import json
import time
import uuid
from pathlib import Path
from langchain.agents import create_agent
from langchain.agents.middleware import ModelCallLimitMiddleware, ToolCallLimitMiddleware
from langchain_core.messages import HumanMessage
from langchain.agents.middleware.types import hook_config
from .. import limits
from ..contracts.simulation_mcp import CI_QUOTA_NOTICE
from ..coordinator.contracts import StageResult
from ..coordinator.store import WorkflowError
from ..projects.service import atomic_json
from ..validation.files import strict_json
from ..tools.verification_tools import make_verification_tools
from .common import StageTrace
from .verification_context import planning_context
from .verification_records import render_plan, validate_saved_plan
from .verification_workbench import VerificationWorkbench
from .review_closeout import BUDGET_STOPS, write_partial_review

ROOT = Path(__file__).resolve().parents[2]
SIMULATION_EXECUTION_ENABLED = False


def parse_json(raw):
    """Compatibility parser for existing recorded JSON artifacts; rejects duplicate keys."""
    text = raw.strip()
    if text.startswith("```") and text.endswith("```"):
        text = "\n".join(text.splitlines()[1:-1])
    return strict_json(text)


class VerificationTrace(StageTrace):
    def __init__(self, coordinator, folder):
        super().__init__(coordinator, role="verification", report_name="__no_report_tool__")
        self.folder = folder

    def record_message(self, msg):
        super().record_message(msg)
        if msg.usage_metadata is None:
            self.coordinator.stop_model_calls(WorkflowError("USAGE_MISSING", "提供方未返回用量，停止后续模型和业务工具调用。"))
        if sum(u.get("total_tokens", 0) for u in self.usage if u) >= limits.VERIFICATION_TOTAL_TOKENS:
            self.coordinator.stop_model_calls(WorkflowError("VERIFICATION_TOKEN_BUDGET", "验收阶段已报告token达到上限。"))

    def metrics(self):
        return super().metrics() | {
            "tool_requests": sum(len(e.get("tool_calls", [])) for e in self.events if e["kind"] == "model"),
            "tool_schema_rejections": sum(e["kind"] == "tool_validation_feedback" for e in self.events),
            "responses_with_reported_usage": sum(u is not None for u in self.usage),
            "missing_usage_responses": sum(u is None for u in self.usage),
            "resource_batches": sum(e["kind"] == "tool" and e.get("name") == "read_verification_resources"
                                    for e in self.events),
            "resource_text_characters": sum(e["result"].get("data", {}).get("text_characters", 0)
                for e in self.events if e["kind"] == "tool" and e.get("name") == "read_verification_resources"),
        }

    async def awrap_model_call(self, request, handler):
        self.coordinator.check_budget()
        number = self.attempts + 1
        messages = ([request.system_message] if request.system_message else []) + list(request.messages)
        atomic_json(self.folder / f"request-{number:03d}.json", {
            "messages": [m.model_dump(mode="json") for m in messages],
            "tools": [{"name": t.name, "schema": t.args_schema.model_json_schema()}
                      if hasattr(t, "args_schema") else t for t in request.tools],
            "message_characters": sum(len(json.dumps(m.model_dump(mode="json"), ensure_ascii=False)) for m in messages),
        })
        before, started = len(self.events), time.monotonic()
        try:
            return await super().awrap_model_call(request, handler)
        finally:
            atomic_json(self.folder / f"response-{number:03d}.json", {
                "events": self.events[before:], "elapsed_seconds": round(time.monotonic() - started, 3),
            })


class VerificationPlanningExecutor:
    planning_only = True

    def __init__(self, model, coordinator, emit=None):
        self.model, self.coordinator, self.emit = model, coordinator, emit

    async def __call__(self, request):
        c = self.coordinator
        ident = uuid.uuid4().hex
        folder = c.project.meta / "verification_plans" / ident
        folder.mkdir(parents=True, exist_ok=False)
        trace = VerificationTrace(c, folder)
        workbench, error, report = None, None, None
        if self.emit:
            await self.emit("stage_start", {"stage": "verification", "mode": "tool_planning_only", "run_id": ident})
        try:
            async with asyncio.timeout(limits.VERIFICATION_TIMEOUT_SECONDS):
                context = planning_context(c, request, enforce_size_limit=False)
                atomic_json(folder / "context.json", context)
                atomic_json(folder / "input-checks.json", context["input_checks"])
                workbench = VerificationWorkbench(c, request, folder, context)
                tools = make_verification_tools(workbench, trace)
                prompt = (ROOT / "prompts/verification.md").read_text("utf8")
                graph = create_agent(self.model, tools=tools, system_prompt=prompt,
                    middleware=[trace,
                        ModelCallLimitMiddleware(run_limit=limits.VERIFICATION_MODEL_CALLS, exit_behavior="error"),
                        ToolCallLimitMiddleware(run_limit=limits.VERIFICATION_TOOL_CALLS, exit_behavior="error")])
                bootstrap = {k: request.get(k) for k in ("objective", "user_request", "project_id", "expected_project_version")}
                bootstrap["mode"] = "planning_only; inspect_project一次获取需求与能力，再按需批量读取资料"
                await graph.ainvoke({"messages": [HumanMessage(content=json.dumps(bootstrap, ensure_ascii=False))]},
                                    config={"recursion_limit": limits.VERIFICATION_GRAPH_STEPS})
                c.check_budget()
                workbench.guard()
                if workbench.record is None:
                    raise WorkflowError("PLAN_NOT_SUBMITTED", "Agent未通过submit_review提交有效计划，保留草稿与工具错误。")
                record = workbench.record
                report = StageResult(status="completed", summary=(
                    f"工具驱动规划完成：{len(record['compiled'])}用例，{len(record['gaps'])}覆盖缺口；未仿真、未验收。"),
                    project_version=context["project_version"], verification_plan_ref=ident,
                    decisions=[str(folder / "plan.md")])
                if self.emit:
                    await self.emit("verification_plan", {"path": str(folder / "plan.md"), "plan_ref": ident,
                        "execution_performed": False, "cases": len(record["compiled"]), "gaps": len(record["gaps"])})
        except asyncio.CancelledError:
            error = "CANCELLED"
            report = StageResult(status="cancelled", summary="验收规划已取消，草稿和证据保留。")
            raise
        except Exception as exc:
            stop = c.model_stop_reason
            error = stop.code if stop is not None else getattr(exc, "code", type(exc).__name__)
            report = StageResult(status="blocked", summary=f"工具驱动规划未完成：{error}；未执行仿真。",
                                 blockers=[error])
            atomic_json(folder / "failure.json", {"code": error, "message": str(exc)})
        finally:
            metrics = trace.metrics()
            atomic_json(folder / "metrics.json", metrics)
            atomic_json(folder / "events.json", trace.events)
            report = report or StageResult(status="failed", summary="未返回规划结果。")
            detail_id = uuid.uuid4().hex
            report.detail_ref = detail_id
            detail = {"run_id": detail_id, "kind": "verification_detail",
                      "stage_run_id": request["run_id"], "path": str(folder),
                      "mode": "tool_agent", "metrics": metrics, "events": trace.events, "error_code": error}
            with c.store.connect() as con:
                c.store.save_record(con, c.task_id, detail)
            if self.emit:
                await self.emit("stage_summary", metrics | {"status": report.status, "detail_ref": detail_id})
        return report.model_dump()


class ProjectReviewTrace(VerificationTrace):
    def __init__(self, coordinator, folder, workbench):
        super().__init__(coordinator, folder)
        self.workbench = workbench

    async def awrap_model_call(self, request, handler):
        if self.attempts >= limits.VERIFICATION_MODEL_CALLS:
            raise WorkflowError("REVIEW_STAGE_LIMIT", "审查节点共用的模型调用额度已用尽。")
        number = self.attempts + 1
        response = await super().awrap_model_call(request, handler)
        self.workbench.simulation.confirm_image_inputs(request.messages, number)
        return response

    @hook_config(can_jump_to=["end"])
    async def abefore_model(self, state, runtime):
        if self.workbench.record is not None:
            return {"jump_to": "end"}

    def metrics(self):
        metrics = super().metrics()
        metrics["resource_batches"] = sum(
            e["kind"] == "tool" and e.get("name") == "read_review_resources" for e in self.events)
        metrics["resource_text_characters"] = sum(e["result"].get("data", {}).get("text_characters", 0)
            for e in self.events if e["kind"] == "tool" and e.get("name") == "read_review_resources")
        metrics["images_delivered"] = len(self.workbench.simulation.image_deliveries)
        return metrics

    def finish_at_budget(self, error):
        """Finalize a valid current draft only if no pending change or experiment is discarded."""
        from ..contracts.project_review import SubmitProjectReviewInput
        from pydantic import ValidationError
        bench, c = self.workbench, self.coordinator
        if error.code not in BUDGET_STOPS:
            return False
        state = c.store.load(c.task_id)
        if (state["active_run"] != bench.request["run_id"] or state["project_id"] != bench.context["project_id"]
                or state["usage"]["missing_usage_responses"] or bench.simulation.active is not None
                or bench.static_screening or not any(e.get("node") == "functional"
                    for e in self.events if e["kind"] == "review_node_start")):
            return False
        bench.guard_revision(writing=bench.record is None)
        if bench.record is None:
            last = next((e for e in reversed(self.events) if e["kind"] == "model"), {})
            calls = last.get("tool_calls", [])
            if last.get("invalid_tool_calls"):
                return False
            if len(calls) == 1 and calls[0]["name"] == "submit_project_review":
                try:
                    summary = SubmitProjectReviewInput.model_validate(calls[0]["args"]).summary
                except ValidationError:
                    return False
            elif all(call["name"] in {"inspect_project", "read_review_resources", "check_project_review"}
                     for call in calls):
                summary = "达到预算；程序按已登记的审查项生成终稿，未追加观测或修改。"
            else:
                return False
            if not bench.check()["valid"]:
                return False
            bench.submit(summary)
        self.events.append({"kind": "budget_closeout", "code": error.code,
                            "review_report_ref": bench.record["run_id"], "extra_model_calls": 0})
        return True


class VerificationExecutor:
    """Agent3 reviews engineering and scoped runtime evidence; never edits source."""
    review_only = True
    planning_only = False

    def __init__(self, model, coordinator, emit=None, *, simulation_policy=None):
        from .review_simulation import SimulationPolicy
        self.model, self.coordinator, self.emit = model, coordinator, emit
        self.simulation_policy = simulation_policy or SimulationPolicy()

    async def __call__(self, request):
        from .project_review_context import review_context
        from .project_review_workbench import ProjectReviewWorkbench
        from .review_graph import review_graph
        c = self.coordinator
        folder = c.project.meta / "reviews" / uuid.uuid4().hex
        folder.mkdir(parents=True, exist_ok=False)
        trace, error, report, bench = VerificationTrace(c, folder), None, None, None
        partial = None
        try:
            if self.emit:
                await self.emit("stage_start", {"stage": "verification", "mode": "project_review", "run_id": folder.name})
            async with asyncio.timeout(limits.VERIFICATION_TIMEOUT_SECONDS):
                context = review_context(c, request)
                atomic_json(folder / "context.json", context)
                atomic_json(folder / "input-checks.json", context["input_checks"])
                policy = self.simulation_policy
                if followup := request.get("evidence_followup"):
                    from dataclasses import replace
                    policy = replace(policy, max_sessions=min(policy.max_sessions, followup["sessions_remaining"]))
                bench = ProjectReviewWorkbench(c, request, folder, context, simulation_policy=policy)
                trace = ProjectReviewTrace(c, folder, bench)
                graph = review_graph(self.model, bench, trace, request, (ROOT / "prompts/project_review.md").read_text("utf8"))
                try:
                    await graph.ainvoke({})
                    bench.guard()
                except WorkflowError as exc:
                    if not trace.finish_at_budget(exc):
                        raise
                if bench.record is None:
                    raise WorkflowError("REVIEW_NOT_SUBMITTED", "未提交完整工程审查，保留原始草稿与错误。")
                record = bench.record
                report = StageResult(status="completed", project_version=context["project_version"],
                    review_report_ref=folder.name, summary=(
                        f"工程审查完成；整体{record['result']['overall']}，功能{record['result']['functional_verdict']}；"
                        f"{len(record['items'])}项、{len(record['repair_requests'])}项工程修改建议。"
                        + ("已取得仿真观测，结论范围见报告。" if record["execution_performed"] else "未确认启动仿真。")
                        + (CI_QUOTA_NOTICE if bench.simulation.quota_exhausted else "")),
                    decisions=[str(folder / "review.md"), str(folder / "repair-requests.json")])
                if self.emit:
                    await self.emit("verification_review", {"path": str(folder / "review.md"),
                        "review_ref": folder.name, "overall": record["result"]["overall"],
                        "functional_verdict": record["result"]["functional_verdict"],
                        "counts": record["result"]["counts"], "execution_performed": record["execution_performed"]})
        except asyncio.CancelledError:
            error = "CANCELLED"
            report = StageResult(status="cancelled", summary="工程审查已取消，草稿和证据保留。")
            raise
        except Exception as exc:
            error = getattr(c.model_stop_reason, "code", None) or getattr(exc, "code", type(exc).__name__)
            atomic_json(folder / "failure.json", {"code": error, "message": str(exc)})
            observed = bench is not None and bench.simulation.execution_performed
            if error in BUDGET_STOPS:
                partial = write_partial_review(folder, request["project_id"], request["expected_project_version"],
                                               error, trace.events)
            report = StageResult(status="blocked", summary=f"工程审查未完成：{error}；未改工程；"
                                 + ("已取得仿真观测，证据保留。" if observed else "未确认启动仿真，执行记录保留。"),
                                 decisions=[partial["path"]] if partial else [],
                                 blockers=[error])
        finally:
            metrics = trace.metrics()
            atomic_json(folder / "metrics.json", metrics)
            atomic_json(folder / "events.json", trace.events)
            report = report or StageResult(status="failed", summary="工程审查没有返回报告。")
            ident = uuid.uuid4().hex
            report.detail_ref = ident
            with c.store.connect() as con:
                c.store.save_record(con, c.task_id, {"run_id": ident, "kind": "verification_detail",
                    "stage_run_id": request["run_id"], "path": str(folder), "mode": "project_review",
                    "metrics": metrics, "events": trace.events, "error_code": error, "partial_review": partial})
            if self.emit:
                await self.emit("stage_summary", metrics | {"status": report.status, "detail_ref": ident,
                                                           "partial_review": partial})
        return report.model_dump()


def attach_verification(coordinator, model, emit=None):
    if coordinator.executors.get("verification") is None or isinstance(coordinator.executors["verification"], VerificationExecutor):
        policy = coordinator.simulation_policy
        if policy is None:
            policy = getattr(coordinator.executors.get("verification"), "simulation_policy", None)
        if "max_tokens" in getattr(type(model), "model_fields", {}):
            model = model.model_copy(update={"max_tokens": limits.VERIFICATION_OUTPUT_TOKENS})
        coordinator.executors["verification"] = VerificationExecutor(model, coordinator, emit, simulation_policy=policy)
