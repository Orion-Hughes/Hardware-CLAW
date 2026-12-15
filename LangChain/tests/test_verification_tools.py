"""Tool boundaries and draft transactions; fixtures never assert hardware correctness."""
import copy
from types import SimpleNamespace
import unittest
from pydantic import ValidationError
from hardware_claw.contracts.verification import ObservationRule
from hardware_claw.contracts.verification_tools import CaseInput
from hardware_claw.stages.verification_context import planning_context, project_identity
from hardware_claw.stages.verification_workbench import VerificationWorkbench
from hardware_claw.tools.verification_tools import make_verification_tools
from tests import test_verification_planning as fixtures


class WorkbenchTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        await fixtures.PlannerTests.asyncSetUp(self)
        self.folder = self.project.meta / "verification_plans/tool-fixture"
        self.folder.mkdir(parents=True)
        self.context = planning_context(self.c, {"run_id":"fixture", "user_request":"fixture", "objective":"fixture"})
        self.bench = VerificationWorkbench(self.c, {"run_id":"fixture"}, self.folder, self.context)
        self.trace = SimpleNamespace(events=[])
        self.tools = {t.name:t for t in make_verification_tools(self.bench, self.trace)}

    async def asyncTearDown(self):
        await fixtures.PlannerTests.asyncTearDown(self)

    def call(self, name, **args):
        return self.tools[name].invoke(args)

    def read(self, **args):
        return self.call("read_verification_resources", requests=[args])["data"]["items"][0]

    def requirements(self, count=1):
        return self.call("save_verification_requirements", items=[
            {"description":f"mechanism requirement {i}", "source_line":1} for i in range(count)])

    def case(self, **updates):
        args = {"requirement_ids":["R1"], "reason":"fixture observation",
                "expected_observable":"manual review, not a hardware verdict",
                "steps":[{"action":"read", "channel":"serial", "expected":"inspect output"}]}
        return self.call("save_test_case", **(args | updates))

    async def test_overview_and_capabilities_are_compact_and_read_only(self):
        overview = self.call("inspect_project")["data"]
        caps = overview["capabilities"]
        self.assertFalse(caps["execution_available"])
        self.assertNotIn("operation", caps["outputs"]["serial"])
        self.assertNotIn("arguments", caps["outputs"]["serial"])
        self.assertNotIn("project_files", overview)
        self.assertEqual(project_identity(self.project), self.before)
        self.assertNotIn("run_test_case", self.tools)
        self.assertNotIn("write_project_files", self.tools)
        self.assertNotIn("get_test_capabilities", self.tools)
        self.assertNotIn("read_verification_resource", self.tools)
        self.assertEqual(self.call("inspect_project")["data"]["status"], "already_provided")
        self.assertIn("source_lines", overview)
        self.assertIn("readiness", overview)

    async def test_resources_have_registered_refs_and_explicit_continuation(self):
        ref = self.call("inspect_project")["data"]["documents"][0]["ref"]
        read = self.read(ref=ref, max_lines=1)
        self.assertLessEqual(len(read["text"]), 12000)
        self.assertIsNotNone(read["next_read"])
        self.assertEqual(read["next_read"]["start_line"], 2)
        unknown = self.read(ref="file:../../secret")
        self.assertEqual(unknown["error_code"], "UNKNOWN_RESOURCE")
        self.assertEqual(project_identity(self.project), self.before)

    async def test_failed_update_preserves_case_and_successful_update_reuses_id(self):
        self.requirements()
        first = self.case()
        self.assertEqual(first["data"]["case_id"], "T1")
        original = copy.deepcopy(self.bench.cases["T1"])
        bad = self.case(case_id="T1", steps=[{"action":"read", "channel":"missing", "expected":"x"}])
        self.assertEqual(bad["execution_status"], "error")
        self.assertEqual(self.bench.cases["T1"], original)
        good = self.case(case_id="T1", reason="changed review")
        self.assertEqual(good["data"]["case_id"], "T1")
        self.assertEqual(len(self.bench.cases), 1)
        self.assertEqual(project_identity(self.project), self.before)

    async def test_submit_forces_coverage_check_even_without_check_tool(self):
        self.requirements(2)
        self.case()
        rejected = self.call("submit_review", summary="cannot skip coverage")
        self.assertEqual(rejected["error_code"], "TEST_SUITE_INVALID")
        self.assertFalse((self.folder / "plan.json").exists())
        saved = self.call("submit_review", summary="remaining requirement is not observable",
                          gaps=[{"requirement_ids":["R2"], "reason":"fixture observation unavailable"}])
        self.assertEqual(saved["execution_status"], "ok")
        self.assertFalse(saved["data"]["execution_performed"])
        self.assertEqual(self.bench.record["functional_verdict"], "unverified")
        self.assertEqual(self.case(case_id="T1")["error_code"], "PLAN_FINALIZED")

    async def test_stale_project_stops_tools_before_mutation(self):
        self.requirements()
        self.project.write_files(self.project.get()["version"], {"README.md":"fixture changed"})
        result = self.case()
        self.assertEqual(result["error_code"], "STALE_PLAN")
        self.assertEqual(self.bench.cases, {})

    async def test_schema_errors_are_actionable_without_executing(self):
        response = self.call("save_test_case", invented_field=True)
        self.assertIn("INVALID_TOOL_ARGUMENT", response)
        self.assertEqual(self.bench.cases, {})
        self.assertEqual(self.trace.events[-1]["kind"], "tool_validation_feedback")
        self.assertEqual(self.trace.events[-1]["name"], "save_test_case")

    async def test_rule_variants_have_unambiguous_fields(self):
        self.requirements()
        rule = {"kind":"text", "operator":"contains", "value":"fixture",
                "basis_ref":"R1", "reason":"fixture text contract"}
        args = {"requirement_ids":["R1"], "reason":"fixture",
                "expected_observable":"fixture text",
                "steps":[{"action":"read", "channel":"serial", "expected":"fixture", "rule":rule}]}
        self.assertEqual(CaseInput.model_validate(args).steps[0].rule.value, "fixture")
        bad = copy.deepcopy(args)
        bad["steps"][0]["rule"].pop("value")
        bad["steps"][0]["rule"]["pattern"] = "fixture"
        result = self.call("save_test_case", **bad)
        self.assertIn("INVALID_TOOL_ARGUMENT", result)
        self.assertEqual(self.bench.cases, {})
        self.assertEqual(self.call("save_test_case", **args)["execution_status"], "ok")
        missing_basis = copy.deepcopy(args)
        del missing_basis["steps"][0]["rule"]["basis_ref"]
        saved = self.call("save_test_case", **missing_basis)
        self.assertEqual(saved["execution_status"], "ok", saved)
        self.assertEqual(saved["data"]["normalization"][0]["value"], "R1")

    async def test_registered_file_aliases_do_not_allow_arbitrary_paths(self):
        filename = next(iter(self.context["project_files"]))
        result = self.read(ref=filename)
        self.assertEqual(result["ref"], "file:" + filename)
        self.assertEqual(self.read(ref="../secret")["error_code"],
                         "UNKNOWN_RESOURCE")

    async def test_implementation_is_not_expected_value_specification(self):
        self.requirements()
        filename = next(iter(self.context["project_files"]))
        self.read(ref=filename)
        result = self.case(steps=[{"action":"read", "channel":"serial", "expected":"fixture",
            "rule":{"kind":"text", "operator":"contains", "value":"fixture",
                    "basis_type":"documentation", "basis_ref":"file:" + filename,
                    "reason":"implementation cannot prove correctness"}}])
        self.assertEqual(result["execution_status"], "error")
        self.assertEqual(result["issues"][0]["code"], "NOT_SPECIFICATION")
        self.assertEqual(result["valid_requirement_ids"], ["R1"])
        self.assertEqual(self.bench.cases, {})

    async def test_relative_numeric_baseline_indices_are_generated(self):
        self.requirements()
        baseline = {"kind":"numeric", "operator":"capture", "pattern":r"x=(?P<value>\d+)",
                    "basis_ref":"R1", "reason":"capture only"}
        relative = baseline | {"operator":"increases", "reason":"relative fixture"}
        result = self.case(steps=[
            {"action":"read", "channel":"serial", "expected":"baseline", "rule":baseline},
            {"wait_before_ms":100, "action":"read", "channel":"serial", "expected":"increase", "rule":relative}])
        self.assertEqual(result["execution_status"], "ok", result)
        case = self.bench.cases["T1"]
        self.assertEqual(case["timeline"]["events"][1]["rule"]["reference_event"], 0)
        self.assertFalse(case["compiled"]["observations"][0]["acceptance_eligible"])
        self.assertEqual(case["timeline"]["events"][1]["at_ms"], 100)
        with self.assertRaises(ValueError):
            ObservationRule.model_validate(baseline | {"value":0})

    async def test_requirement_baseline_is_not_changed_under_existing_cases(self):
        self.requirements()
        self.case()
        rejected = self.requirements(2)
        self.assertEqual(rejected["error_code"], "REQUIREMENTS_LOCKED")
        removed = self.call("remove_test_case", case_id="T1")
        self.assertEqual(removed["execution_status"], "ok")
        self.assertEqual(self.requirements(2)["execution_status"], "ok")

    async def test_action_and_rule_schemas_reject_irrelevant_fields(self):
        args = {"requirement_ids": ["R1"], "reason": "fixture", "expected_observable": "fixture"}
        invalid_steps = [
            {"action": "read", "channel": "serial", "expected": "fixture", "value": 1},
            {"action": "read", "channel": "serial"},
            {"action": "set", "channel": "fixture", "value": True},
            {"action": "set", "channel": "fixture", "value": float("inf")},
            {"action": "write", "channel": "serial", "value": "fixture", "expected": "not allowed"},
        ]
        for step in invalid_steps:
            with self.subTest(step=step), self.assertRaises(ValidationError):
                CaseInput.model_validate(args | {"steps": [step]})
        for update in ({"operator": "capture", "value": 1}, {"operator": "between", "value": 1},
                       {"operator": "increases", "compare_to": "previous"}):
            rule = {"kind": "numeric", "reason": "fixture", "pattern": r"x=(?P<value>\d+)", **update}
            with self.subTest(rule=rule), self.assertRaises(ValidationError):
                CaseInput.model_validate(args | {"steps": [
                    {"action": "read", "channel": "serial", "expected": "fixture", "rule": rule}]})

    async def test_ambiguous_basis_never_expands_coverage_or_mutates_case(self):
        self.requirements(2)
        first = self.case()
        original = copy.deepcopy(self.bench.cases["T1"])
        rule = {"kind": "text", "operator": "contains", "value": "fixture", "reason": "fixture"}
        rejected = self.case(case_id=first["data"]["case_id"], requirement_ids=["R1", "R2"], steps=[
            {"action": "read", "channel": "serial", "expected": "fixture", "rule": rule}])
        self.assertEqual(rejected["issues"][0]["code"], "AMBIGUOUS_BASIS")
        outside = self.case(steps=[{"action": "read", "channel": "serial", "expected": "fixture",
                                   "rule": rule | {"basis_ref": "R2"}}])
        self.assertEqual(outside["issues"][0]["code"], "BASIS_OUTSIDE_CASE")
        self.assertEqual(self.bench.cases["T1"], original)
        self.assertEqual(self.call("inspect_project", section="draft")["data"]["uncovered_requirement_ids"], ["R2"])

    async def test_preflight_returns_all_reference_and_baseline_issues_together(self):
        self.requirements(2)
        result = self.case(requirement_ids=["R1", "R2"], steps=[
            {"action": "read", "channel": "serial", "expected": "fixture",
             "rule": {"kind": "numeric", "operator": "increases", "pattern": r"x=(?P<value>\d+)",
                      "reason": "fixture"}},
            {"action": "read", "channel": "serial", "expected": "fixture",
             "rule": {"kind": "text", "operator": "contains", "value": "fixture", "basis_ref": "R3",
                      "reason": "fixture"}},
            {"action": "read", "channel": "unregistered", "expected": "fixture"},
        ])
        self.assertEqual({i["code"] for i in result["issues"]},
                         {"AMBIGUOUS_BASIS", "MISSING_BASELINE", "BASIS_OUTSIDE_CASE", "UNKNOWN_CHANNEL"})
        self.assertTrue(all(i["path"].startswith("steps[") for i in result["issues"]))
        self.assertEqual(self.bench.cases, {})
        self.assertEqual(self.bench.next_case, 1)

    async def test_documentation_errors_offer_targeted_read_without_reloading_overview(self):
        self.requirements()
        ref = next(iter(self.context["documents"]))
        rule = {"kind": "text", "operator": "contains", "value": "fixture",
                "basis_type": "documentation", "basis_ref": ref, "reason": "fixture"}
        result = self.case(steps=[{"action": "read", "channel": "serial", "expected": "fixture", "rule": rule}])
        issue = result["issues"][0]
        self.assertEqual(issue["code"], "SPECIFICATION_NOT_READ")
        self.read(**issue["read_request"])
        self.assertEqual(self.case(steps=[{"action": "read", "channel": "serial", "expected": "fixture",
                                         "rule": rule}])["execution_status"], "ok")

    async def test_overview_can_be_explicitly_restored_from_registered_resource(self):
        brief = self.call("inspect_project")["data"]
        repeated = self.call("inspect_project")["data"]
        restored = self.read(**repeated["refresh_request"])
        import json
        chunks = [restored["text"]]
        while restored["next_read"]:
            restored = self.read(**restored["next_read"])
            chunks.append(restored["text"])
        self.assertEqual(json.loads("\n".join(chunks))["source_lines"], brief["source_lines"])
        self.assertEqual(project_identity(self.project), self.before)
