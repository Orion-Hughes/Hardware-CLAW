"""Software mechanism fixtures only; no model, simulator or physical acceptance."""
import copy
import json
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch
from types import SimpleNamespace
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from pydantic import PrivateAttr, ValidationError

from hardware_claw.contracts.acceptance import AcceptanceItem
from hardware_claw.contracts.project_review import CATEGORIES, ReviewItemDraft, ReviewItemsInput, REVIEW_MAX_ITEMS
from hardware_claw.coordinator import WorkflowError
from hardware_claw.coordinator.evidence import read_task_evidence
from hardware_claw.projects.service import digest
from hardware_claw.runtime import execute_turn
from hardware_claw.stages.project_review_context import review_context
from hardware_claw.stages.project_review_records import checked_review, generation_review_feedback
from hardware_claw.stages.project_review_workbench import ProjectReviewWorkbench
from hardware_claw.stages.verification import attach_verification
from hardware_claw.stages.verification_cases import VerificationInputError
from hardware_claw.stages.verification_context import project_identity
from hardware_claw.tools.project_review_tools import make_project_review_tools
from tests import test_verification_planning as fixtures


BEHAVIOR = {"requirement_lines": [1], "precondition": "Fixture emits data", "expected": "Output can be read", "observable": "serial"}
EXPERIMENT = {"behavior_id": "B1", "readiness": "First fixture record", "stimulus": "Fixture startup",
              "window": "Complete first record", "comparison": "Expected marker versus missing marker", "read_indices": [0]}


def assessment(category="firmware_logic", **updates):
    data = dict(category=category, scope="static", requirement_lines=[1],
                criterion="Software fixture source check", verdict="pass",
                actual="Fixture source was delivered", reason="Tests citation registration only",
                evidence=[{"ref": "file:src/main.cpp"}])
    data.update(updates)
    if data["scope"] == "runtime":
        data.setdefault("behavior_ids", ["B1"])
        if data["verdict"] in {"pass", "fail"}:
            data.setdefault("observation_basis", {"trigger": "confirmed", "window": "adequate",
                                                  "comparison": "Complete fixture marker versus absent marker."})
    return ReviewItemDraft.model_validate(data).model_dump()


def full_items():
    return [assessment(category, **({
        "scope": "runtime", "verdict": "unverified", "actual": "No runtime observations",
        "next_action": "collect_evidence", "recommendation": "Observe required fixture behavior",
        "evidence": [],
    } if category == "runtime_quality" else {})) for category in CATEGORIES]


