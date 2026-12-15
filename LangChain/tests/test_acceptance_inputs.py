"""Host-only acceptance preparation and rule-contract tests; not hardware proof."""
import copy
import hashlib
import json
import tempfile
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch, AsyncMock

from hardware_claw.contracts.acceptance import AcceptanceItem, initial_report
from hardware_claw.contracts.verification import ObservationRule, Requirements, Scenario, Timeline, compile_timeline
from hardware_claw.coordinator import WorkflowError
from hardware_claw.projects.service import ProjectService, ROOT, atomic_json
from hardware_claw.adapters.compiler import fingerprint
from hardware_claw.stages.verification_inputs import prepare_acceptance_input
from hardware_claw.stages.verification import parse_json

SCENARIO = Scenario(test_id="T1", requirement_ids=["R1"], fault_type="nominal",
                    channel="serial", reason="software fixture", expected_observable="fixture")
IO = {
    "inputs": {"input": {"action": "set", "operation": "wokwi_set_control",
                        "arguments": {"partId": "fixture", "control": "position"}, "range": [0, 1]}},
    "outputs": {
        "serial": {"action": "read", "operation": "wokwi_read_serial", "arguments": {"clear": True}},
        "digital": {"action": "read", "operation": "wokwi_read_pin",
                    "arguments": {"partId": "fixture", "pin": "1"}},
        "status": {"action": "read", "operation": "wokwi_get_status", "arguments": {}},
    },
}


