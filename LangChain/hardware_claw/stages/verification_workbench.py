"""Version-bound planning services. No compiler, simulator, shell or firmware mutation."""
import json
import threading
from ..contracts.verification import (
    Requirements, Scenario, Timeline, TestPlan, check_requirements, check_plan, compile_timeline,
)
from ..contracts.acceptance import initial_report
from ..coordinator.store import WorkflowError
from ..projects.service import atomic_json, digest
from .verification_context import project_identity
from .verification_resources import VerificationResources
from .verification_cases import prepare_steps


class VerificationWorkbench:
    def __init__(self, coordinator, request, folder, context):
        self.coordinator, self.request, self.folder, self.context = coordinator, request, folder, context
        self.requirements = None
        self.cases, self.gaps = {}, []
        self.resources = VerificationResources(context, folder, self.cases)
        self.resources.report_providers["report:overview"] = self.overview
        self.read_refs = self.resources.read_refs
        self.brief_delivered = False
        self.revision, self.next_case, self.record = 0, 1, None
        self.lock = threading.RLock()

    def guard(self, *, writing=False):
        self.coordinator.check_budget()
        if project_identity(self.coordinator.project) != self.context["project_identity"]:
            raise WorkflowError("STALE_PLAN", "工程已变化；停止使用旧快照，重新委派verification。")
        if writing and self.record is not None:
            raise WorkflowError("PLAN_FINALIZED", "计划已提交；不要继续修改，直接结束本阶段。")

    def persist(self):
        self.revision += 1
        atomic_json(self.folder / "draft.json", {
            "revision": self.revision, "requirements": self.requirements.model_dump() if self.requirements else None,
            "cases": self.cases, "gaps": self.gaps, "execution_performed": False,
        })

    def inspect(self, section="overview"):
        c = self.context
        if section == "requirements":
            return {"source_lines": [{"line": i, "text": s} for i, s in enumerate(c["spec_lines"], 1)],
                    "planning_request": c["planning_request"], "basis": c["input_checks"]["requirements_basis"],
                    "saved": self.requirements.model_dump() if self.requirements else None}
        if section == "wiring":
            return c["io_map"]["wiring"]
        if section == "readiness":
            return c["input_checks"]
        if section == "draft":
            required = {r.id for r in self.requirements.requirements} if self.requirements else set()
            covered = {r for c in self.cases.values() for r in c["scenario"]["requirement_ids"]}
            covered.update(r for gap in self.gaps for r in gap["requirement_ids"])
            return {"revision": self.revision,
                    "requirements": self.requirements.model_dump() if self.requirements else None,
                    "cases": [{"case_id": k, "reason": v["scenario"]["reason"], "ref": "case:" + k}
                              for k, v in self.cases.items()],
                    "gaps": self.gaps, "uncovered_requirement_ids": sorted(required - covered),
                    "submitted": self.record is not None}
        if self.brief_delivered:
            return {"status": "already_provided", "project_id": c["project_id"],
                    "project_version": c["project_version"], "execution_available": False,
                    "instruction": "需求与能力已在本会话概况中提供；不重复读取。按资源索引定向续读，或查看draft。",
                    "refresh_request": {"ref": "report:overview", "reread": True}}
        self.brief_delivered = True
        return self.overview()

    def overview(self):
        c = self.context
        return {
            "project_id": c["project_id"], "project_version": c["project_version"],
            "execution_available": False, "mode": "tool_planning_only",
            "files": [{"ref": "file:" + k, "characters": len(v),
                       "purpose": "固件接口/实际日志格式，不是正确性依据" if k.endswith((".cpp", ".c", ".ino", ".h", ".hpp"))
                           else "实现声明，不是验收标准" if k.lower().endswith(".md")
                           else "工程配置；确认绑定或配置时才读取"}
                      for k, v in c["project_files"].items()],
            "documents": [{"ref": k, "purpose": v["purpose"], "characters": len(v["text"]),
                           "read_when": "需要该资料支持某个输入或判据时读取；无需通读全部文档"}
                          for k, v in c["documents"].items()],
            "parts": {k: {f: v[f] for f in ("hardware_id", "part_type", "attrs")} for k, v in c["parts"].items()},
            "source_lines": [{"line": i, "text": s} for i, s in enumerate(c["spec_lines"], 1)],
            "planning_request": c["planning_request"], "source_gaps": c["source_gaps"],
            "capabilities": self.capabilities(),
            "readiness": {k: c["input_checks"][k] for k in ("execution_ready", "gaps", "target")},
            "requirements_basis": {
                "original_ref": "source_lines",
                **{k: v for k, v in c["input_checks"]["requirements_basis"].items()
                   if k != "original" and v is not None and
                   (k != "task_original" or v != "\n".join(c["spec_lines"]))}},
            "reports": [{"ref": "report:wiring", "purpose": "确需核对具体连接时读取完整GPIO表"},
                        {"ref": "report:readiness", "purpose": "确需排查构建/交付前提时读取完整输入检查"},
                        {"ref": "report:overview", "purpose": "上下文确已丢失时显式重读完整概况"}],
            "next_action": "先保存需求；需要实现接口时批量读取相关源码范围，再开始保存用例。"
                           "能力与执行前提已经提供，不用再次查阅。缺口不能通过多读资料伪造解决。",
        }

    def capabilities(self):
        return {"execution_available": False, "capability_basis": "source_declared_not_live_probed",
                "inputs": {k: {f: v[f] for f in ("action", "type", "range", "description", "source_ref") if f in v}
                           for k, v in self.context["io_map"]["inputs"].items()},
                "outputs": {k: {f: v[f] for f in ("action", "description") if f in v}
                            for k, v in self.context["io_map"]["outputs"].items()},
                "limits": self.context["constraints"],
                "rule_kinds": ["numeric", "text", "digital", "review"],
                "note": "通道为可引用ID；操作名和MCP参数由程序生成。本轮不执行仿真。"}

    def read(self, ref, start_line=1, max_lines=100, reread=False):
        return self.resources.read(ref, start_line, max_lines, reread)

    def read_many(self, requests):
        return self.resources.read_many(requests)

    def save_requirements(self, items):
        if self.cases:
            raise WorkflowError("REQUIREMENTS_LOCKED", "已有用例，不能静默改验收基线；需先删除受影响用例。")
        value = Requirements.model_validate({"requirements": [
            {"id": f"R{i}", **item} for i, item in enumerate(items, 1)]})
        check_requirements(value, self.context["spec_lines"])
        self.requirements = value
        self.persist()
        atomic_json(self.folder / "acceptance-status.json", initial_report(self.context, value))
        return value.model_dump() | {"draft_revision": self.revision}

    def save_case(self, requirement_ids, reason, expected_observable, steps, case_id=None):
        if self.requirements is None:
            raise WorkflowError("REQUIREMENTS_REQUIRED", "先读取原需求并调用save_verification_requirements。")
        if case_id is not None and case_id not in self.cases:
            raise WorkflowError("UNKNOWN_CASE", "修改只能使用已返回的case_id；新建时省略case_id。")
        if case_id is None and len(self.cases) >= 8:
            raise WorkflowError("CASE_LIMIT", "最多8个场景；请合并或修改已有用例。")
        ident = case_id or f"T{self.next_case}"
        requirement_ids = list(dict.fromkeys(requirement_ids))
        events, at, normalization = prepare_steps(steps, requirement_ids,
            {r.id for r in self.requirements.requirements}, self.context["io_map"],
            self.context["documents"], self.read_refs)
        scenario = Scenario(test_id=ident, requirement_ids=requirement_ids, fault_type="nominal",
                            channel=steps[0]["channel"], reason=reason, expected_observable=expected_observable)
        timeline = Timeline(test_id=ident, requirement_ids=requirement_ids, duration_ms=max(at, 1), events=events)
        compiled = compile_timeline(timeline, scenario, self.context["io_map"],
                                    source_refs=self.context["documents"])
        self.cases[ident] = {"scenario": scenario.model_dump(), "timeline": timeline.model_dump(),
                             "compiled": compiled, "normalization": normalization}
        if case_id is None:
            self.next_case += 1
        self.persist()
        return {"case_id": ident, "ref": "case:" + ident, "draft_revision": self.revision,
                "events": len(events), "compiled_actions": len(compiled["actions"]),
                "observations": len(compiled["observations"]), "normalization": normalization,
                "execution_performed": False}

    def remove_case(self, case_id):
        if case_id not in self.cases:
            raise WorkflowError("UNKNOWN_CASE", "该case_id不存在。")
        del self.cases[case_id]
        self.persist()
        return {"removed": case_id, "draft_revision": self.revision}

    def check(self, gaps=None):
        if self.requirements is None:
            raise WorkflowError("REQUIREMENTS_REQUIRED", "尚未保存需求。")
        candidate = self.gaps if gaps is None else gaps
        plan = TestPlan(test_plan=[v["scenario"] for v in self.cases.values()], gaps=candidate)
        errors = []
        try:
            check_plan(plan, self.requirements, self.context["io_map"])
        except ValueError as exc:
            errors.append(str(exc))
        for ident, case in self.cases.items():
            try:
                compile_timeline(Timeline.model_validate(case["timeline"]),
                                 Scenario.model_validate(case["scenario"]), self.context["io_map"],
                                 source_refs=self.context["documents"])
            except ValueError as exc:
                errors.append(f"{ident}: {exc}")
        if not self.cases:
            errors.append("NO_EXECUTABLE_SCENARIOS: 至少需要一个可转换的采证用例，全部gap不能宣称规划完成。")
        if gaps is not None:
            self.gaps = [g.model_dump() for g in plan.gaps]
            self.persist()
        required = {r.id for r in self.requirements.requirements}
        covered = {r for item in [*plan.test_plan, *plan.gaps] for r in item.requirement_ids}
        return {"valid": not errors, "errors": errors, "cases": len(self.cases),
                "uncovered_requirement_ids": sorted(required - covered),
                "gaps": self.gaps, "execution_performed": False,
                "functional_verdict": "unverified"}

    def submit(self, summary, gaps=None):
        checked = self.check(gaps)
        if not checked["valid"]:
            raise WorkflowError("TEST_SUITE_INVALID", "\n".join(checked["errors"]))
        c = self.context
        cases = list(self.cases.values())
        compiled = [v["compiled"] for v in cases]
        needs_review = [o for v in compiled for o in v["observations"] if not o["acceptance_eligible"]]
        record = {
            "run_id": self.folder.name, "kind": "verification_plan", "mode": "tool_agent",
            "stage_run_id": self.request["run_id"], "project_id": c["project_id"],
            "project_version": c["project_version"], "project_identity": c["project_identity"],
            "execution_performed": False, "simulation_execution_enabled": False,
            "functional_verdict": "unverified", "review_summary": summary,
            "input_contract_sha256": digest(json.dumps(c["input_checks"], ensure_ascii=False, sort_keys=True)),
            "knowledge_sources": {ref: doc["sha256"] for ref, doc in c["documents"].items()},
            "acceptance_report_ref": f".hwclaw/verification_plans/{self.folder.name}/acceptance-status.json",
            "input_readiness": {k: c["input_checks"][k] for k in ("execution_ready", "gaps", "target")},
            **self.requirements.model_dump(),
            "test_plan": [v["scenario"] for v in cases], "gaps": self.gaps,
            "timelines": [v["timeline"] for v in cases], "compiled": compiled,
            "case_normalization": {ident: v.get("normalization", []) for ident, v in self.cases.items()},
            "status": "planned_with_gaps" if self.gaps or needs_review else "planned",
            "rule_summary": {"observations": sum(len(v["observations"]) for v in compiled),
                             "review_or_assumption_observations": len(needs_review),
                             "execution_performed": False},
        }
        record["plan_sha256"] = digest(json.dumps(record, ensure_ascii=False, sort_keys=True))
        atomic_json(self.folder / "plan.json", record)
        from .verification_records import render_plan
        (self.folder / "plan.md").write_text(render_plan(record), encoding="utf8")
        with self.coordinator.store.connect() as con:
            self.coordinator.store.save_record(con, self.coordinator.task_id, record)
        self.record = record
        return {"plan_ref": self.folder.name, "cases": len(cases),
                "status": record["status"], "execution_performed": False,
                "functional_verdict": "unverified", "instruction": "计划已提交，结束本阶段；不能声称已仿真。"}