class ReviewModel(BaseChatModel):
    fixture_observable: str = "serial"
    mode: str = "normal"
    _tools: set = PrivateAttr(default_factory=set)
    _calls: list = PrivateAttr(default_factory=list)

    @property
    def _llm_type(self):
        return "offline-review-mechanism-fixture"

    def bind_tools(self, tools, **kwargs):
        self._tools = {t.name for t in tools}
        return self

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        self._calls.append(messages)
        from hardware_claw.stages.experiment_review import DISCOVERY
        if messages[0].content == DISCOVERY:
            assert len(messages) == 2
            content = "" if self.mode == "empty_discovery" else "Compare observable responses"
            return ChatResult(generations=[ChatGeneration(message=AIMessage(content=content,
                    usage_metadata={"input_tokens": 10, "output_tokens": 2, "total_tokens": 12}))])
        def received(name):
            return [json.loads(m.content) for m in messages if isinstance(m, ToolMessage) and m.name == name]
        if self._tools == {"inspect_project", "read_review_resources"}:
            if not received("inspect_project"):
                name, args = "inspect_project", {}
            elif not received("read_review_resources"):
                name, args = "read_review_resources", {"requests": [{"ref": "file:src/main.cpp"}]}
            else:
                return ChatResult(generations=[ChatGeneration(message=AIMessage(
                    content="Pin configuration inspected; no runtime observation.",
                    usage_metadata={"input_tokens": 10, "output_tokens": 2, "total_tokens": 12}))])
        elif "save_review_items" in self._tools:
            if not received("inspect_project"):
                name, args = "inspect_project", {}
            elif not received("read_review_resources"):
                name, args = "read_review_resources", {"requests": [{"ref": "file:src/main.cpp"}]}
            elif not received("save_review_behaviors"):
                name, args = "save_review_behaviors", {"behaviors": [BEHAVIOR | {"observable": self.fixture_observable}]}
            elif not received("save_review_items"):
                items = full_items()
                previous = received("inspect_project")[0]["data"].get("review_history", {}).get("items", [])
                for item in items:
                    item["previous_item_ids"] = [old["item_id"] for old in previous
                        if old["item_id"].startswith("A") and old["category"] == item["category"]]
                if self.mode == "fail":
                    items[0].update(verdict="fail", severity="major", next_action="modify_project",
                                    recommendation="Mechanism fixture repair recommendation")
                if self.mode == "large_batch":
                    items += [assessment(criterion=f"Additional mechanism claim {n}") for n in range(3)]
                if self.mode == "incomplete":
                    items.pop(1)
                name, args = "save_review_items", {"items": items}
            elif not received("request_additional_evidence"):
                if self.mode == "read_at_limit":
                    name, args = "inspect_project", {}
                else:
                    name, args = "request_additional_evidence", {"items": [
                        {"item_ids": ["A5"], "method": "manual_observation", "objective": "Collect actual observations"}]}
            elif not received("check_project_review"):
                name, args = "check_project_review", {}
            elif not received("submit_project_review"):
                name, args = "submit_project_review", {"summary": "Mechanism fixture, not engineering proof"}
            else:
                raise AssertionError("Successful submission must end without another paid model response")
        else:
            last = messages[-1]
            if not isinstance(last, ToolMessage):
                name, args = "get_task_state", {}
            elif last.name == "get_task_state":
                state = json.loads(last.content)["data"]
                name, args = "run_stage", dict(stage="verification", objective="Review only",
                    expected_task_version=state["version"], expected_project_version=state["project"]["version"])
            else:
                name, args = None, {}
        return ChatResult(generations=[ChatGeneration(message=AIMessage(content="" if name else "Review completed, not accepted",
            tool_calls=[{"name": name, "args": args, "id": f"{len(messages)}-{name}"}] if name else [],
            usage_metadata={"input_tokens": 10, "output_tokens": 2, "total_tokens": 12}))])