class InputTests(unittest.TestCase):
    def setUp(self):
        base = ROOT / "temp/acceptance-input-tests"
        base.mkdir(parents=True, exist_ok=True)
        self.tmp = tempfile.TemporaryDirectory(dir=base)
        self.addCleanup(self.tmp.cleanup)
        self.project = ProjectService.create("fixture", "software input fixture", "vscode", workspace=Path(self.tmp.name))
        self.project.update_design(0, {
            "goal": "software fixture", "simulation_only": True,
            "board_id": "esp32_s3_devkitc1_n32r16v", "components": [],
            "connections": [], "dependencies": [], "pin_defines": {}, "assumptions": [],
        })
        self.project.scaffold(1)
        self.project.write_files(2, {
            "src/main.cpp": '#include <Arduino.h>\nvoid setup(){Serial.begin(115200);Serial.println("HWCLAW_BOOT");}\nvoid loop(){}\n',
            "README.md": "Software fixture only, not functional proof.",
        })
        self.version = self.project.get()["version"]
        self.request = {"expected_project_version": self.version,
                        "user_request": "only plan", "original_request": "software input fixture"}

    def fake_build(self, *, log=False):
        attempt = uuid.uuid4().hex
        folder = self.project.meta / "builds" / attempt
        folder.mkdir(parents=True)
        artifacts = {}
        for name in ("firmware.bin", "firmware.elf"):
            data = b"TEST DOUBLE ONLY: " + name.encode()
            (folder / name).write_bytes(data)
            artifacts[name] = {"sha256": hashlib.sha256(data).hexdigest(), "path": str(folder / name)}
        report = {"version": self.version, "source_sha256": fingerprint(self.project._load()),
                  "verdict": "pass", "attempt": attempt, "artifacts": artifacts}
        if log:
            (folder / "build.log").write_bytes(b"TEST DOUBLE ONLY")
            report["log_sha256"] = hashlib.sha256(b"TEST DOUBLE ONLY").hexdigest()
        atomic_json(self.project.meta / "build.json", report)
        return folder

    def test_missing_build_is_planning_gap_not_functional_pass(self):
        before = self.project._load()
        with patch("hardware_claw.adapters.compiler.compile_project", new=AsyncMock(side_effect=AssertionError)), \
             patch("hardware_claw.adapters.wokwi_mcp.inspect", new=AsyncMock(side_effect=AssertionError)):
            result = prepare_acceptance_input(self.project, self.request)
        self.assertFalse(result["execution_ready"])
        self.assertEqual(result["functional_verdict"], "unverified")
        self.assertEqual(result["delivery"]["status"], "absent")
        self.assertTrue(any("BUILD_NOT_VERIFIED" in gap for gap in result["gaps"]))
        self.assertEqual(result["requirements_basis"]["planning_request"], "only plan")
        self.assertEqual(result["requirements_basis"]["original"], "software input fixture")
        self.assertEqual(self.project._load(), before)
        self.assertFalse((self.project.meta / "check.json").exists())

    def test_wrong_version_rejected_before_planning(self):
        with self.assertRaises(WorkflowError) as error:
            prepare_acceptance_input(self.project, self.request | {"expected_project_version": 0})
        self.assertEqual(error.exception.code, "VERIFICATION_VERSION_CONFLICT")

    def test_new_delivery_and_firmware_are_verified_without_execution(self):
        self.fake_build(log=True)
        self.project.check_files()
        self.project.export(self.version)
        result = prepare_acceptance_input(self.project, self.request)
        self.assertTrue(result["execution_ready"])
        self.assertEqual(result["build"]["status"], "verified")
        self.assertEqual(result["delivery"]["schema_version"], 3)
        self.assertEqual(result["delivery"]["handoff"]["producer"], "host_program")
        self.assertEqual(result["target"]["profile"]["flash_size"], "8MB")
        self.assertEqual(result["functional_verdict"], "unverified")
        self.assertFalse(result["simulation_execution_enabled"])

    def test_firmware_tamper_cannot_be_downgraded_to_missing_evidence(self):
        folder = self.fake_build()
        (folder / "firmware.bin").write_bytes(b"tampered")
        with self.assertRaises(WorkflowError) as error:
            prepare_acceptance_input(self.project, self.request)
        self.assertEqual(error.exception.code, "VERIFICATION_FIRMWARE_CHANGED")

    def test_stale_build_is_distinct_from_tampered_binary(self):
        self.fake_build()
        path = self.project.meta / "build.json"
        build = json.loads(path.read_text("utf-8"))
        build["source_sha256"] = "0" * 64
        atomic_json(path, build)
        with self.assertRaises(WorkflowError) as error:
            prepare_acceptance_input(self.project, self.request)
        self.assertEqual(error.exception.code, "VERIFICATION_BUILD_STALE")

    def test_retained_log_missing_is_integrity_failure(self):
        folder = self.fake_build(log=True)
        (folder / "build.log").unlink()
        with self.assertRaises(WorkflowError) as error:
            prepare_acceptance_input(self.project, self.request)
        self.assertEqual(error.exception.code, "VERIFICATION_BUILD_LOG_CHANGED")

    def test_modified_export_fails_readonly_check(self):
        self.fake_build()
        self.project.check_files()
        result = self.project.export(self.version)
        (Path(result["simulation_folder"]) / "_hwclaw/design.json").write_text("{}", encoding="utf-8")
        with self.assertRaises(WorkflowError) as error:
            prepare_acceptance_input(self.project, self.request)
        self.assertEqual(error.exception.code, "VERIFICATION_DELIVERY_CHANGED")

    def test_initial_results_cannot_claim_acceptance(self):
        context = prepare_acceptance_input(self.project, self.request)
        reqs = Requirements.model_validate({"requirements": [{"id": "R1", "description": "fixture", "source_line": 1}]})
        result = initial_report(context, reqs)
        self.assertEqual(result["overall"], "unverified")
        self.assertEqual(result["counts"]["unverified"], 1)
        item = result["items"][0]
        with self.assertRaises(ValueError):
            AcceptanceItem.model_validate(item | {"verdict": "pass", "actual": "compiler succeeded"})


