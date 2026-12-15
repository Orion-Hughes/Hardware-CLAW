"""Mechanism-only regressions: status overlays and version-bound comparison."""
import copy
import json
import unittest
import uuid
from unittest.mock import patch

from hardware_claw.projects.service import atomic_json
from hardware_claw.projects.review_status import publish_review
from hardware_claw.stages.project_review_context import review_context
from hardware_claw.stages.project_review_records import checked_review
from hardware_claw.stages.project_review_workbench import ProjectReviewWorkbench
from hardware_claw.stages.review_simulation import SimulationPolicy
from hardware_claw.stages.verification_cases import VerificationInputError
from tests import test_review_simulation as observation_fixtures
from tests.test_project_review import BEHAVIOR, assessment, full_items


class ReviewLifecycleTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = observation_fixtures.ObservationRuntimeTests.asyncSetUp
    asyncTearDown = observation_fixtures.ObservationRuntimeTests.asyncTearDown
    make_bench = observation_fixtures.ObservationRuntimeTests.make_bench
    fake_session = observation_fixtures.ObservationRuntimeTests.fake_session
    collect = observation_fixtures.ObservationRuntimeTests.collect

    async def test_review_baseline_uses_user_words_not_selection_expansion(self):
        context = review_context(self.c, self.request | {"original_request": "User behavior A.\nUser behavior B."})
        self.assertEqual(context["spec_lines"], ["User behavior A.", "User behavior B."])

    async def test_static_handoff_requires_actual_source_and_rejects_changed_revision(self):
        from hardware_claw.coordinator.store import WorkflowError
        from hardware_claw.stages.review_graph import static_packet
        bench = self.new_bench()
        bench.static_screening = True
        overview = bench.inspect()
        self.assertNotIn("simulation", overview)
        self.assertNotIn("source_lines", overview)
        with self.assertRaises(ValueError):
            bench.save_behaviors([BEHAVIOR])
        for ref in ("report:draft", "report:review_history", "report:changes"):
            with self.assertRaises(ValueError):
                bench.read_many([{"ref": ref}])
        bench.read_many([{"ref": "file:README.md"}])
        with self.assertRaises(WorkflowError) as denied:
            static_packet(bench, "Only read documentation.")
        self.assertEqual(denied.exception.code, "INCOMPLETE_STATIC_REVIEW")
        bench.read_many([{"ref": "file:src/main.cpp"}])
        packet = static_packet(bench, "Read the pin configuration.")
        self.assertNotIn("behaviors", packet)
        self.assertTrue(packet["read_ranges"]["file:src/main.cpp"]["ranges"])
        self.assertFalse(packet["runtime_observed"])
        self.p.write_files(packet["version"], {"README.md": "Another revision."})
        with self.assertRaises((WorkflowError, VerificationInputError)):
            static_packet(bench, "Reusing an old handoff")

    def new_bench(self):
        request = self.request | {"run_id": uuid.uuid4().hex,
                                 "expected_project_version": self.p.get()["version"]}
        folder = self.p.meta / "reviews" / uuid.uuid4().hex
        folder.mkdir(parents=True)
        return ProjectReviewWorkbench(self.c, request, folder, review_context(self.c, request),
                                      simulation_policy=SimulationPolicy(enabled=True, max_sessions=1))

    async def finalized(self, verdict="pass"):
        self.p.export(self.p.get()["version"])
        bench = self.new_bench()
        bench.inspect()
        bench.save_behaviors([BEHAVIOR])
        bench.read_many([{"ref": "file:src/main.cpp"}])
        bench, observation = await self.collect(bench)
        items = full_items()
        items[4] = assessment("runtime_quality", scope="runtime", verdict=verdict,
            evidence=[{"ref": observation["read_results"][0]["evidence_ref"]}],
            severity="major" if verdict == "fail" else "none",
            next_action="modify_project" if verdict == "fail" else "none",
            recommendation="Mechanism-only defect" if verdict == "fail" else None)
        if verdict == "fail":
            items[4]["root_cause"] = "Fixture source implements different behavior."
            items[4]["alternative_check"] = "Compared startup and steady state paths."
            items[4]["evidence"].append({"ref": "file:src/main.cpp", "start_line": 1, "end_line": 1})
        bench.save_items(items)
        bench.submit("Mechanism fixture; not hardware acceptance")
        publish_review(self.p, bench.record)
        return bench

    async def test_live_status_pass_reexport_does_not_rewrite_artifacts(self):
        bench = await self.finalized()
        exported = json.loads((self.p.meta / "export.json").read_text("utf8"))
        archive = self.p.root / "exports" / f"v{exported['version']:06d}" / "project.zip"
        original = archive.read_bytes()
        status = self.p.delivery()
        self.assertEqual((status["simulation"], status["behavior"]), ("observed", "pass"))
        self.assertEqual(status["evaluation"]["review_ref"], bench.folder.name)
        self.assertEqual(self.c.state()["project"]["evaluation"]["overall"], "pass")
        from hardware_claw.coordinator.evidence import read_task_evidence
        evidence = read_task_evidence(self.c, "simulation", None, None, 0, 3000)
        self.assertEqual(evidence["simulation"], "observed")
        self.assertEqual(evidence["behavior"], "pass")
        self.assertEqual(len(evidence["observations"]), 1)
        self.assertEqual(self.p.export(exported["version"])["behavior"], "pass")
        self.assertEqual(archive.read_bytes(), original)
        delivered = self.c.deliver(self.c.state()["version"], exported["version"], "verified")
        self.assertEqual(delivered["delivery"]["behavior"], "pass")
        self.assertEqual(archive.read_bytes(), original)
        checked_review(self.c, bench.folder.name)

    async def test_fail_updates_status_and_changed_source_invalidates_without_inheritance(self):
        await self.finalized("fail")
        self.assertEqual(self.p.delivery()["behavior"], "fail")
        version = self.p.get()["version"]
        self.p.write_files(version, {"README.md": "New revision, old observations must not transfer."})
        status = self.p.get()
        self.assertEqual(status["simulation"], "not_run")
        self.assertEqual(status["behavior"], "not_run")
        context = review_context(self.c, self.request | {"expected_project_version": version + 1})
        self.assertEqual(context["review_history"]["changed_files"][0]["path"], "README.md")
        self.assertEqual(context["review_history"]["previous_version"], version)

    async def test_tampered_report_and_runtime_evidence_revoke_pass(self):
        bench = await self.finalized()
        path = bench.folder / "review.json"
        original = path.read_bytes()
        data = json.loads(original)
        data["summary"] += " altered"
        atomic_json(path, data)
        self.assertEqual(self.p.delivery()["behavior"], "unverified")
        path.write_bytes(original)
        self.assertEqual(self.p.delivery()["behavior"], "pass")
        evidence = next(iter(bench.simulation.observations.values()))
        folder = self.p.meta / "mcp" / evidence["adapter_attempt"]
        binding = next(c["observation"] for i in bench.record["items"] for c in i["evidence"]
                       if c["kind"] == "runtime")
        target = folder / binding["filename"]
        target.write_text("changed", encoding="utf8")
        self.assertEqual(self.p.delivery()["simulation"], "evidence_invalid")
        self.assertEqual(self.p.delivery()["behavior"], "unverified")

    async def test_previous_claims_need_explicit_current_coverage_and_current_evidence(self):
        before = await self.finalized("fail")
        self.p.write_files(self.p.get()["version"], {"README.md": "Changed by mechanism fixture."})
        bench = self.new_bench()
        overview = bench.inspect()
        bench.save_behaviors([BEHAVIOR])
        self.assertEqual(overview["review_history"]["previous_review_ref"], before.folder.name)
        previous_failure = next(i for i in overview["review_history"]["items"] if i["item_id"] == "A5")
        self.assertEqual(previous_failure["detail_ref"], "history:item:A5")
        bench.read_many([{"ref": "file:src/main.cpp"}, {"ref": "report:review_history"},
                         {"ref": "report:changes"}, {"ref": previous_failure["detail_ref"]}])
        for history_ref in ("report:review_history", previous_failure["detail_ref"]):
            with self.assertRaises(VerificationInputError):
                bench.save_items([assessment(evidence=[{"ref": history_ref}])])
        bench.save_items(full_items())
        check = bench.check()
        self.assertFalse(check["valid"])
        self.assertEqual(len(check["comparison"]["missing_previous_items"]), 6)
        for item in list(bench.items.values()):
            draft = {k: v for k, v in item.items() if k in assessment()}
            draft["previous_item_ids"] = [item["item_id"]]
            bench.save_items([draft])
        checked = bench.check()
        self.assertTrue(checked["valid"], checked)
        rows = checked["comparison"]["items"]
        self.assertEqual(next(r for r in rows if r["previous_item_id"] == "A5")["status"], "unverified")
        bench.submit("Old runtime failure remains unverified, not resolved.")
        self.assertEqual(bench.record["comparison"]["missing_previous_items"], [])
        self.assertIn("跨轮问题追踪", (bench.folder / "review.md").read_text("utf8"))

    def test_legacy_runtime_repair_without_source_stays_in_report_but_is_not_dispatched(self):
        from hardware_claw.stages.project_review_records import dispatchable_repairs
        old = {"item_id": "A1", "scope": "runtime", "evidence": [{"kind": "runtime"}]}
        static = {"item_id": "A2", "scope": "static"}
        record = {"repair_requests": [old, static]}
        self.assertEqual(dispatchable_repairs(record), [static])
        self.assertEqual(record["repair_requests"], [old, static])

    async def test_comparison_resolved_persistent_regressed_new_and_history_are_distinct(self):
        from hardware_claw.stages.review_history import comparison_result
        history = {"previous_review_ref": "a" * 32, "previous_version": 1, "items": [
            {"item_id": "A1", "producer": "model_review", "verdict": "fail"},
            {"item_id": "A2", "producer": "model_review", "verdict": "fail"},
            {"item_id": "A3", "producer": "model_review", "verdict": "pass"}]}
        items = {key: {"item_id": key, "verdict": verdict, "previous_item_ids": old}
                 for key, verdict, old in [("A1", "pass", ["A1"]), ("A2", "fail", ["A2"]),
                                          ("A3", "fail", ["A3"]), ("A4", "fail", [])]}
        result = comparison_result(history, items, {})
        self.assertEqual([r["status"] for r in result["items"]], ["resolved", "persistent", "regressed"])
        self.assertEqual(result["new_failures"], ["A4"])

    async def test_prior_readiness_change_revokes_status_even_without_source_change(self):
        await self.finalized()
        build = self.p.meta / "build.json"
        value = json.loads(build.read_text("utf8"))
        value["source_sha256"] = "0" * 64
        atomic_json(build, value)
        self.assertEqual(self.p.get()["behavior"], "unverified")

    async def test_legacy_formal_report_without_pointer_is_read_only_and_tampered_pointer_cannot_hide_it(self):
        bench = await self.finalized("fail")
        pointer_path = self.p.meta / "review-status.json"
        pointer = json.loads(pointer_path.read_text("utf8"))
        pointer_path.unlink()
        self.assertEqual(self.p.get()["behavior"], "fail")
        self.assertFalse(pointer_path.exists())
        pointer["project_version"] -= 1
        atomic_json(pointer_path, pointer)
        self.assertEqual(self.p.get()["simulation"], "evidence_invalid")
        self.assertEqual(self.p.get()["behavior"], "unverified")

    async def test_mixed_failure_and_unknown_does_not_hide_persistent_failure(self):
        from hardware_claw.stages.review_history import comparison_result
        history = {"items": [{"item_id": "A1", "producer": "model_review", "verdict": "fail"}]}
        items = {"A1": {"item_id": "A1", "previous_item_ids": ["A1"], "verdict": "fail"},
                 "A2": {"item_id": "A2", "previous_item_ids": ["A1"], "verdict": "unverified"}}
        result = comparison_result(history, items, {})
        self.assertEqual(result["items"][0]["status"], "persistent")

    async def test_unchanged_not_applicable_is_not_a_new_unknown(self):
        from hardware_claw.stages.review_history import comparison_result
        history = {"items": [{"item_id": "A1", "producer": "model_review", "verdict": "not_applicable"}]}
        items = {"A1": {"item_id": "A1", "previous_item_ids": ["A1"], "verdict": "not_applicable"}}
        self.assertEqual(comparison_result(history, items, {})["items"][0]["status"], "not_applicable")

    async def test_interrupted_review_preserves_current_observation_without_acceptance(self):
        self.p.export(self.p.get()["version"])
        bench = self.new_bench()
        bench, result = await self.collect(bench)
        atomic_json(bench.folder / "context.json", bench.context)
        atomic_json(bench.folder / "failure.json", {"code": "TOKEN_BUDGET"})
        status = self.p.delivery()
        self.assertEqual((status["simulation"], status["behavior"]), ("observed", "unverified"))
        evaluation = status["evaluation"]
        self.assertEqual(evaluation["status"], "review_incomplete")
        self.assertEqual(evaluation["stop_reason"], "TOKEN_BUDGET")
        self.assertNotIn("review_ref", evaluation)
        self.assertEqual(evaluation["attempt_ref"], bench.folder.name)
        self.assertEqual(evaluation["session_count"], 1)
        self.assertFalse((bench.folder / "review.json").exists())
        from hardware_claw.coordinator.evidence import read_task_evidence
        indexed = read_task_evidence(self.c, "simulation", None, None, 0, 3000)
        self.assertEqual(indexed["simulation"], "observed")
        self.assertEqual(indexed["behavior"], "unverified")
        self.assertEqual(len(indexed["observations"]), 1)
        from hardware_claw.web import delivery_message
        text = delivery_message(status)
        self.assertIn("审查未完成：累计 token 预算到限", text)
        self.assertIn("功能未完全验证", text)
        self.assertEqual(self.c.state()["project"]["simulation"], "observed")

    async def test_completion_context_uses_exact_versions_and_never_promotes_drafts(self):
        from hardware_claw.coordinator.completion import review_context as details
        from hardware_claw.coordinator.completion import completion_message
        old = await self.finalized("fail")
        record = json.loads((old.folder / "review.json").read_text("utf8"))
        basis = {"version": record["project_version"], "handoff": record["stage_run_id"],
                 "report": record["run_id"], "item_ids": [i["item_id"] for i in record["repair_requests"]]}
        self.assertTrue(basis["item_ids"])
        self.assertFalse(details(self.p, self.p.delivery(), basis))
        self.p.write_files(basis["version"], {"README.md": "Modified revision."})
        project = self.p.delivery()
        self.assertNotIn("prior_repair", details(self.p, project, basis | {"handoff": "other"}))
        self.assertFalse(details(self.p, project | {"project_id": "other"}, basis))
        self.assertNotIn("prior_repair", details(self.p, project, basis | {"version": project["version"]}))
        bench = self.new_bench()
        atomic_json(bench.folder / "review-draft.json", {"items": {"B1": {
            "item_id": "B1", "actual": "Draft observation", "verdict": "fail"}}})
        project = project | {"evaluation": {"status": "review_incomplete", "version": project["version"],
            "attempt_ref": bench.folder.name, "stop_reason": "TOKEN_BUDGET"}}
        context = details(self.p, project, basis)
        text = completion_message("test", {}, dict(project=project, graph_nodes=[{"node":"repair","status":"completed"}],
            tokens_reported=None, model_responses=0, elapsed_seconds=0, status="completed", **context))
        for word in ("上版派修", "不是本版判定", "本版无正式结论", "非终稿", "Draft observation", "已提交修改"):
            self.assertIn(word, text)
        self.assertNotIn("正式审查：未通过", text)

    async def test_raw_observation_does_not_transfer_to_a_new_revision(self):
        self.p.export(self.p.get()["version"])
        await self.collect(self.new_bench())
        self.assertEqual(self.p.get()["simulation"], "observed")
        self.p.write_files(self.p.get()["version"], {"README.md": "New source revision."})
        self.assertEqual(self.p.get()["simulation"], "not_run")
        self.assertEqual(self.p.get()["behavior"], "not_run")

    async def test_unsubmitted_observation_tamper_does_not_fall_back_to_not_run(self):
        self.p.export(self.p.get()["version"])
        bench, result = await self.collect(self.new_bench())
        attempt = result["adapter_attempt"]
        target = self.p.meta / "mcp" / attempt / "result.json"
        target.write_text("changed", encoding="utf8")
        status = self.p.get()
        self.assertEqual(status["simulation"], "evidence_invalid")
        self.assertEqual(status["behavior"], "unverified")

    async def test_failed_start_is_not_reported_as_never_attempted_or_observed(self):
        self.p.export(self.p.get()["version"])
        async def failed_session(work, actions, token):
            raw = {"execution_status": "tool_error",
                   "records": [{"operation": "wokwi_start_simulation", "status": "error"}]}
            atomic_json(work / "result.json", raw)
            return raw
        self.fake_session = failed_session
        await self.collect(self.new_bench())
        status = self.p.get()
        self.assertEqual(status["simulation"], "execution_failed")
        self.assertEqual(status["behavior"], "unverified")