class ReviewTests(unittest.IsolatedAsyncioTestCase):
    asyncTearDown = fixtures.PlannerTests.asyncTearDown

    async def asyncSetUp(self):
        await fixtures.PlannerTests.asyncSetUp(self)
        self.project.write_files(self.project.get()["version"], {
            "README.md": "Software mechanism fixture. No hardware acceptance.",
            "src/main.cpp": '#include <Arduino.h>\nvoid setup() { Serial.begin(115200); Serial.println("HWCLAW_BOOT"); }\nvoid loop() {}\n'})
        self.before = project_identity(self.project)

    def bench(self, *, register=True):
        request = {"run_id": "fixture-stage", "expected_project_version": self.project.get()["version"],
                   "original_request": "fixture requirement", "user_request": "review",
                   "objective": "review only"}
        context = review_context(self.c, request)
        folder = self.root / "workbench"
        folder.mkdir(exist_ok=True)
        bench = ProjectReviewWorkbench(self.c, request, folder, context)
        bench.inspect()
        if not register:
            return bench
        bench.save_behaviors([BEHAVIOR])
        bench.read_many([{"ref": "file:src/main.cpp"}])
        return bench

    async def test_independent_behaviors_on_one_line_do_not_cover_each_other(self):
        bench = self.bench(register=False)
        read = bench.read_many([{"ref": "file:src/main.cpp"}])
        self.assertEqual(read["items"][0]["status"], "read")
        self.assertFalse(bench.behaviors)
        self.assertFalse(bench.check()["valid"])
        second = BEHAVIOR | {"expected": "A separate fixture output changes", "observable": "logic"}
        self.assertEqual([x["behavior_id"] for x in bench.save_behaviors([BEHAVIOR, second])["saved"]], ["B1", "B2"])
        self.assertEqual(bench.save_behaviors([second])["saved"][0]["behavior_id"], "B2")
        items = full_items()
        items[0]["behavior_ids"] = ["B2"]
        saved = bench.save_items(items)
        self.assertEqual(saved["coverage"]["unassessed_behaviors"], ["B2"])
        self.assertEqual(bench.check()["coverage"]["unassessed_behaviors"], ["B2"])
        self.assertFalse(bench.check()["valid"])
        saved = bench.save_items([items[4] | {"behavior_ids": ["B2"]}])
        self.assertFalse(any(saved["coverage"].values()))
        self.assertTrue(bench.check()["valid"])
        self.assertEqual(bench.check()["functional_verdict"], "unverified")

    async def test_structural_requirement_covered_without_registering_a_runtime_behavior(self):
        bench = self.bench(register=False)
        bench.context["spec_lines"] = ["Report the boot marker.", "Use the specified interface configuration."]
        bench.save_behaviors([BEHAVIOR])
        bench.read_many([{"ref": "file:src/main.cpp"}])
        bench.save_items(full_items())
        self.assertEqual(bench.check()["coverage"]["unreviewed_requirement_lines"], [2])
        bench.save_items([assessment("hardware_interfaces", requirement_lines=[2])])
        self.assertTrue(bench.check()["valid"])
        self.assertEqual(set(bench.behaviors), {"B1"})
        self.assertEqual(bench.check()["functional_verdict"], "unverified")

    async def invoke(self, mode="normal"):
        model = ReviewModel(mode=mode)
        attach_verification(self.c, model, self.emit)
        result = await self.c.run_stage("verification", "whole engineering review", self.c.state()["version"],
                                       expected_project_version=self.project.get()["version"])
        detail = self.store.record(self.c.task_id, result["result"]["detail_ref"])
        return model, result, detail

    async def test_advisory_runtime_result_explains_open_required_behavior(self):
        bench = self.bench()
        for host in bench.host_items.values():
            host["verdict"] = "pass"  # No unrelated delivery gap to mask the behavior gap.
        # Capturing an honest unknown as advice is not required behavior coverage.
        batch = full_items()
        runtime = next(row for row in batch if row["scope"] == "runtime")
        runtime["priority"] = "advisory"
        saved = bench.save_items(batch)
        checked = bench.check()
        self.assertFalse(checked["valid"])
        self.assertEqual(checked["overall"], "unverified")
        gap = saved["coverage"]["behavior_gaps"]["B1"]
        existing = next(row["item_id"] for row in bench.items.values() if row["scope"] == "runtime")
        self.assertEqual(gap["linked_items"], [{"item_id": existing, "scope": "runtime",
            "priority": "advisory", "verdict": "unverified"}])
        self.assertIn("required", gap["next_action"])
        fixed = bench.save_items([runtime | {"item_id": existing, "priority": "required"}])
        self.assertFalse(any(fixed["coverage"].values()))
        self.assertTrue(bench.check()["valid"])
        self.assertEqual(bench.check()["functional_verdict"], "unverified")

    async def test_unusable_discovery_is_optional_and_not_forwarded_as_a_requirement(self):
        model, result, detail = await self.invoke("empty_discovery")
        self.assertEqual(result["status"], "completed", result)
        discovery = json.loads((Path(detail["path"]) / "discovery.json").read_text("utf8"))
        self.assertEqual(discovery["role"], "reference_only")
        self.assertEqual(discovery["error_code"], "INCOMPLETE_REVIEW_RESPONSE")
        packet = json.loads(model._calls[4][-1].content)
        self.assertFalse(packet["independent_suggestions"])
        self.assertTrue(packet["user_request"])
        self.assertEqual(detail["metrics"]["tokens_reported"], 132)
        self.assertEqual(len([e for e in detail["events"] if e["kind"] == "discovery_skipped"]), 1)

    async def test_discovery_does_not_swallow_host_stops(self):
        with patch("hardware_claw.stages.review_graph.isolated",
                   side_effect=WorkflowError("STALE_REVIEW", "fixture version changed")):
            _, result, detail = await self.invoke()
        self.assertEqual(result["status"], "blocked")
        self.assertEqual(detail["error_code"], "STALE_REVIEW")
        self.assertNotIn("functional", [e.get("node") for e in detail["events"]])

    def test_discovery_preserves_source_references_across_blank_lines(self):
        from hardware_claw.stages.experiment_review import specification
        packet = specification({"spec_lines": ["A; B", "", "C"], "request": {"user_request": "review"}})
        self.assertEqual(packet["requirements"], [
            {"ref": "requirement:1", "text": "A; B"}, {"ref": "requirement:3", "text": "C"}])

    async def test_real_graph_submits_without_extra_model_call_or_execution(self):
        model, result, detail = await self.invoke()
        self.assertEqual(result["status"], "completed", result)
        self.assertEqual(len(model._calls), 11)
        self.assertEqual(detail["metrics"]["model_responses"], 11)
        self.assertEqual(detail["metrics"]["tokens_reported"], 132)
        static, discovery, functional = [e for e in detail['events'] if e['kind'] == 'review_node_start']
        self.assertEqual(discovery["tools"], [])
        self.assertEqual(set(json.loads(model._calls[3][-1].content)), {"requirements", "current_request"})
        self.assertIn("Compare observable responses", model._calls[4][-1].content)
        functional_tools = [e["name"] for e in detail["events"][detail["events"].index(functional):]
                            if e["kind"] == "tool"]
        self.assertEqual(functional_tools[:3], ["inspect_project", "read_review_resources", "save_review_behaviors"])
        self.assertEqual(set(static['tools']), {'inspect_project', 'read_review_resources'})
        self.assertIn('submit_project_review', functional['tools'])
        self.assertIn('save_review_behaviors', functional['tools'])
        self.assertFalse(any(isinstance(m, ToolMessage) for m in model._calls[3]))
        handoff = json.loads((Path(detail["path"]) / 'static-handoff.json').read_text('utf8'))
        self.assertNotIn("behaviors", handoff)
        self.assertIn("H1", handoff["host_checks"])
        self.assertIn("file:src/main.cpp", handoff["read_ranges"])
        reads = [e["result"]["data"]["items"][0] for e in detail["events"]
                 if e["kind"] == "tool" and e["name"] == "read_review_resources"]
        self.assertEqual([r["status"] for r in reads], ["read", "read"])
        self.assertTrue(reads[0]["text"])
        self.assertEqual(reads[0]["text"], reads[1]["text"])
        self.assertFalse(handoff["runtime_observed"])
        record = checked_review(self.c, result["result"]["review_report_ref"])
        self.assertEqual(record["result"]["overall"], "unverified")
        self.assertEqual(record["result"]["functional_verdict"], "unverified")
        self.assertEqual(len(record["items"]), 10)
        self.assertFalse(record["execution_performed"])
        self.assertFalse(record["repair_requests"])
        self.assertTrue((Path(detail["path"]) / "review.md").is_file())
        self.assertTrue((Path(detail["path"]) / "repair-requests.json").is_file())
        self.assertEqual(project_identity(self.project), self.before)
        self.assertEqual(self.project.delivery()["behavior"], "unverified")
        self.build_mock.assert_not_called()
        self.mcp_mock.assert_not_called()
        self.cli_mock.assert_not_called()
        index = read_task_evidence(self.c, "index", None, None, 0, 3000)
        self.assertEqual(index["latest_attempts"][0]["review_report_ref"], record["run_id"])
        data = read_task_evidence(self.c, "stage", result["run_id"], "review.json", 0, 6000)
        self.assertIn('"project_review"', data["content"])
        with self.assertRaises(WorkflowError):
            self.c.deliver(self.c.state()["version"], self.project.get()["version"], "verified")

    async def test_task_budget_on_final_submit_preserves_failure_without_dispatching_repair(self):
        with patch("hardware_claw.limits.COORDINATOR_TOTAL_TOKENS", 132):
            model, result, detail = await self.invoke(mode="fail")
        self.assertEqual(result["status"], "completed", result)
        report = checked_review(self.c, result["result"]["review_report_ref"])
        self.assertEqual(report["summary"], "Mechanism fixture, not engineering proof")
        self.assertEqual(report["result"]["overall"], "fail")
        self.assertTrue(result["review_feedback"]["repair_requests"])
        self.assertFalse(result["repair_action"]["available"])
        self.assertEqual(len(model._calls), 11)
        self.assertEqual(detail["events"][-1]["kind"], "budget_closeout")

    async def test_stage_budget_at_integrity_check_finishes_with_no_extra_model_call(self):
        with patch("hardware_claw.limits.VERIFICATION_TOTAL_TOKENS", 120):
            model, result, detail = await self.invoke()
        self.assertEqual(result["status"], "completed", result)
        report = checked_review(self.c, result["result"]["review_report_ref"])
        self.assertEqual(report["result"]["functional_verdict"], "unverified")
        self.assertEqual(len(model._calls), 10)
        self.assertEqual(detail["events"][-1]["extra_model_calls"], 0)

    async def test_budget_with_pending_work_does_not_promote_a_valid_draft(self):
        with patch("hardware_claw.limits.VERIFICATION_TOTAL_TOKENS", 108):
            model, result, detail = await self.invoke()
        self.assertEqual(len(model._calls), 9)
        self.assertEqual(result["status"], "blocked", result)
        self.assertFalse((Path(detail["path"]) / "review.md").exists())
        self.assertEqual(detail["error_code"], "VERIFICATION_TOKEN_BUDGET")
        self.assertTrue(Path(detail["partial_review"]["path"]).is_file())
        self.assertEqual([d["partial_review"] for k, d in self.events if k == "stage_summary"],
                         [detail["partial_review"]])

    async def test_valid_draft_at_read_boundary_submits_without_final_tool(self):
        with patch("hardware_claw.limits.VERIFICATION_TOTAL_TOKENS", 108):
            model, result, detail = await self.invoke(mode="read_at_limit")
        self.assertEqual(result["status"], "completed", result)
        self.assertEqual(len(model._calls), 9)
        self.assertTrue((Path(detail["path"]) / "review.md").is_file())
        self.assertIsNone(detail["partial_review"])

    async def test_budget_rejected_write_is_not_a_reported_finding(self):
        with patch("hardware_claw.limits.COORDINATOR_TOTAL_TOKENS", 96):
            model, result, detail = await self.invoke(mode="fail")
        folder = Path(detail["path"])
        self.assertEqual(len(model._calls), 8)
        self.assertEqual(result["status"], "blocked")
        data = json.loads((folder / "partial-review.json").read_text("utf8"))
        self.assertEqual(data["budget_rejected_tools"], ["save_review_items"])
        self.assertEqual(data["items"], {})
        self.assertEqual(data["unassessed_behaviors"], ["B1"])
        self.assertFalse((folder / "repair-requests.json").exists())
        self.assertNotIn("fixture repair recommendation", (folder / "partial-review.md").read_text("utf8"))

    async def test_static_budget_publishes_report_without_inventing_behavior(self):
        with patch("hardware_claw.limits.VERIFICATION_TOTAL_TOKENS", 12):
            model, result, detail = await self.invoke()
        self.assertEqual(len(model._calls), 1)
        self.assertEqual(result["status"], "blocked")
        self.assertIn("尚未登记待验行为", Path(detail["partial_review"]["path"]).read_text("utf8"))
        self.assertFalse(any(k == "verification_review" for k, _ in self.events))

    async def test_web_final_reply_attaches_partial_once_at_budget(self):
        import app
        c, session, sent = self.c, {}, []
        c.builtin_stages = True

        class OnlyReview:
            async def astream(self, *args, **kwargs):
                result = await c.run_stage("verification", "review only", c.state()["version"],
                                           expected_project_version=c.project.get()["version"])
                yield {"review": {"stage": "verification", "status": result["status"],
                                  "summary": result["result"]["summary"]}}

        def message(**kw):
            sent.append(kw)
            return SimpleNamespace(send=AsyncMock())

        with patch("hardware_claw.create_runtime.create_project_graph", return_value=OnlyReview()), \
             patch("hardware_claw.limits.COORDINATOR_TOTAL_TOKENS", 96), \
             patch.object(app, "create_application_coordinator", return_value=c), \
             patch.object(app, "TaskStore", return_value=self.store), \
             patch.object(app, "create_model", return_value=ReviewModel()), \
             patch.object(app, "save_chat", new=AsyncMock()), \
             patch.object(app.cl, "user_session", SimpleNamespace(get=session.get, set=session.__setitem__)), \
             patch.object(app.cl, "Message", side_effect=message), \
             patch.object(app.cl, "File", side_effect=lambda **kw: kw), \
             patch.object(app.cl, "Text", side_effect=lambda **kw: kw):
            await app.respond(SimpleNamespace(content="review fixture"))
        files = [el for m in sent for el in m.get("elements", []) if el.get("name") == "project-review-partial.md"]
        self.assertEqual(len(files), 1)
        self.assertTrue(Path(files[0]["path"]).is_file())
        self.assertIn(files[0], sent[-1]["elements"])
        self.assertIn("部分审查报告（非终稿）", sent[-1]["content"])

    async def test_final_check_at_budget_cannot_submit_incomplete_coverage(self):
        with patch("hardware_claw.limits.VERIFICATION_TOTAL_TOKENS", 120):
            _, result, detail = await self.invoke(mode="incomplete")
        self.assertEqual(detail["metrics"]["model_responses"], 10)
        self.assertEqual(result["status"], "blocked", result)
        self.assertFalse((Path(detail["path"]) / "review.json").exists())
        self.assertTrue(Path(detail["partial_review"]["path"]).is_file())

    async def test_missing_accounting_is_not_finalized_on_budget(self):
        self.c.record_usage(None)
        with patch("hardware_claw.limits.COORDINATOR_TOTAL_TOKENS", 132):
            _, result, detail = await self.invoke()
        self.assertEqual(result["status"], "blocked", result)
        self.assertFalse((Path(detail["path"]) / "review.json").exists())

    async def test_parent_routes_default_to_project_review_and_counts_child_usage(self):
        self.c.builtin_stages = True
        status = await execute_turn(ReviewModel(), "review only", [], self.emit, coordinator=self.c)
        self.assertEqual(status, "completed")
        self.assertTrue(any(k == "verification_review" for k, _ in self.events))
        self.assertFalse(any(k == "verification_plan" for k, _ in self.events))
        summary = next(d for k, d in reversed(self.events) if k == "summary")
        self.assertEqual(summary["tokens_reported"], (3 + 3 + 1 + 7) * 12)

    async def test_static_failure_is_completed_review_not_acceptance_and_handoff_is_complete(self):
        _, result, _ = await self.invoke("fail")
        self.assertEqual(result["status"], "completed", result)
        record = checked_review(self.c, result["result"]["review_report_ref"])
        self.assertEqual(record["result"]["overall"], "fail")
        self.assertEqual(len(record["repair_requests"]), 1)
        handoff = self.store.record(self.c.task_id, result["run_id"])
        feedback = generation_review_feedback(self.c, {"current_handoffs": {"verification": result["run_id"]},
                                                     "handoffs": [handoff]})
        self.assertEqual(feedback["repair_requests"][0]["item_id"], "A1")
        self.assertNotIn("A5", str(feedback["repair_requests"]))
        explicit = generation_review_feedback(self.c, {"current_handoffs": {}, "handoffs": [handoff]})
        self.assertEqual(explicit, feedback)
        self.assertIsNone(generation_review_feedback(self.c, {"current_handoffs": {}, "handoffs": []}))
        with self.assertRaises(WorkflowError) as ambiguous:
            generation_review_feedback(self.c, {"current_handoffs": {}, "handoffs": [
                handoff, handoff | {"run_id": "e" * 32}]})
        self.assertEqual(ambiguous.exception.code, "AMBIGUOUS_REVIEW_REFERENCE")
        with self.assertRaises(WorkflowError):
            generation_review_feedback(self.c, {"current_handoffs": {}, "handoffs": [
                handoff | {"run_id": "e" * 32}]})
        self.project.write_files(self.project.get()["version"], {"README.md": "changed"})
        with self.assertRaises(WorkflowError):
            generation_review_feedback(self.c, {"current_handoffs": {"verification": result["run_id"]},
                                               "handoffs": [handoff]})
        with self.assertRaises(WorkflowError):
            generation_review_feedback(self.c, {"current_handoffs": {}, "handoffs": [handoff]})

    async def test_unread_unknown_and_undelivered_citations_rejected_transactionally(self):
        bench = self.bench()
        for ref, extra in (("file:README.md", {}), ("file:private.txt", {}),
                           ("file:src/main.cpp", {"start_line": 10, "end_line": 20})):
            item = assessment(evidence=[{"ref": ref, **extra}])
            with self.subTest(ref=ref), self.assertRaises((VerificationInputError, WorkflowError)):
                bench.save_items([assessment(), item])
            self.assertFalse(bench.items)
        bench.save_items([assessment()])
        self.assertEqual(list(bench.items), ["A1"])
        self.assertEqual(bench.read_many([{"ref": "item:A1"}])["items"][0]["status"], "read")

    async def test_runtime_evidence_cannot_be_forged_and_major_failure_cannot_be_advisory(self):
        bench = self.bench()
        bad = [assessment("runtime_quality", scope="runtime"),
               assessment(verdict="unverified", next_action="modify_project", recommendation="Guess a fix"),
               assessment(verdict="fail", priority="advisory", severity="major",
                          next_action="modify_project", recommendation="Bypass required failure")]
        for item in bad:
            with self.subTest(item=item), self.assertRaises(VerificationInputError):
                bench.save_items([item])
        self.assertFalse(bench.items)

    async def test_host_items_immutable_ids_and_coverage_enforced(self):
        bench = self.bench()
        with self.assertRaises(WorkflowError):
            bench.remove_item("H1")
        with self.assertRaises(VerificationInputError):
            bench.save_items([assessment(item_id="A20")])
        bench.save_items([assessment()])
        with self.assertRaises(VerificationInputError):
            bench.submit("Missing dimensions")
        self.assertFalse(bench.check()["valid"])
        bench.remove_item("A1")
        bench.save_items(full_items())
        self.assertTrue(bench.check()["valid"])
        bench.save_items([assessment("requirements", item_id="A2", requirement_lines=[])])
        self.assertTrue(bench.check()["valid"])  # other items still cover the requirement
        for item in bench.items.values():
            item["requirement_lines"] = []
        self.assertEqual(bench.check()["coverage"]["unreviewed_requirement_lines"], [1])

    async def test_evidence_request_batch_duplicate_and_dangling_ids(self):
        bench = self.bench()
        bench.save_items([assessment()])
        request = {"item_ids": ["A1"], "method": "simulation", "objective": "Observe required behavior"}
        bench.request_evidence([request])
        previous = copy.deepcopy(bench.requests)
        with self.assertRaises(VerificationInputError):
            bench.request_evidence([request | {"request_id": "Q1"}, request | {"request_id": "Q1"}])
        self.assertEqual(bench.requests, previous)
        bench.remove_item("A1")
        self.assertIn("Q1", str(bench.check()["errors"]))

    async def test_resource_alias_does_not_deliver_same_report_twice(self):
        bench = self.bench()
        first = bench.read_many([{"ref": "report:checks", "max_lines": 200}])
        second = bench.read_many([{"ref": "report:readiness", "max_lines": 200}])
        self.assertGreater(first["text_characters"], 0)
        self.assertEqual(second["text_characters"], 0)
        self.assertEqual(second["items"][0]["status"], "already_read")
        self.assertEqual(second["items"][0]["ref"], "report:checks")

    async def test_more_than_eight_items_save_in_one_call(self):
        bench = self.bench()
        trace = SimpleNamespace(events=[], business_tool_names=set())
        tools = {t.name: t for t in make_project_review_tools(bench, trace)}
        for count in (9, 18, 24, 40):
            with self.subTest(count=count):
                previous = list(bench.items)
                items = [assessment(item_id=previous[n]) if n < len(previous) else assessment()
                         for n in range(count)]
                result = tools["save_review_items"].invoke({"items": items})
                self.assertEqual(result["execution_status"], "ok", result)
                self.assertEqual(len(bench.items), count)
        self.assertEqual(ReviewItemsInput.model_json_schema()["properties"]["items"]["maxItems"], REVIEW_MAX_ITEMS)
        self.assertFalse(bench.overview()["review_workflow"]["batch_policy"]["fixed_eight_item_limit"])

    async def test_global_count_limit_preserves_draft_and_allows_replacement(self):
        bench = self.bench()
        tools = {t.name: t for t in make_project_review_tools(bench, SimpleNamespace(events=[]))}
        result = tools["save_review_items"].invoke({"items": [assessment()] * 41})
        result = json.loads(result)
        self.assertFalse(result["executed"])
        self.assertIn("40", result["instruction"])
        self.assertFalse(bench.items)
        self.assertEqual(tools["save_review_items"].invoke({"items": [assessment()] * 40})["execution_status"], "ok")
        snapshot = copy.deepcopy(bench.items)
        result = tools["save_review_items"].invoke({"items": [assessment()]})
        self.assertEqual(result["execution_status"], "error")
        self.assertEqual(bench.items, snapshot)
        self.assertEqual(tools["save_review_items"].invoke({"items": [
            assessment(item_id="A1", criterion="Updated fixture claim")]})["execution_status"], "ok")
        self.assertEqual(len(bench.items), 40)

    async def test_payload_size_guard_and_invalid_item_keep_previous_draft(self):
        bench = self.bench()
        tools = {t.name: t for t in make_project_review_tools(bench, SimpleNamespace(events=[]))}
        tools["save_review_items"].invoke({"items": [assessment()]})
        snapshot = copy.deepcopy(bench.items)
        large = assessment(criterion="中" * 800, actual="中" * 1200,
                           reason="中" * 1200, recommendation="中" * 1200)
        result = json.loads(tools["save_review_items"].invoke({"items": [large] * 10}))
        self.assertFalse(result["executed"])
        self.assertIn("字节", str(result["issues"]))
        self.assertEqual(bench.items, snapshot)
        result = tools["save_review_items"].invoke({"items": [
            *[assessment() for _ in range(8)], assessment("runtime_quality", scope="runtime")]})
        self.assertEqual(result["execution_status"], "error")
        self.assertIn("items[8]", str(result["issues"]))
        self.assertEqual(bench.items, snapshot)

    async def test_more_than_eight_evidence_requests_are_saved_together(self):
        bench = self.bench()
        bench.save_items([assessment()])
        tools = {t.name: t for t in make_project_review_tools(bench, SimpleNamespace(events=[]))}
        result = tools["request_additional_evidence"].invoke({"items": [
            {"item_ids": ["A1"], "method": "manual_observation", "objective": f"Fixture observation {n}"}
            for n in range(12)]})
        self.assertEqual(result["execution_status"], "ok", result)
        self.assertEqual(len(bench.requests), 12)

    async def test_graph_accepts_more_than_eight_items_and_still_checks_runtime(self):
        _, result, detail = await self.invoke("large_batch")
        self.assertEqual(result["status"], "completed", result)
        record = checked_review(self.c, result["result"]["review_report_ref"])
        self.assertEqual(len(record["items"]), 13)  # four host checks and nine model items
        self.assertEqual(record["result"]["functional_verdict"], "unverified")
        self.assertEqual(detail["metrics"]["model_responses"], 3 + 1 + 7)
        self.assertEqual(detail["metrics"]["tool_schema_rejections"], 0)

    async def test_model_assessments_and_requirement_alone_do_not_prove_implementation(self):
        bench = self.bench()
        bench.save_items([assessment()])
        bench.read_many([{"ref": "item:A1"}])
        for ref in ("item:A1", "requirement:1", "requirement:1:forged"):
            with self.subTest(ref=ref), self.assertRaises(VerificationInputError):
                bench.save_items([assessment(evidence=[{"ref": ref}])])

    async def test_missing_design_build_delivery_still_reviewable_without_rebuilding(self):
        with self.project.locked():
            state = self.project._load()
        state["design"] = None
        # Only an isolated fixture state, not any user-generated engineering project.
        with patch.object(self.project, "_load", return_value=state):
            context = review_context(self.c, {"expected_project_version": state["version"]})
        self.assertEqual(context["input_checks"]["build"]["status"], "unavailable")
        self.assertIn("PROJECT_INCOMPLETE", str(context["source_gaps"]))
        self.build_mock.assert_not_called()

    async def test_changed_reports_or_knowledge_invalidate_saved_review(self):
        _, result, _ = await self.invoke()
        ref = result["result"]["review_report_ref"]
        record = checked_review(self.c, ref)
        context = review_context(self.c, record["baseline_request"])
        context["input_checks"]["build"]["status"] = "different"
        with patch("hardware_claw.stages.project_review_context.review_context", return_value=context):
            with self.assertRaises(WorkflowError) as caught:
                checked_review(self.c, ref)
        self.assertEqual(caught.exception.code, "STALE_REVIEW")
        context = review_context(self.c, record["baseline_request"])
        next(iter(context["documents"].values()))["sha256"] = "0" * 64
        with patch("hardware_claw.stages.project_review_context.review_context", return_value=context):
            with self.assertRaises(WorkflowError):
                checked_review(self.c, ref)


class AcceptanceScopeTests(unittest.TestCase):
    def test_static_and_runtime_are_distinct(self):
        item = {"requirement_id": "R1", "verdict": "pass", "expected": "fixture", "actual": "source",
                "reason": "mechanism fixture", "evidence": [{"kind": "source", "ref": "file:a", "sha256": digest("a")}]}
        self.assertEqual(AcceptanceItem.model_validate(item | {"scope": "static"}).verdict, "pass")
        with self.assertRaises(ValidationError):
            AcceptanceItem.model_validate(item)