class RuleTests(unittest.TestCase):
    def rule(self, **changes):
        return {"kind": "numeric", "operator": "eq", "value": 1,
                "pattern": r"x=(?P<value>[-+]?\d+(?:\.\d+)?)",
                "basis_type": "requirement", "basis_ref": "R1",
                "reason": "software contract fixture", **changes}

    def timeline(self, rule=None, channel="serial"):
        event = {"at_ms": 0, "action": "read", "channel": channel, "expected": "fixture"}
        if rule is not None:
            event["rule"] = rule
        return {"test_id": "T1", "requirement_ids": ["R1"], "duration_ms": 1, "events": [event]}

    def test_declarative_rule_is_compiled_but_not_executed(self):
        result = compile_timeline(Timeline.model_validate(self.timeline(self.rule())), SCENARIO, IO)
        observation = result["observations"][0]
        self.assertEqual(observation["rule"]["kind"], "numeric")
        self.assertTrue(observation["acceptance_eligible"])
        self.assertEqual(observation["basis_semantics"], "not_reviewed")
        self.assertEqual(observation["evidence_scope"], "firmware_serial_report_only")
        self.assertFalse(result["execution_performed"])
        self.assertEqual(result["functional_verdict"], "unverified")

    def test_relative_rule_requires_existing_same_extractor_baseline(self):
        data = self.timeline(self.rule())
        second = copy.deepcopy(data["events"][0])
        second["rule"] = self.rule(operator="increases", value=None, reference_event=0)
        data["events"].append(second)
        compile_timeline(Timeline.model_validate(data), SCENARIO, IO)
        for change in ({"reference_event": 1}, {"pattern": r"y=(?P<value>\d+)"}):
            broken = copy.deepcopy(data)
            broken["events"][1]["rule"].update(change)
            with self.assertRaises(ValueError):
                compile_timeline(Timeline.model_validate(broken), SCENARIO, IO)

    def test_invalid_rules_collect_no_executable_plan(self):
        variants = [
            self.rule(value=True), self.rule(value=float("nan")), self.rule(pattern="x=(.*)"),
            self.rule(pattern="["), self.rule(operator="between", upper=0),
            self.rule(tolerance=-1), self.rule(basis_ref=None),
            self.rule(operator="increases", value=None, reference_event=None),
            {"kind": "digital", "operator": "eq", "value": 3, "basis_ref": "R1", "reason": "fixture"},
            {"kind": "review", "operator": "eq", "value": 1, "reason": "fixture"},
        ]
        for raw in variants:
            with self.subTest(rule=raw), self.assertRaises(ValueError):
                ObservationRule.model_validate(raw)

    def test_channels_and_sources_are_not_model_invented(self):
        cases = [
            (self.rule(), "digital", ()),
            (self.rule(), "status", ()),
            (self.rule(basis_ref="R2"), "serial", ()),
            (self.rule(basis_type="documentation", basis_ref="not-provided"), "serial", ()),
            ({"kind": "digital", "operator": "eq", "value": 1, "basis_ref": "R1", "reason": "fixture"}, "serial", ()),
        ]
        for rule, channel, refs in cases:
            with self.subTest(channel=channel, rule=rule), self.assertRaises(ValueError):
                compile_timeline(Timeline.model_validate(self.timeline(rule, channel)), SCENARIO, IO, source_refs=refs)
        rule = self.rule(basis_type="documentation", basis_ref="provided-doc")
        compile_timeline(Timeline.model_validate(self.timeline(rule)), SCENARIO, IO, source_refs=("provided-doc",))

    def test_text_digital_manual_and_assumption_are_distinguished(self):
        rules = [
            ({"kind": "text", "operator": "contains", "value": "fixture", "basis_ref": "R1", "reason": "fixture"}, "serial", True),
            ({"kind": "digital", "operator": "eq", "value": 0, "basis_ref": "R1", "reason": "fixture"}, "digital", True),
            ({"kind": "review", "reason": "not observable"}, "status", False),
            (self.rule(basis_type="assumption", basis_ref="declared-assumption"), "serial", False),
            (None, "serial", False),
        ]
        for rule, channel, eligible in rules:
            result = compile_timeline(Timeline.model_validate(self.timeline(rule, channel)), SCENARIO, IO)
            self.assertEqual(result["observations"][0]["acceptance_eligible"], eligible)
        # Legacy textual criteria are preserved, not truncated to fit a new field.
        legacy = self.timeline()
        legacy["events"][0]["expected"] = "x" * 900
        result = compile_timeline(Timeline.model_validate(legacy), SCENARIO, IO)
        self.assertEqual(result["observations"][0]["rule"]["reason"], "x" * 900)

    def test_rules_cannot_attach_to_stimulus(self):
        data = self.timeline(self.rule())
        data["events"].insert(0, {"at_ms": 0, "action": "set", "channel": "input",
                                 "value": 0.5, "rule": {"kind": "review", "reason": "fixture"}})
        with self.assertRaises(ValueError):
            compile_timeline(Timeline.model_validate(data), SCENARIO, IO)

    def test_duplicate_json_keys_are_not_silently_overwritten(self):
        with self.assertRaises(ValueError):
            parse_json('{"test_id":"T1","test_id":"T2"}')
