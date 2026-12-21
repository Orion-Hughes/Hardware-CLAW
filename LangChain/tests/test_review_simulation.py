"""Offline observation mechanisms. All external execution/credentials are tripwired."""
import asyncio
import copy
import json
import tempfile
import unittest
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from pydantic import ValidationError
from langchain_core.messages import AIMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatResult

from hardware_claw.contracts.review_simulation import PrepareObservationInput, RunObservationInput
from hardware_claw.coordinator import Coordinator, TaskStore, WorkflowError
from hardware_claw.projects.service import ROOT, atomic_json
from hardware_claw.contracts.simulation_mcp import CI_QUOTA_EXHAUSTED, CI_QUOTA_NOTICE, MCPAction
from hardware_claw.adapters.wokwi_mcp import run_session
from hardware_claw.stages.project_review_context import review_context
from hardware_claw.stages.project_review_records import checked_review
from hardware_claw.stages.project_review_workbench import ProjectReviewWorkbench
from hardware_claw.stages.review_simulation import (SimulationPolicy, compile_observation, interval_gap,
                                                    measured_intervals, missed_gate, stimulus_context)
from hardware_claw.stages.verification import attach_verification
from hardware_claw.stages.verification_cases import VerificationInputError
from hardware_claw.stages.verification_context import project_identity
from hardware_claw.tools.review_simulation_tools import make_review_simulation_tools
from tests import test_vscode_delivery as fixtures
from tests.test_project_review import BEHAVIOR, EXPERIMENT, ReviewModel, assessment, full_items
from hardware_claw.stages.experiment_review import evidence_index, relative_windows
from hardware_claw.stages.experiment_compiler import compile_experiment, timeline
from hardware_claw.contracts.review_simulation import PrepareExperimentInput


class ObservationCompileTests(unittest.TestCase):
    def test_interval_gap_diagnoses_unreached_stimulus_before_missing_endpoint(self):
        plan = {"named": {"labels": ["ready", "change"]}}
        obs = {"halt": {"action_index": 0, "reason": "not_triggered"}}
        ex = {"stimulus_index": 1, "stimulus": "change"}
        for available in (True, False):
            d = interval_gap(plan, obs, ex, ["a", "b"], can_retry=available)
            self.assertIn("ready", d["timing_gap"])
            self.assertIn("未执行刺激 change", d["timing_gap"])
            self.assertEqual("retry" in d, available)
        obs["halt"]["action_index"] = None
        self.assertNotIn("retry", interval_gap(plan, obs, ex, ["a", "b"], can_retry=True))

    def test_interval_gap_distinguishes_prior_event_missing_binding_and_clock_break(self):
        actual = {"inputs": [dict(kind="input_sent", seq=5, action=0)],
                  "events": {"a":{"first":{"seq":6}}, "b":{"first":{"seq":2}}}}
        def diagnose():
            return interval_gap({}, {"actual_timeline":actual}, {"stimulus_index":0},
                                ["a","b"], can_retry=True)["timing_gap"]
        self.assertIn("刺激前", diagnose())
        actual["events"]["b"]["last"] = {"seq":7}
        self.assertIn("未形成", diagnose())
        actual["firmware_edges"] = [dict(seq=6, event="a"), dict(seq=7, event="b", from_seq=6)]
        self.assertIn("绑定读数", diagnose())
        actual["omitted_edges"] = 1
        self.assertIn("不完整", diagnose())
        actual.clear()
        actual.update(events={"a": {"first":{"seq":1}}})
        self.assertIn("发送记录", diagnose())
        self.assertIn("未记录到", interval_gap({}, {"actual_timeline":actual}, {},
                                               ["a","b"], can_retry=True)["timing_gap"])

    def test_stimulus_context_is_bounded_by_next_send_and_never_claims_acceptance(self):
        actual = dict(inputs=[dict(kind="input_sent", seq=4, action=1, step="a"),
                              dict(kind="release_sent", seq=6, action=3, step="a"),
                              dict(kind="input_sent", seq=8, action=4, step="b")],
                      firmware_edges=[dict(seq=i, event=e, firmware_ms=100*i)
                                      for i, e in [(3, "begin"), (7, "exit"), (9, "other")]])
        a = stimulus_context(actual, 1)
        self.assertEqual(a["previous_listed_edge"]["seq"], 3)
        self.assertEqual(a["next_send_seq"], 6)
        self.assertIsNone(a["first_listed_edge_before_next_send"])
        b = stimulus_context(actual, 4)
        self.assertEqual(b["first_listed_edge_before_next_send"]["event"], "other")
        self.assertIsNone(b["next_send_seq"])
        for index in (None, 3, 17):
            self.assertIsNone(stimulus_context(actual, index))

    def test_gate_diagnosis_distinguishes_earlier_event_from_timeout(self):
        plan = {"named": {"labels": ["input", "wait"], "steps": [
            dict(id="wait", op="wait_event", event="changed", timeout_ms=5000)]},
            "actions": [{}, {"arguments": {"since_action": 0}}]}
        actual = {"inputs": [dict(kind="input_sent", action=0, step="input", seq=12)],
                  "events": {"changed": {"first": {"seq": 7}}}}
        obs = dict(halt=dict(reason="not_triggered", action_index=1), actual_timeline=actual)
        self.assertEqual(missed_gate(plan, obs)["previous_event_seq"], 7)
        plan["timeline"] = {"actions": [{}, {"held_controls": {
            "key.pressed": {"value":1, "from_index":0}, "dial.x": {"value":0, "from_index":4}}}]}
        hint = missed_gate(plan, obs)
        self.assertEqual(hint["send_seq"], {"key.pressed":12, "dial.x":None})
        self.assertIn("固件读数", hint["scope"])
        actual["events"]["changed"]["last"] = {"seq": 15}
        self.assertNotIn("previous_event_seq", missed_gate(plan, obs))
        self.assertIsNone(missed_gate({}, obs))
        self.assertIsNone(missed_gate(plan, {}))

    def test_intervals_must_be_after_stimulus_and_in_same_behaviors_formal_windows(self):
        observation = dict(actual_timeline={
            "inputs": [{"kind": "input_sent", "seq": 5, "action": 0}],
            "firmware_edges": [
                dict(seq=2, event="start", firmware_ms=0),
                dict(seq=3, event="end", firmware_ms=4, from_seq=2, delta_ms=4),
                dict(seq=8, event="start", firmware_ms=10),
                dict(seq=12, event="end", firmware_ms=30, from_seq=8, delta_ms=20)]},
            records=[dict(window_summary=dict(serial_seq_range=r)) for r in ([2,8],[10,12])],
            read_results=[dict(step_index=i+1, adapter_record_index=i, operation="wait_serial",
                               evidence_ref="registered") for i in range(2)])
        ex = dict(stimulus_index=0, read_indices=[1,2])
        pair = ["start", "end"]
        self.assertEqual(measured_intervals(observation, ex, pair),
                         [dict(seq=[8,12], firmware_ms=[10,30], delta_ms=20)])
        for change in ({"read_indices":[1]}, {"read_indices":[2]}, {"stimulus_index":9}):
            self.assertFalse(measured_intervals(observation, ex | change, pair))
        self.assertFalse(measured_intervals(observation, ex, ["?", "end"]))
        observation["read_results"][0].pop("evidence_ref")
        self.assertFalse(measured_intervals(observation, ex, pair))

    def test_bound_endpoints_do_not_borrow_another_cycle_from_a_shared_trace(self):
        plan = dict(named=dict(labels=["pulse", "first", "second", "trace"],
                               steps=[dict(id=k, op="wait_event", event="end") for k in ("first", "second")]))
        actual = dict(inputs=[dict(kind="input_sent", seq=1, action=0),
                              dict(kind="release_sent", seq=3, action=0)],
                      events={"start":{"first":{"seq":2}}, "end":{"first":{"seq":4}}},
                      firmware_edges=[dict(seq=2, event="start", firmware_ms=10),
                                      dict(seq=4, event="end", firmware_ms=30, from_seq=2, delta_ms=20),
                                      dict(seq=5, event="start", firmware_ms=60),
                                      dict(seq=6, event="end", firmware_ms=90, from_seq=5, delta_ms=30)])
        obs = dict(actual_timeline=actual,
                   records=[dict(window_summary=dict(serial_seq_range=span), window_outcome="triggered")
                            for span in ([4,4], [6,6], [2,6])],
                   read_results=[dict(step_index=i, adapter_record_index=i-1, evidence_ref="bound",
                                      operation="sample_serial" if i == 3 else "wait_serial") for i in (1,2,3)])
        pair = ["start", "end"]
        def deltas(*indices):
            ex = dict(stimulus_index=0, read_indices=indices)
            return [t["delta_ms"] for t in measured_intervals(obs, ex, pair, plan=plan)]
        self.assertEqual(deltas(1,3), [20])
        self.assertEqual(deltas(2,3), [30])
        self.assertEqual(deltas(1,2,3), [20,30])
        self.assertEqual(deltas(3), [20,30])  # Deliberate fixed window without endpoint waits.
        obs["records"][0]["window_outcome"] = "not_triggered"
        self.assertEqual(deltas(1,3), [])
        obs["records"][0]["window_outcome"] = "triggered"
        actual["firmware_edges"][1].pop("from_seq")
        self.assertEqual(deltas(1,3), [])
        gap = interval_gap(plan, obs, dict(stimulus_index=0, read_indices=[1,3]), pair, can_retry=True)
        self.assertIn("其他轮次", gap["timing_gap"])

    def test_reverse_index_reports_exact_mentions_without_assigning_evidence(self):
        checks = [dict(behavior_id="B1", evidence=["pre"], comparison="pre、pre-2 和 pre-2，extra_1；不可匹配 pre-21"),
                  dict(behavior_id="B2", evidence=["pre", "pre-2"], comparison="pre-2,pre; extra_10")]
        plan = dict(named=dict(checks=checks),
            actions=[dict(arguments={"pin": "IO1"}), dict(arguments={}), dict(arguments={})],
            reads=[dict(step_id=name, action_index=i, channel="test") for i,name in enumerate(("pre","pre-2","extra_1"))])
        index = evidence_index(plan)
        self.assertEqual(index["mentioned_not_bound"], {"B1": ["extra_1", "pre-2"]})
        self.assertEqual(index["read_map"]["pre"], {"channel": "test", "for": ["B1", "B2"], "pin": "IO1"})
        self.assertEqual(index["read_map"]["extra_1"]["for"], [])
        self.assertEqual(checks[0]["evidence"], ["pre"])

    def test_centered_reads_use_each_own_hold_without_extending_or_restoring_set(self):
        args = PrepareExperimentInput.model_validate(dict(objective="compare",
            steps=[dict(id="a", op="set", channel="sensor.position", value=.3, duration_ms=1300),
                   dict(id="b", op="set", channel="sensor.position", value=.7, duration_ms=12000),
                   dict(id="c", op="press", channel="button.pressed", duration_ms=800)],
            observations=[dict(id="first", op="observe", during="a", duration_ms=700),
                          dict(id="second", op="snapshot", during="b", part_id="panel"),
                          dict(id="third", op="snapshot", during="c", channel="sensor:OUT")],
            checks=[dict(behavior_id="B1", stimulus="b", evidence=["first","second","third"],
                         comparison="compare before and after")])).model_dump(exclude_none=True)
        actions, labels, checks = compile_experiment({"io_map": self.io, "capabilities": {}, "project_version": 1},
            args["steps"], args["checks"], args["observations"])
        view = timeline(actions, labels)
        samples = [view["actions"][i] for i in checks[0]["read_indices"]]
        self.assertEqual([r["start_wait_ms"][0] for r in samples], [300, 7300, 13700])
        self.assertTrue(all("next_input" not in r for r in samples))
        self.assertEqual(view["total_wait_ms"], [14100, 14100])
        self.assertEqual([a["arguments"]["value"] for a in actions if a["operation"] == "wokwi_set_control"],
                         [.3, .7, 1, 0])

    def test_centering_never_silently_changes_stimulus_or_requested_offset(self):
        ctx = {"io_map": self.io, "capabilities": {}, "project_version": 1}
        step = dict(id="a", op="set", channel="sensor.position", value=.3, duration_ms=500)
        sample = dict(id="r", op="observe", during="a", duration_ms=300)
        for change in ({"duration_ms": 500}, {"after":"a"}, {"offset_ms": 20}, {"during":None}):
            with self.subTest(change=change), self.assertRaises(ValueError):
                compile_experiment(ctx, [step], [], [sample | change])
        with self.assertRaisesRegex(ValueError, "during needs"):
            compile_experiment(ctx, [dict(id="a", op="delay", duration_ms=1000)], [], [sample])

    def test_relative_read_windows_preserve_gate_correlation_and_buffer_scope(self):
        actions = [
            dict(operation="wait_serial", arguments={"timeout_ms": 8000}),
            dict(operation="sample_serial", arguments={"duration_ms": 500}, offset_ms=0),
            dict(operation="wait_serial", arguments={"timeout_ms": 700}),
            dict(operation="wait", arguments={"milliseconds": 600}),
            dict(operation="wokwi_write_serial", arguments={"text": "x"}),
            dict(operation="sample_serial", arguments={"duration_ms": 400}, offset_ms=0),
            dict(operation="wait", arguments={"milliseconds": 350}),
            dict(operation="sample_serial", arguments={"duration_ms": 50, "since_action": 4}),
        ]
        plan = {"timeline": timeline(actions, list("abcdefgh")),
                "experiments": [{"behavior_id": "B1", "stimulus_index": 4, "read_indices": [1, 5, 7]},
                                {"behavior_id": "B2", "stimulus_index": None, "read_indices": [1]}]}
        before, concurrent, later = relative_windows(plan)
        self.assertEqual((before["start"], before["end"]), ([-1300, -600], [-800, -100]))
        self.assertEqual((concurrent["start"], concurrent["end"]), ([0, 0], [400, 400]))
        self.assertEqual((later["start"], later["buffer_from"]), ([350, 350], [0, 0]))
        self.assertEqual((later["stimulus"], later["read"]), ("e", "h"))

    def setUp(self):
        self.io = {"inputs": {
            "sensor.position": {"action": "set", "operation": "wokwi_set_control",
                "arguments": {"partId": "sensor", "control": "position"}, "range": [0, 1], "type": "float"},
            "button.pressed": {"action": "set", "operation": "wokwi_set_control",
                "arguments": {"partId": "button", "control": "pressed"}, "range": [0, 1], "type": "int"},
            "serial": {"action": "write", "operation": "wokwi_write_serial", "arguments": {}}},
            "outputs": {
                "serial": {"action": "read", "operation": "wokwi_read_serial", "arguments": {"clear": True}},
                "sensor:OUT": {"action": "read", "operation": "wokwi_read_pin",
                               "arguments": {"partId": "sensor", "pin": "OUT"}},
                "status": {"action": "read", "operation": "wokwi_get_status", "arguments": {}}}}

    def test_channels_compile_to_host_bound_actions_without_expected_outputs(self):
        request = PrepareObservationInput.model_validate({"objective": "fixture only", "steps": [
            {"action": "set", "channel": "sensor.position", "value": .5},
            {"action": "write", "channel": "serial", "value": "fixture input"},
            {"action": "read", "channel": "serial", "wait_before_ms": 15000, "clear": False},
            {"action": "read", "channel": "sensor:OUT"}]})
        actions, reads, wait = compile_observation(request.model_dump()["steps"], self.io)
        self.assertEqual([a["operation"] for a in actions], [
            "wokwi_set_control", "wokwi_write_serial", "wait", "wait", "wokwi_read_serial", "wokwi_read_pin"])
        self.assertEqual([a["arguments"]["milliseconds"] for a in actions if a["operation"] == "wait"], [10000, 5000])
        self.assertEqual(actions[0]["arguments"], {"partId": "sensor", "control": "position", "value": .5})
        self.assertEqual(reads[0]["action_index"], 4)
        self.assertEqual(reads[0]["adapter_record_index"], 5)
        self.assertFalse(actions[4]["arguments"]["clear"])
        self.assertEqual(wait, 15000)

    def test_channel_value_and_clear_errors_are_collected(self):
        steps = [
            {"action": "set", "channel": "missing", "value": 0},
            {"action": "set", "channel": "button.pressed", "value": .5},
            {"action": "set", "channel": "sensor.position", "value": 2},
            {"action": "read", "channel": "sensor:OUT", "clear": True}]
        with self.assertRaises(VerificationInputError) as caught:
            compile_observation(steps, self.io)
        self.assertEqual(len(caught.exception.issues), 4)
        self.assertIn("sensor.position", str(caught.exception.issues))

    def test_expanded_action_and_wait_budget_not_just_input_step_count(self):
        for steps in (
            [{"action": "read", "channel": "serial", "wait_before_ms": 1000}] * 33,
            [{"action": "read", "channel": "serial", "wait_before_ms": 40000}] * 2,
            [{"action": "set", "channel": "sensor.position", "value": 0}],
        ):
            with self.subTest(steps=steps), self.assertRaises(VerificationInputError):
                compile_observation(steps, self.io)

    def test_model_cannot_enable_or_supply_paths_rules_code_or_mcp_arguments(self):
        for extra in ({"enabled": True}, {"projectPath": "D:/"}, {"actions": []}):
            with self.subTest(extra=extra), self.assertRaises(ValidationError):
                PrepareObservationInput.model_validate({"objective": "fixture",
                    "steps": [{"action": "read", "channel": "serial"}], **extra})
        for extra in ({"enable": True}, {"force": True}, {"token": "not-a-real-secret"}):
            with self.assertRaises(ValidationError):
                RunObservationInput.model_validate({"plan_id": "a" * 32, **extra})
        with self.assertRaises(ValidationError):
            PrepareObservationInput.model_validate({"objective": "fixture", "steps": [
                {"action": "read", "channel": "serial", "expected": "hardcoded answer"}]})


class ObservationModel(ReviewModel):
    """Tests tool routing using the real graph, not a real model or simulator."""
    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        def received(name):
            return [json.loads(m.content) for m in messages if isinstance(m, ToolMessage) and m.name == name]
        if self.mode == "fail_after_observation" and received("run_simulation_observation"):
            raise RuntimeError("offline injected model failure after observation")
        name, args = None, {}
        if "prepare_simulation_observation" in self._tools and received("save_review_behaviors"):
            if not received("prepare_simulation_observation"):
                name, args = "prepare_simulation_observation", {"objective": "Offline preparation fixture",
                    "steps": [{"action": "read", "channel": "serial", "wait_before_ms": 10}], "experiments": [EXPERIMENT]}
            elif not received("run_simulation_observation"):
                plan = received("prepare_simulation_observation")[0]["data"]["plan_id"]
                name, args = "run_simulation_observation", {"plan_id": plan}
        if (self.mode == "runtime_pass" and received("run_simulation_observation")
                and received("read_review_resources") and not received("save_review_items")):
            observation = received("run_simulation_observation")[0]["data"]
            items = full_items()
            items[4] = assessment("runtime_quality", scope="runtime",
                evidence=[{"ref": observation["read_results"][0]["evidence_ref"]}])
            name, args = "save_review_items", {"items": items}
        if name:
            return ChatResult(generations=[ChatGeneration(message=AIMessage(content="", tool_calls=[
                {"name": name, "args": args, "id": f"{len(messages)}-{name}"}],
                usage_metadata={"input_tokens": 10, "output_tokens": 2, "total_tokens": 12}))])
        return super()._generate(messages, stop=stop, run_manager=run_manager, **kwargs)


class ObservationRuntimeTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.fixture = fixtures.VSCodeTests()
        self.fixture.setUp()
        self.p = self.fixture.p
        self.p.check_files()
        self.fixture.fake_build()
        self.store = TaskStore(self.fixture.base / "tasks")
        self.c = Coordinator(self.store.create(project_id=self.p.id), store=self.store, project=self.p)
        self.c.begin_turn("Offline observation fixture")
        self.folder = self.fixture.base / "review"
        self.folder.mkdir()
        self.request = {"run_id": "a" * 32, "expected_project_version": self.p.get()["version"],
                        "user_request": "offline observation", "objective": "fixture only"}
        self.context = review_context(self.c, self.request)
        self.before = project_identity(self.p)
        self.bench = self.make_bench()
        self.trace = SimpleNamespace(events=[], business_tool_names=set())
        self.tools = {t.name: t for t in make_review_simulation_tools(self.bench, self.trace)}
        # An accidental real RPC/process/credential access must fail these tests.
        self.patches = [
            patch("hardware_claw.adapters.wokwi_mcp.read_token", side_effect=AssertionError("no credentials")),
            patch("hardware_claw.adapters.wokwi_mcp.select_backend", side_effect=AssertionError("no backend")),
            patch("hardware_claw.adapters.wokwi_mcp.run_session", new=AsyncMock(side_effect=AssertionError("no RPC"))),
            patch("hardware_claw.adapters.compiler.compile_project", new=AsyncMock(side_effect=AssertionError("no compile"))),
            patch("hardware_claw.adapters.simulator.simulate", new=AsyncMock(side_effect=AssertionError("no CLI"))),
            patch("asyncio.create_subprocess_exec", new=AsyncMock(side_effect=AssertionError("no subprocess"))),
        ]
        self.mocks = [p.start() for p in self.patches]

    async def asyncTearDown(self):
        for item in reversed(self.patches):
            item.stop()
        self.fixture.doCleanups()

    def make_bench(self, policy=None):
        bench = ProjectReviewWorkbench(self.c, self.request, self.folder, copy.deepcopy(self.context), simulation_policy=policy)
        bench.inspect()
        bench.save_behaviors([BEHAVIOR | {"observable": getattr(self, "fixture_observable", "serial")}])
        return bench

    def prepare(self, bench=None):
        sim = (bench or self.bench).simulation
        return sim.prepare("Observe fixture only", [
            {"action": "read", "channel": "serial", "wait_before_ms": 100, "clear": True}])

    async def test_retry_changes_prefix_when_gate_event_already_happened(self):
        sim = self.bench.simulation
        steps = [dict(id="key", op="set", channel="key.pressed", value=1),
                 dict(id="gate", op="wait_event", event="edge", timeout_ms=5000)]
        self.bench.context["capabilities"]["observability"] = {"events": {"edge": {"contains": "[edge]"}}}
        self.bench.context["io_map"]["inputs"]["key.pressed"] = dict(
            action="set", operation="wokwi_set_control", range=[0, 1], type="int",
            arguments={"partId": "key", "control": "pressed"})
        checks = [dict(behavior_id="B1", stimulus="key", evidence=["gate"], comparison="responds")]
        with patch.object(sim, "prepare_mcp", return_value={}) as save:
            sim.prepare_experiment("first", steps, checks)
            sim.plans["p"] = {"named": save.call_args.kwargs["named"], "actions": save.call_args.args[1]}
            sim.observations["o"] = {"plan_id": "p", "halt": dict(reason="not_triggered", action_index=1),
                "actual_timeline": {"inputs": [dict(kind="input_sent", action=0, step="key", seq=7)],
                                    "events": {"edge": {"first": {"seq": 3}}}}}
            with self.assertRaisesRegex(ValueError, "重复上次"):
                sim.prepare_experiment("retry", [steps[0], steps[1] | {"timeout_ms": 15000}], checks)
            sim.prepare_experiment("different", [steps[0] | {"value": 0}, steps[1]], checks)

    async def test_review_followup_is_advisory_and_respects_session_limit(self):
        bench = self.make_bench(SimulationPolicy(enabled=True, max_sessions=2))
        bench.items["A1"] = dict(scope="runtime", priority="required", verdict="unverified",
                                 behavior_ids=["B1"], item_id="A1")
        self.assertIsNone(bench._followup())
        bench.simulation.observations["o"] = {"execution_performed": True}
        bench.simulation.sessions_used = 1
        self.assertEqual(bench._followup()["unverified"], {"B1": "A1"})
        bench.behaviors["B1"]["firmware_interval"] = ["?", "done"]
        self.assertIsNone(bench._followup())
        bench.behaviors["B1"]["firmware_interval"] = None
        bench.simulation.sessions_used = 2
        self.assertIsNone(bench._followup())

    async def test_quota_stops_only_this_review_and_keeps_previous_evidence(self):
        from hardware_claw.coordinator.followup import evidence_offer
        from hardware_claw.coordinator.completion import delivery_lines
        from hardware_claw.projects.review_status import review_highlights
        policy = SimulationPolicy(enabled=True, max_sessions=3)
        bench = self.make_bench(policy)
        sim = bench.simulation
        first, second = self.prepare(bench), self.prepare(bench)
        with patch("hardware_claw.adapters.wokwi_mcp.run_session", side_effect=self.fake_session), \
             patch("hardware_claw.adapters.wokwi_mcp.read_token", return_value="OFFLINE_FIXTURE"), \
             patch("hardware_claw.adapters.wokwi_mcp.CLI", Path(__file__)):
            prior = await sim.run(first["plan_id"])
        sim.executor = AsyncMock(return_value=dict(execution_status="tool_error", attempt="a"*32,
            records=[{"operation":"wokwi_start_simulation","status":"tool_error"}], error_code=CI_QUOTA_EXHAUSTED))
        failed = await sim.run(second["plan_id"])
        self.assertEqual(failed["error_code"], CI_QUOTA_EXHAUSTED)
        self.assertIn(CI_QUOTA_NOTICE, failed["note"])
        self.assertFalse(failed["execution_performed"])
        self.assertTrue(sim.execution_performed)
        self.assertEqual(failed["sessions_remaining"], 0)
        self.assertTrue(sim.capabilities()["execution_enabled"])
        self.assertFalse(bench.overview()["execution_available"])
        self.assertFalse(sim.capabilities()["execution_available"])
        third = self.prepare(bench)
        self.assertIn(CI_QUOTA_NOTICE, third["next_action"])
        with patch.object(sim, "_preflight", side_effect=AssertionError("must not preflight")):
            with self.assertRaises(WorkflowError) as caught:
                await sim.run(third["plan_id"])
            self.assertEqual(caught.exception.code, CI_QUOTA_EXHAUSTED)
            self.assertTrue((await sim.run(second["plan_id"]))["reused_record"])
        sim.executor.assert_awaited_once()
        self.assertEqual(sim.sessions_used, 2)
        self.assertIn("TRANSPORT_FIXTURE_ONLY", sim.read(prior["observation_id"], "response-001.json")["content"])
        bench.items["A1"] = dict(scope="runtime", priority="required", verdict="unverified",
                                 behavior_ids=["B1"], item_id="A1")
        self.assertIsNone(bench._followup())
        report = {"simulation_observations": [prior, failed], "items": []}
        self.assertIsNone(evidence_offer(self.c, report, {}))
        self.assertIn(CI_QUOTA_NOTICE, delivery_lines(dict(project_id="test", version=1,
            evaluation={"highlights": review_highlights(report)})))
        self.assertEqual(self.make_bench(policy).simulation.sessions_remaining, 3)

    async def test_transient_launch_error_does_not_block_fresh_plan(self):
        bench = self.make_bench(SimulationPolicy(enabled=True, max_sessions=3))
        sim = bench.simulation
        sim.executor = AsyncMock(return_value=dict(execution_status="tool_error", attempt="a"*32,
            records=[{"operation":"wokwi_start_simulation","status":"tool_error"}]))
        for remaining in (2, 1):
            result = await sim.run(self.prepare(bench)["plan_id"])
            self.assertEqual(result["sessions_remaining"], remaining)
        self.assertEqual(sim.executor.await_count, 2)

    async def test_plan_must_be_immutable_and_current_before_reserving(self):
        bench = self.make_bench(SimulationPolicy(enabled=True, max_sessions=1))
        sim = bench.simulation
        def make():
            return sim.prepare_mcp("diagnostic", [{"operation":"wokwi_read_serial"}], experiments=[EXPERIMENT])
        plan = make()
        pid = plan["plan_id"]
        async def blocked(ident, code):
            with self.assertRaises(WorkflowError) as caught:
                await sim.run(ident)
            self.assertEqual(caught.exception.code, code)
            self.assertEqual(sim.sessions_used, 0)
        self.assertEqual(sim.coverage()["bindings"]["B1"], [{"plan_id": pid, "observation_id": None}])
        (sim.folder / f"plan-{pid}.json").write_text("{}", "utf8")
        await blocked(pid, "OBSERVATION_PLAN_CHANGED")
        second = make()
        bench.behaviors["B1"]["expected"] = "Different behavior"
        self.assertEqual(sim.coverage()["unplanned"], ["B1"])
        await blocked(second["plan_id"], "PLAN_BEHAVIOR_CHANGED")

    async def test_evidence_limits_are_advisory_and_specific_to_current_channels(self):
        row = BEHAVIOR | {"observable": "waveform"}
        saved = self.bench.save_behaviors([row, BEHAVIOR])
        self.assertEqual(set(saved["unavailable"]), {"B2"})
        result = self.tools["prepare_experiment"].invoke(dict(objective="Probe waveform",
            steps=[dict(id="capture", op="observe", duration_ms=200)],
            checks=[dict(behavior_id="B2", evidence=["capture"], comparison="measure period")]))
        self.assertIn("VCD", result["issues"][0])
        self.bench.context["io_map"]["outputs"]["vcd"] = {}
        self.assertNotIn("unavailable", self.bench.save_behaviors([row]))

    async def test_tool_returns_all_invalid_bindings_without_saving_partial_plan(self):
        tool = self.tools["prepare_experiment"]
        result = tool.invoke(dict(objective="Compare responses",
            steps=[dict(id="capture", op="observe", duration_ms=200)],
            checks=[dict(behavior_id=bid, evidence=["capture"], comparison="initial value")
                    for bid in ("B1", "B2", "B3")]))
        self.assertEqual(result["execution_status"], "error", result)
        self.assertEqual([issue.split(":")[0] for issue in result["issues"]], ["B2", "B3"])
        self.assertFalse(self.bench.simulation.plans)
        self.assertFalse(list(self.bench.simulation.folder.glob("plan-*.json")))

    async def test_preview_exposes_background_evidence_without_approval_tool(self):
        plan = self.tools["prepare_experiment"].invoke(dict(objective="Collect during an input",
            steps=[dict(id="send", op="set", channel="serial", value="input")],
            observations=[dict(id="sample", op="observe", after="send", duration_ms=1000),
                          dict(id="extra", op="observe", after="send", offset_ms=1200, duration_ms=500)],
            checks=[dict(behavior_id="B1", stimulus="send", evidence=["sample"], comparison="response; extra 辅助")]))
        self.assertEqual(plan["execution_status"], "ok", plan)
        self.assertEqual(plan["data"]["mentioned_not_bound"], {"B1":["extra"]})
        self.assertEqual(plan["data"]["bindings"], {"B1":["sample"]})
        self.assertNotIn("review_experiment", self.tools)
        self.assertNotIn("review_experiment", self.bench.simulation.capabilities()["tools"])
        self.assertEqual(plan["data"]["unplanned"], [])
        self.assertNotIn("run_simulation_observation", plan["data"]["next_action"])
        window, = plan["data"]["relative_windows_ms"]
        self.assertEqual((window["read"], window["start"], window["end"]), ("sample", [0, 0], [1000, 1000]))
        self.assertIsNone(self.bench.draft()["simulation"]["experiment_coverage"]["bindings"]["B1"][0]["observation_id"])
        self.assertEqual(self.bench.simulation.sessions_used, 0)

    async def test_named_plan_runs_directly_with_host_permission(self):
        bench = self.make_bench(SimulationPolicy(enabled=True, max_sessions=1))
        tools = {t.name: t for t in make_review_simulation_tools(bench, self.trace)}
        plan = tools["prepare_experiment"].invoke(dict(objective="Baseline",
            steps=[dict(id="capture", op="observe", duration_ms=200)],
            checks=[dict(behavior_id="B1", evidence=["capture"], comparison="initial value")]))["data"]
        self.assertIn("run_simulation_observation", plan["next_action"])
        with patch("hardware_claw.adapters.wokwi_mcp.run_session", side_effect=self.fake_session) as transport, \
             patch("hardware_claw.adapters.wokwi_mcp.read_token", return_value="OFFLINE_FIXTURE"), \
             patch("hardware_claw.adapters.wokwi_mcp.CLI", Path(__file__)):
            result = await tools["run_simulation_observation"].ainvoke({"plan_id": plan["plan_id"]})
        self.assertEqual(result["execution_status"], "ok", result)
        transport.assert_awaited_once()
        self.assertEqual(transport.await_args.kwargs["timeline_spec"]["version"], 2)
        oid = result["data"]["observation_id"]
        self.assertIn("actual_timeline", result["data"]["note"])
        self.assertIn("step_offsets", tools["read_simulation_observation"].description)
        self.assertIn("actual_timeline", tools["run_simulation_observation"].description)
        page = bench.simulation.read(oid, "timeline.json", limit=6)
        self.assertEqual(page["next_offset"], 6)
        self.assertIsNone(page["evidence_ref"])
        self.assertEqual(page["scope"], "session_diagnostic_only")
        self.assertIn("next_offset", page["instruction"])
        self.assertNotIn("timeline.json", str(bench.simulation.experiment_refs(oid, ["B1"])))
        self.assertIn("缺口", bench.simulation.read(oid)["note"])
        attempt = bench.simulation.observations[oid]["adapter_attempt"]
        atomic_json(self.p.meta / "mcp" / attempt / "timeline.json", [])
        with self.assertRaises(Exception) as caught:
            bench.simulation.read(oid, "timeline.json")
        self.assertEqual(caught.exception.code, "EVIDENCE_CHANGED")
        self.assertEqual(bench.simulation.coverage()["bindings"]["B1"][0]["observation_id"],
                         result["data"]["observation_id"])

    async def test_trace_preview_distinguishes_default_and_explicit_history(self):
        tool = self.tools["prepare_experiment"]
        self.assertIn("serial_traces", tool.description)
        steps = [dict(id="a", op="set", channel="serial", value="first"),
                 dict(id="b", op="set", channel="serial", value="second"),
                 dict(id="log", op="observe", duration_ms=500)]
        for start in ("b", "a"):
            if start == "a":
                steps[-1]["since"] = start
            response = tool.invoke(dict(objective="compare trace scopes", steps=steps,
                checks=[dict(behavior_id="B1", stimulus="a", evidence=["log"], comparison="order")]))
            self.assertEqual(response["execution_status"], "ok", response)
            self.assertEqual(response["data"]["serial_traces"],
                             {"log": {"from_input": start, "extra_ms": 500}})
            self.assertEqual(bool(response["data"]["timing_notes"]), start == "b")
        self.assertEqual(self.bench.simulation.sessions_used, 0)

    async def test_named_experiment_offline_handoff_preview_and_revision(self):
        overview = self.bench.overview()
        self.assertEqual(overview["capabilities"]["observability"]["project_version"], self.p.get()["version"])
        tool = self.tools["prepare_experiment"]
        args = dict(objective="observe response", steps=[
            dict(id="send", op="set", channel="serial", value="test"),
            dict(id="capture", op="observe", duration_ms=500)],
            checks=[dict(behavior_id="B1", stimulus="send", evidence=["capture"], comparison="before/after")])
        result = tool.invoke(args)
        self.assertEqual(result["execution_status"], "ok", result)
        first = result["data"]
        self.assertEqual(first["bindings"], {"B1": ["capture"]})
        self.assertEqual(first["stimuli"], {"B1": args["steps"][0]})
        self.assertTrue(first["readiness"]["execution_ready"])
        args["steps"].insert(1, dict(id="pause", op="delay", duration_ms=11000))
        second = tool.invoke(args)["data"]
        self.assertEqual(second["stimuli"], first["stimuli"])
        self.assertNotEqual(first["plan_id"], second["plan_id"])
        for data, n in [(first, 1), (second, 3)]:
            saved = self.bench.simulation._plan(data["plan_id"])
            self.assertEqual(saved["experiments"][0]["read_indices"], [n])
            self.assertEqual(saved["timeline"], data["timeline"])
            self.assertEqual(saved["reads"][0]["step_id"], "capture")
        passive = tool.invoke(dict(objective="baseline", steps=[args["steps"][-1]],
            checks=[dict(behavior_id="B1", evidence=["capture"], comparison="initial reading")]))
        self.assertEqual(passive["data"]["stimuli"], {"B1": None})
        self.assertEqual(self.bench.simulation.sessions_used, 0)
        for mock in self.mocks:
            mock.assert_not_called()

    async def fake_session(self, work, actions, token, **options):
        # A fake transport; not device or firmware evidence.
        records = [{"operation": "wokwi_start_simulation", "status": "ok"}]
        for index, action in enumerate(actions):
            name = f"response-{index:03d}.json"
            atomic_json(work / name, {"content": [{"type": "text", "text": getattr(self, "fake_text", "TRANSPORT_FIXTURE_ONLY")}]})
            records.append({"operation": action.operation, "status": "ok", "evidence": name})
        records.append({"operation": "wokwi_stop_simulation", "status": "ok"})
        result = {"execution_status": "completed", "records": records,
                  "full_project_acceptance": "not_evaluated"}
        if options.get("timeline_spec"):
            atomic_json(work / "timeline.json", [{"kind":"started"}])
            result["actual_timeline"] = {"version":2, "filename":"timeline.json",
                                         "gaps":["serial_history_gap"], "truncated":False}
        atomic_json(work / "result.json", result)
        return result

    async def collect(self, bench=None, steps=None):
        bench = bench or self.make_bench(SimulationPolicy(enabled=True, max_sessions=1))
        if not bench.behaviors:
            bench.inspect()
            bench.save_behaviors([BEHAVIOR])
        steps = steps or [{"action": "read", "channel": "serial", "wait_before_ms": 1}]
        prepared = bench.simulation.prepare("Mechanism fixture only", steps, experiments=[
            EXPERIMENT | {"read_indices": [i for i, step in enumerate(steps) if step["action"] == "read"]}])
        with patch("hardware_claw.adapters.wokwi_mcp.run_session", side_effect=self.fake_session), \
             patch("hardware_claw.adapters.wokwi_mcp.read_token", return_value="OFFLINE_FIXTURE"), \
             patch("hardware_claw.adapters.wokwi_mcp.CLI", Path(__file__)):
            result = await bench.simulation.run(prepared["plan_id"])
        return bench, result

    async def test_halt_only_marks_missing_reads_for_affected_behaviors(self):
        bench = self.make_bench(SimulationPolicy(enabled=True, max_sessions=2))
        bench.save_behaviors([BEHAVIOR | {"observable": "visible", "expected": "Later visible result"}])
        sim = bench.simulation
        plan = sim.prepare_mcp("Check independent collection", [
            {"operation": "wokwi_read_serial"},
            {"operation": "wait_serial", "arguments": {"contains": "ready", "timeout_ms": 1000}},
            {"operation": "wokwi_take_screenshot", "arguments": {"partId": "mcu"}},
        ], experiments=[EXPERIMENT | {"read_indices": [0]},
                        EXPERIMENT | {"behavior_id": "B2", "read_indices": [1, 2]}])

        async def partial(work, actions, token):
            result = await self.fake_session(work, actions[:2], token)
            result["records"][2].update(status="inconclusive", window_outcome="not_triggered")
            return result | {"execution_status": "completed_with_gaps",
                "halt": {"action_index": 1, "operation": "wait_serial",
                         "reason": "not_triggered", "skipped_action_count": 1}}

        with patch("hardware_claw.adapters.wokwi_mcp.run_session", side_effect=partial) as transport, \
             patch("hardware_claw.adapters.wokwi_mcp.read_token", return_value="OFFLINE_FIXTURE"), \
             patch("hardware_claw.adapters.wokwi_mcp.CLI", Path(__file__)):
            result = await sim.run(plan["plan_id"])
            cached = await sim.run(plan["plan_id"])
        transport.assert_awaited_once()
        self.assertTrue(cached["reused_record"])
        self.assertEqual(cached["sessions_remaining"], 1)
        self.assertEqual(result["behavior_reads"], cached["behavior_reads"])
        self.assertTrue(result["behavior_reads"]["B1"]["all_reads_collected"])
        self.assertEqual(result["behavior_reads"]["B2"]["missing_read_indices"], [1, 2])
        self.assertEqual(result["halt"]["reason"], "not_triggered")
        self.assertEqual(result["functional_verdict"], "not_assessed_by_transport")
        self.assertEqual(len(sim.experiment_refs(result["observation_id"], ["B1"])), 1)
        with self.assertRaisesRegex(ValueError, "B2.*1:inconclusive.*2:not_collected.*unverified.*collect_evidence"):
            sim.experiment_refs(result["observation_id"], ["B2"])
        sim.plans["other"] = {"experiments": [{"behavior_id": "B3"}]}
        sim.observations["previous"] = {"plan_id": "other"}
        with self.assertRaisesRegex(ValueError, "登记过B3的会话.*previous.*unverified"):
            sim.experiment_refs(result["observation_id"], ["B3"])

    async def test_runtime_pass_fail_use_real_registered_delivered_refs_and_aggregate(self):
        for verdict in ("pass", "fail"):
            with self.subTest(verdict=verdict):
                bench = self.make_bench(SimulationPolicy(enabled=True, max_sessions=1))
                bench, result = await self.collect(bench)
                ref = result["read_results"][0]["evidence_ref"]
                self.assertIn("TRANSPORT_FIXTURE_ONLY", result["evidence_bundle"]["items"][0]["text"])
                bench.read_many([{"ref": "file:src/main.cpp"}])
                items = full_items()
                items[4] = assessment("runtime_quality", scope="runtime", verdict=verdict,
                    evidence=[{"ref": ref}], severity="major" if verdict == "fail" else "none",
                    next_action="modify_project" if verdict == "fail" else "none",
                    recommendation="Mechanism fixture correction" if verdict == "fail" else None)
                if verdict == "fail":
                    items[4]["root_cause"] = "Fixture source implements different behavior."
                    items[4]["alternative_check"] = "Compared initialization and steady state paths at the cited source."
                    items[4]["evidence"].append({"ref": "file:src/main.cpp", "start_line": 1, "end_line": 1})
                bench.save_items(items)
                checked = bench.check()
                self.assertTrue(checked["valid"], checked)
                self.assertEqual(checked["functional_verdict"], verdict)
                if verdict == "fail":
                    self.assertEqual(checked["overall"], "fail")
                runtime = next(i for i in bench.items.values() if i["scope"] == "runtime")
                self.assertEqual(runtime["evidence"][0]["kind"], "runtime")
                self.assertEqual(runtime["evidence"][0]["observation"]["scope"], "firmware_reported_serial")

    async def test_runtime_defect_without_localization_can_be_saved_but_not_dispatched(self):
        bench, result = await self.collect()
        bench.read_many([{"ref": "file:src/main.cpp"}, {"ref": "file:README.md"}])
        ref = result["read_results"][0]["evidence_ref"]
        source = {"ref": "file:src/main.cpp", "start_line": 1, "end_line": 1}
        draft = assessment("runtime_quality", scope="runtime", verdict="fail",
            evidence=[{"ref": ref}], severity="major", next_action="modify_project",
            recommendation="Inspect the mismatch mechanism.")
        for item in (draft | {"evidence": draft["evidence"] + [source]},
                     draft | {"root_cause": "A plausible but unchecked cause.", "evidence": draft["evidence"] + [source]},
                     draft | {"root_cause": "A hypothesis without cited source lines."},
                     draft | {"root_cause": "Documentation is not a code location.",
                              "evidence": draft["evidence"] + [source | {"ref": "file:README.md"}]}):
            with self.assertRaises(VerificationInputError):
                bench.save_items([item])
        drafts = full_items()
        drafts[4] = draft | {"next_action": "collect_evidence"}
        bench.save_items(drafts)
        bench.submit("The mismatch is observed but not localized.")
        self.assertEqual(bench.record["result"]["functional_verdict"], "fail")
        self.assertEqual(bench.record["repair_requests"], [])

    async def test_runtime_contrast_needs_both_reads_trigger_window_and_matching_output(self):
        bench, result = await self.collect(steps=[{"action": "read", "channel": "serial"},
            {"action": "write", "channel": "serial", "value": "change input"},
            {"action": "read", "channel": "serial"}])
        evidence = [{"ref": row["evidence_ref"]} for row in result["read_results"]]
        item = assessment("runtime_quality", scope="runtime", evidence=evidence)
        for bad in [item | {"evidence": evidence[:1]}, item | {"observation_basis": item["observation_basis"] |
                    {"trigger": "unconfirmed"}}, item | {"observation_basis": item["observation_basis"] | {"window": "inadequate"}}]:
            with self.assertRaises(VerificationInputError):
                bench.save_items([bad])
        bench.save_items([item])
        compact = item | {"experiment_observation_id": result["observation_id"], "evidence": [], "requirement_lines": []}
        saved = bench.save_items([compact])
        registered = list(bench.items.values())[-1]
        self.assertEqual([e["ref"] for e in registered["evidence"]], [e["ref"] for e in evidence])
        self.assertEqual(registered["requirement_lines"], [1])
        bench.save_behaviors([BEHAVIOR | {"observable": "physical"}])
        with self.assertRaises(VerificationInputError):
            bench.save_items([item | {"behavior_ids": ["B2"]}])
        with self.assertRaises(VerificationInputError):
            bench.save_items([compact | {"behavior_ids": ["B2"]}])
        self.fixture_observable = "physical"
        other, observed = await self.collect()
        with self.assertRaises(VerificationInputError):
            other.save_items([assessment("runtime_quality", scope="runtime",
                evidence=[{"ref": observed["read_results"][0]["evidence_ref"]}])])

    async def test_read_without_timed_endpoints_cannot_support_duration_pass_or_fail(self):
        bench, result = await self.collect()
        bench.behaviors["B1"]["firmware_interval"] = ["?", "?"]
        ref = result["read_results"][0]["evidence_ref"]
        for verdict in ("pass", "fail"):
            item = assessment("runtime_quality", scope="runtime", verdict=verdict, evidence=[{"ref": ref}])
            if verdict == "fail":
                item.update(severity="major", next_action="collect_evidence", recommendation="Find both edges.")
            with self.assertRaises(VerificationInputError) as caught:
                bench.save_items([item])
            self.assertIn("measured_intervals", str(caught.exception.issues))
        self.assertFalse(bench.items)

    async def test_source_ack_unknown_or_unread_observations_cannot_prove_runtime(self):
        bench, result = await self.collect(steps=[
            {"action": "write", "channel": "serial", "value": "fixture input"},
            {"action": "read", "channel": "serial"}])
        bench.read_many([{"ref": "file:src/main.cpp"}])
        observation_id = result["observation_id"]
        for ref in ("file:src/main.cpp", "host:H2", "requirement:1",
                    f"observation:{observation_id}:response-000.json",
                    "observation:" + "b" * 32 + ":response-001.json"):
            with self.subTest(ref=ref), self.assertRaises(VerificationInputError):
                bench.save_items([assessment("runtime_quality", scope="runtime", evidence=[{"ref": ref}])])
        ref = result["read_results"][0]["evidence_ref"]
        bench.resources.delivered.pop(ref)
        with self.assertRaises(VerificationInputError):
            bench.save_items([assessment("runtime_quality", scope="runtime", evidence=[{"ref": ref}])])
        self.assertFalse(bench.items)

    async def test_runtime_unknown_stays_unknown_and_static_failure_is_not_runtime_failure(self):
        bench, result = await self.collect()
        bench.read_many([{"ref": "file:src/main.cpp"}])
        items = full_items()
        items[0].update(verdict="fail", severity="major", next_action="modify_project",
                        recommendation="Mechanism fixture static correction")
        bench.save_items(items)
        self.assertEqual(bench.check()["overall"], "fail")
        self.assertEqual(bench.check()["functional_verdict"], "unverified")

    async def test_evidence_tamper_after_assessment_blocks_submission(self):
        bench, result = await self.collect()
        ref = result["read_results"][0]["evidence_ref"]
        bench.read_many([{"ref": "file:src/main.cpp"}])
        items = full_items()
        items[4] = assessment("runtime_quality", scope="runtime", evidence=[{"ref": ref}])
        bench.save_items(items)
        folder = self.p.meta / "mcp" / result["adapter_attempt"]
        atomic_json(folder / result["read_results"][0]["evidence"], {"content": "changed"})
        checked = bench.check()
        self.assertFalse(checked["valid"])
        self.assertIn("运行证据", " ".join(checked["errors"]))
        with self.assertRaises(VerificationInputError):
            bench.submit("Must not finalize altered evidence")

    async def test_bundle_marks_unseen_overflow_explicitly_and_resource_read_can_continue(self):
        self.fake_text = "TRANSPORT_FIXTURE_ONLY\n" * 100
        bench = self.make_bench(SimulationPolicy(enabled=True, max_sessions=1))
        prepared = bench.simulation.prepare("Test partial delivery of the last output",
            [{"action": "read", "channel": "serial"}] * 64, experiments=[EXPERIMENT | {"read_indices": [63]}])
        with patch("hardware_claw.adapters.wokwi_mcp.run_session", side_effect=self.fake_session), \
             patch("hardware_claw.adapters.wokwi_mcp.read_token", return_value="OFFLINE_FIXTURE"), \
             patch("hardware_claw.adapters.wokwi_mcp.CLI", Path(__file__)):
            result = await bench.simulation.run(prepared["plan_id"])
        self.assertLessEqual(result["evidence_bundle"]["text_characters"], 24000)
        deferred = [i for i in result["evidence_bundle"]["items"] if i.get("next_read")]
        self.assertTrue(deferred)
        ref = deferred[-1]["ref"]
        with self.assertRaises(VerificationInputError):
            bench.save_items([assessment("runtime_quality", scope="runtime", evidence=[{"ref": ref}])])
        bench.read_many([deferred[-1]["next_read"]])
        bench.save_items([assessment("runtime_quality", scope="runtime", evidence=[{"ref": ref}])])

    async def test_failure_summary_preserves_actual_observation_execution(self):
        from hardware_claw.stages.verification import VerificationExecutor
        self.c.executors["verification"] = VerificationExecutor(
            ObservationModel(mode="fail_after_observation"), self.c,
            simulation_policy=SimulationPolicy(enabled=True, max_sessions=1))
        with patch("hardware_claw.adapters.wokwi_mcp.run_session", side_effect=self.fake_session), \
             patch("hardware_claw.adapters.wokwi_mcp.read_token", return_value="OFFLINE_FIXTURE"), \
             patch("hardware_claw.adapters.wokwi_mcp.CLI", Path(__file__)):
            result = await self.c.run_stage("verification", "Mechanism fixture failure",
                self.c.state()["version"], expected_project_version=3)
        self.assertEqual(result["status"], "blocked")
        self.assertIn("已取得仿真观测", result["result"]["summary"])
        self.assertNotIn("未改工程或执行仿真", result["result"]["summary"])

    async def test_runtime_report_survives_handoff_and_tamper_invalidates_saved_report(self):
        from hardware_claw.stages.verification import VerificationExecutor
        self.c.executors["verification"] = VerificationExecutor(ObservationModel(mode="runtime_pass"), self.c,
            simulation_policy=SimulationPolicy(enabled=True, max_sessions=1))
        with patch("hardware_claw.adapters.wokwi_mcp.run_session", side_effect=self.fake_session), \
             patch("hardware_claw.adapters.wokwi_mcp.read_token", return_value="OFFLINE_FIXTURE"), \
             patch("hardware_claw.adapters.wokwi_mcp.CLI", Path(__file__)):
            result = await self.c.run_stage("verification", "Mechanism fixture runtime report",
                self.c.state()["version"], expected_project_version=3)
        self.assertEqual(result["status"], "completed", result)
        self.assertIn("功能pass", result["result"]["summary"])
        ref = result["result"]["review_report_ref"]
        record = checked_review(self.c, ref)
        self.assertEqual(record["result"]["functional_verdict"], "pass")
        observation = record["simulation_observations"][0]
        path = self.p.meta / "mcp" / observation["adapter_attempt"] / observation["read_results"][0]["evidence"]
        atomic_json(path, {"content": "changed fixture evidence"})
        with self.assertRaises(Exception):
            checked_review(self.c, ref)

    async def test_default_prepare_and_disabled_run_never_touch_backend_or_credentials(self):
        result = self.tools["prepare_simulation_observation"].invoke({"objective": "fixture",
            "steps": [{"action": "read", "channel": "serial", "wait_before_ms": 1000}]})
        self.assertEqual(result["execution_status"], "ok", result)
        self.assertTrue(result["data"]["readiness"]["execution_ready"])
        self.assertFalse(result["data"]["execution_enabled"])
        ran = await self.tools["run_simulation_observation"].ainvoke({"plan_id": result["data"]["plan_id"]})
        self.assertEqual(ran["error_code"], "SIMULATION_EXECUTION_DISABLED")
        self.assertEqual(self.bench.simulation.sessions_used, 0)
        self.assertEqual(project_identity(self.p), self.before)
        for mock in self.mocks:
            mock.assert_not_called()

    async def test_missing_build_is_reported_without_compiling(self):
        self.p.write_files(3, {"README.md": "Changed fixture revision invalidates build"})
        self.request["expected_project_version"] = 4
        self.context = review_context(self.c, self.request)
        bench = self.make_bench(SimulationPolicy(enabled=True))
        prepared = self.prepare(bench)
        self.assertFalse(prepared["readiness"]["execution_ready"])
        with self.assertRaises(WorkflowError) as caught:
            await bench.simulation.run(prepared["plan_id"])
        self.assertEqual(caught.exception.code, "OBSERVATION_NOT_READY")
        self.mocks[0].assert_not_called()
        self.mocks[3].assert_not_called()

    async def test_enabled_branch_with_fake_transport_pages_and_reuses_saved_record(self):
        bench = self.make_bench(SimulationPolicy(enabled=True, max_sessions=1))
        prepared = self.prepare(bench)
        with patch("hardware_claw.adapters.wokwi_mcp.run_session", side_effect=self.fake_session) as fake, \
             patch("hardware_claw.adapters.wokwi_mcp.read_token", return_value="OFFLINE_FIXTURE"), \
             patch("hardware_claw.adapters.wokwi_mcp.CLI", Path(__file__)):
            result = await bench.simulation.run(prepared["plan_id"])
            duplicate = await bench.simulation.run(prepared["plan_id"])
        self.assertEqual(result["execution_status"], "completed")
        self.assertTrue(result["execution_performed"])
        self.assertEqual(result["read_results"][0]["evidence"], "response-001.json")
        self.assertTrue(duplicate["reused_record"])
        self.assertEqual(fake.call_count, 1)
        chunks, offset = [], 0
        while offset is not None:
            page = bench.simulation.read(result["observation_id"], "result.json", offset, 17)
            chunks.append(page["content"])
            offset = page["next_offset"]
        self.assertIn("completed", "".join(chunks))
        raw_page = bench.simulation.read(result["observation_id"], "response-001.json")
        self.assertIn("TRANSPORT_FIXTURE_ONLY", raw_page["content"])
        self.assertEqual(self.p.get()["simulation"], "observed")
        self.assertEqual(self.p.get()["behavior"], "unverified")
        self.assertEqual(project_identity(self.p), self.before)
        prepared2 = self.prepare(bench)
        with self.assertRaises(WorkflowError) as caught:
            await bench.simulation.run(prepared2["plan_id"])
        self.assertEqual(caught.exception.code, "OBSERVATION_SESSION_BUDGET")

    async def test_unknown_ids_plan_tamper_and_stale_revision_do_not_execute(self):
        bench = self.make_bench(SimulationPolicy(enabled=True))
        with self.assertRaises(WorkflowError):
            await bench.simulation.run("b" * 32)
        prepared = self.prepare(bench)
        planfile = bench.simulation.folder / f"plan-{prepared['plan_id']}.json"
        atomic_json(planfile, {"changed": True})
        with self.assertRaises(WorkflowError) as caught:
            await bench.simulation.run(prepared["plan_id"])
        self.assertEqual(caught.exception.code, "OBSERVATION_PLAN_CHANGED")
        prepared = self.prepare(bench)
        self.p.write_files(3, {"README.md": "new fixture revision"})
        with self.assertRaises(WorkflowError):
            await bench.simulation.run(prepared["plan_id"])
        self.mocks[2].assert_not_called()

    async def test_timeout_and_error_consume_one_attempt_without_leaking_exception(self):
        for failure, expected in ((TimeoutError(), "timeout"), (RuntimeError("must-not-leak"), "tool_error")):
            bench = self.make_bench(SimulationPolicy(enabled=True))
            bench.simulation.executor = AsyncMock(side_effect=failure)
            prepared = self.prepare(bench)
            result = await bench.simulation.run(prepared["plan_id"])
            self.assertEqual(result["execution_status"], expected)
            self.assertEqual(bench.simulation.sessions_used, 1)
            self.assertIsNone(bench.simulation.active)
            self.assertNotIn("must-not-leak", json.dumps(result))
            self.assertTrue((bench.simulation.folder / f"observation-{result['observation_id']}.json").is_file())

    async def test_cancel_and_busy_guard_preserve_attempt_and_stop(self):
        bench = self.make_bench(SimulationPolicy(enabled=True))
        prepared = self.prepare(bench)
        async def cancelled(*args):
            with self.assertRaises(WorkflowError) as caught:
                bench.guard(writing=True)
            self.assertEqual(caught.exception.code, "OBSERVATION_BUSY")
            raise asyncio.CancelledError()
        bench.simulation.executor = cancelled
        with self.assertRaises(asyncio.CancelledError):
            await bench.simulation.run(prepared["plan_id"])
        self.assertEqual(bench.simulation.sessions_used, 1)
        self.assertEqual(next(iter(bench.simulation.observations.values()))["execution_status"], "cancelled")
        self.assertIsNone(bench.simulation.active)

    async def test_saved_evidence_tamper_and_arbitrary_filename_rejected(self):
        bench = self.make_bench(SimulationPolicy(enabled=True))
        prepared = self.prepare(bench)
        with patch("hardware_claw.adapters.wokwi_mcp.run_session", side_effect=self.fake_session), \
             patch("hardware_claw.adapters.wokwi_mcp.read_token", return_value="OFFLINE_FIXTURE"), \
             patch("hardware_claw.adapters.wokwi_mcp.CLI", Path(__file__)):
            result = await bench.simulation.run(prepared["plan_id"])
        with self.assertRaises(WorkflowError):
            bench.simulation.read(result["observation_id"], "../DS_Api.txt")
        observation = bench.simulation.observations[result["observation_id"]]
        atomic_json(self.p.meta / "mcp" / observation["adapter_attempt"] / "result.json", {"changed": True})
        with self.assertRaises(Exception) as caught:
            bench.simulation.read(result["observation_id"], "result.json")
        self.assertEqual(caught.exception.code, "EVIDENCE_CHANGED")

    async def test_real_graph_registers_tools_but_execution_stays_disabled(self):
        attach_verification(self.c, ObservationModel())
        result = await self.c.run_stage("verification", "Offline tool routing fixture",
            self.c.state()["version"], expected_project_version=3)
        self.assertEqual(result["status"], "completed", result)
        detail = self.store.record(self.c.task_id, result["result"]["detail_ref"])
        errors = [e for e in detail["events"] if e["kind"] == "tool"
                  and e["result"].get("error_code") == "SIMULATION_EXECUTION_DISABLED"]
        self.assertEqual(len(errors), 1)
        self.assertEqual(detail["metrics"]["model_responses"], 4 + 8 + 1)  # static + functional + discovery
        for mock in self.mocks:
            mock.assert_not_called()
        self.assertEqual(project_identity(self.p), self.before)

    async def test_generation_does_not_receive_review_simulation_tools(self):
        from hardware_claw.tools.project_tools import make_project_tools
        self.assertFalse(set(self.tools) & {t.name for t in make_project_tools(self.p)})


class MCPTransportCleanupTests(unittest.IsolatedAsyncioTestCase):
    """Fake SDK transport, including fake tool replies. Never starts a process."""
    async def asyncSetUp(self):
        base = ROOT / "temp/mcp-transport-tests"
        base.mkdir(exist_ok=True)
        self.tmp = tempfile.TemporaryDirectory(dir=base)
        self.work = Path(self.tmp.name)
        self.operations, self.closed = [], False

    async def asyncTearDown(self):
        self.tmp.cleanup()

    async def invoke_transport(self, failure=None, slow_stop=False, *, actions=None, reject=None, snapshots=None,
                               spec=None, hook=None, timeout=5, stderr=""):
        operations = self.operations
        async def initialize():
            server = {"name": "fixture", "version": "fixture"}
            return SimpleNamespace(serverInfo=SimpleNamespace(version="fixture", model_dump=lambda **k: server),
                                   model_dump=lambda **k: {"serverInfo": server})
        async def list_tools():
            names = ["wokwi_start_simulation", "wokwi_stop_simulation", "wokwi_read_serial", "wokwi_write_serial",
                     "wokwi_set_control", "wokwi_take_screenshot"]
            return SimpleNamespace(tools=[SimpleNamespace(name=n) for n in names],
                                   model_dump=lambda **k: {"tools": names})
        async def list_resources():
            return SimpleNamespace(resources=[], model_dump=lambda **k: {"resources": []})
        async def call_tool(operation, args):
            operations.append(operation)
            if hook:
                response = await hook(operation, args)
                if response is not None:
                    return response
            if operation == "wokwi_read_serial" and failure is not None:
                raise failure
            if operation == "wokwi_read_serial" and snapshots is not None:
                text = next(snapshots)
                return SimpleNamespace(isError=False, content=[SimpleNamespace(type="text", text=text)])
            if operation == "wokwi_stop_simulation" and slow_stop:
                await asyncio.sleep(.05)
            return SimpleNamespace(isError=operation == reject, model_dump=lambda **k: {"isError": operation == reject, "content": [
                {"type": "text", "text": "FAKE_TRANSPORT_ONLY"}]})
        session = SimpleNamespace(initialize=initialize, list_tools=list_tools,
                                  list_resources=list_resources, call_tool=call_tool)
        @asynccontextmanager
        async def stdio(*args, **kwargs):
            try:
                kwargs["errlog"].write(stderr)
                yield object(), object()
            finally:
                self.closed = True
        @asynccontextmanager
        async def client(*args, **kwargs):
            yield session
        with patch("hardware_claw.adapters.wokwi_mcp.stdio_client", side_effect=stdio), \
             patch("hardware_claw.adapters.wokwi_mcp.ClientSession", side_effect=client), \
             patch("hardware_claw.adapters.wokwi_mcp.select_backend",
                   return_value={"command": "never-executed", "prefix": [], "version": "fixture"}), \
             patch("hardware_claw.limits.MCP_CLEANUP_SECONDS", .01 if slow_stop else .5), \
             patch("asyncio.create_subprocess_exec", new=AsyncMock(side_effect=AssertionError("No process"))):
            work = self.work
            if actions:
                work = self.work / (reject or actions[0].operation)
                work.mkdir()
            return await run_session(work, actions or [MCPAction(operation="wokwi_read_serial")], "OFFLINE_FIXTURE",
                                     timeline_spec=spec, timeout=timeout)

    async def named(self, steps, checks, observations, hook, **kwargs):
        from hardware_claw.stages.experiment_compiler import compile_experiment, execution_spec
        context = {"project_version":1, "capabilities":{"observability":{"events":{
            "enter":{"contains":"[in]", "clock_prefix":"t="}, "exit":{"contains":"[out]"}}}},
            "io_map":{"inputs":{"key":{"action":"set","operation":"wokwi_set_control",
            "range":[0,1],"arguments":{"partId":"p","control":"pressed"}}}, "outputs":{}}}
        actions, labels, ex = compile_experiment(context, steps, checks, observations, continuous=True)
        spec = execution_spec(context, {"steps":steps, "labels":labels}, actions, ex)
        return await self.invoke_transport(actions=[MCPAction(**a) for a in actions], spec=spec, hook=hook, **kwargs)

    async def test_v2_gate_and_background_share_history_and_skip_expired_input(self):
        writes = []
        async def hook(op, args):
            if op == "wokwi_set_control":
                writes.append(args["value"])
            if op == "wokwi_read_serial":
                self.assertFalse(args["clear"])
                text = "old [in]\n" + ("t=37 [in]\n[out]\n" if writes else "")
                return SimpleNamespace(isError=False, content=[SimpleNamespace(type="text", text=text)])
        steps = [dict(id="first",op="set",channel="key",value=1),
                 dict(id="mid",op="wait_event",event="enter",until_event="exit",timeout_ms=500),
                 dict(id="next",op="set",channel="key",value=0)]
        checks = [dict(behavior_id="B1",stimulus="first",evidence=["mid","log"],comparison="compare")]
        result = await self.named(steps, checks, [dict(id="log",after="first",op="observe",duration_ms=80)], hook)
        self.assertEqual(result["halt"]["reason"], "window_expired", result)
        self.assertEqual(writes,[1])
        self.assertEqual(result["records"][2]["window_summary"]["line_count"],2)
        self.assertEqual(result["records"][3]["window_summary"]["matched_event_firmware_ms"],37)
        self.assertEqual(result["actual_timeline"]["lines"],3)

    async def test_v2_quiet_observe_does_not_cancel_independent_picture(self):
        async def hook(op, args):
            if op == "wokwi_read_serial":
                return SimpleNamespace(isError=False, content=[SimpleNamespace(type="text", text="")])
        steps = [dict(id="quiet",op="observe",duration_ms=200),dict(id="pic",op="snapshot",part_id="p")]
        checks = [dict(behavior_id="B1",evidence=["quiet","pic"],comparison="independent reads")]
        result = await self.named(steps, checks, [], hook)
        self.assertEqual(result["records"][1]["status"],"no_data",result)
        self.assertIn("wokwi_take_screenshot",self.operations)
        self.assertEqual(result["execution_status"],"completed_with_gaps")

    async def test_v2_slow_failed_baseline_blocks_input(self):
        async def hook(op, args):
            if op == "wokwi_take_screenshot":
                await asyncio.sleep(.03)
            if op == "wokwi_read_serial":
                return SimpleNamespace(isError=False, content=[SimpleNamespace(type="text", text="")])
        steps = [dict(id="init",op="delay",duration_ms=1),dict(id="tap",op="press",channel="key",duration_ms=20)]
        checks = [dict(behavior_id="B1",evidence=["pic"],comparison="startup")]
        result = await self.named(steps, checks, [dict(id="pic",op="snapshot",part_id="p",after="init")],hook)
        self.assertEqual(result["halt"]["reason"],"baseline_missing",result)
        self.assertNotIn("wokwi_set_control",self.operations)

    async def test_v2_open_window_allows_input_and_trace_spans_both_inputs(self):
        writes = []
        async def hook(op, args):
            if op == "wokwi_set_control":
                writes.append(args["value"])
            if op == "wokwi_read_serial":
                text = "old\n" + ("t=12 [in]\n" if writes else "") + ("[out]\n" if len(writes) == 2 else "")
                return SimpleNamespace(isError=False, content=[SimpleNamespace(type="text", text=text)])
        steps = [dict(id="a", op="set", channel="key", value=1),
                 dict(id="gate", op="wait_event", event="enter", until_event="exit", timeout_ms=500),
                 dict(id="b", op="set", channel="key", value=0),
                 dict(id="trace", op="observe", since="a", duration_ms=300)]
        checks = [dict(behavior_id="B1", stimulus="a", evidence=["trace"], comparison="compare")]
        result = await self.named(steps, checks, [], hook)
        self.assertEqual(result["execution_status"], "completed", result)
        self.assertEqual(writes, [1, 0])
        self.assertEqual(result["records"][4]["window_summary"]["last_lines"], ["t=12 [in]", "[out]"])
        actual = result["actual_timeline"]
        self.assertLess(actual["events"]["enter"]["first"]["seq"], actual["inputs"][2]["seq"])
        self.assertLess(actual["inputs"][2]["seq"], actual["events"]["exit"]["first"]["seq"])

    async def test_v2_missed_gate_keeps_independent_read_until_its_deadline(self):
        writes = []
        async def hook(op, args):
            if op == "wokwi_set_control":
                writes.append(args["value"])
            if op == "wokwi_read_serial":
                text = "prior\n" + ("progress\n" if writes else "")
                return SimpleNamespace(isError=False, content=[SimpleNamespace(type="text", text=text)])
        steps = [dict(id="a", op="set", channel="key", value=1),
                 dict(id="gate", op="wait_event", event="enter", timeout_ms=250),
                 dict(id="b", op="set", channel="key", value=0)]
        reads = [dict(id="trace", op="observe", after="a", duration_ms=500)]
        result = await self.named(steps, [], reads, hook)
        self.assertEqual(result["halt"]["reason"], "not_triggered", result)
        self.assertEqual(writes, [1])
        self.assertEqual(result["records"][2]["window_outcome"], "window_complete")
        self.assertEqual(result["records"][2]["window_summary"]["last_lines"], ["progress"])

    async def test_v2_required_image_finishes_first_other_image_does_not_delay_release(self):
        import base64
        from tests.test_mcp_images import sample_png
        order = []
        released = asyncio.Event()
        async def hook(op, args):
            if op == "wokwi_read_serial":
                return SimpleNamespace(isError=False, content=[SimpleNamespace(type="text", text="")])
            if op == "wokwi_set_control":
                order.append(args["value"])
                if not args["value"]:
                    released.set()
            if op == "wokwi_take_screenshot":
                if order:
                    order.append("concurrent")
                    await asyncio.wait_for(released.wait(), 1)
                else:
                    await asyncio.sleep(.02)
                order.append("received")
                png = base64.b64encode(sample_png()).decode()
                return SimpleNamespace(isError=False, model_dump=lambda **k: {"content":[
                    {"type":"image","mimeType":"image/png","data":png}]})
        steps = [dict(id="init",op="delay",duration_ms=1), dict(id="tap",op="press",channel="key",duration_ms=80)]
        checks = [dict(behavior_id="B1", evidence=["before"], comparison="startup")]
        reads = [dict(id="before",op="snapshot",part_id="p",after="init"),
                 dict(id="active",op="snapshot",part_id="p",after="tap")]
        result = await self.named(steps, checks, reads, hook)
        self.assertEqual(order, ["received",1,"concurrent",0,"received"], result)
        self.assertEqual(result["execution_status"], "completed", result)
        self.assertEqual([e["kind"] for e in result["actual_timeline"]["inputs"]],
                         ["input_sent","input_reply","release_sent","input_reply"])

    async def test_v2_cancelled_press_keeps_unconfirmed_release_and_stop(self):
        pressed = asyncio.Event()
        async def hook(op, args):
            if op == "wokwi_read_serial":
                return SimpleNamespace(isError=False, content=[SimpleNamespace(type="text", text="")])
            if op == "wokwi_set_control":
                if args["value"]:
                    pressed.set()
                    await asyncio.Event().wait()
                raise RuntimeError("fixture: no confirmation")
        task = asyncio.create_task(self.named([dict(id="tap",op="press",channel="key",duration_ms=500)],
                                              [], [], hook))
        await asyncio.wait_for(pressed.wait(), 2)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        result = json.loads((self.work/"wokwi_set_control"/"result.json").read_text("utf8"))
        self.assertEqual(result["release_status"],"unconfirmed")
        self.assertEqual(result["execution_status"],"cancelled")
        self.assertEqual(self.operations[-1],"wokwi_stop_simulation")

    async def test_v2_timeout_releases_before_cleanup(self):
        writes = []
        async def hook(op, args):
            if op == "wokwi_set_control":
                writes.append(args["value"])
            if op == "wokwi_read_serial":
                return SimpleNamespace(isError=False,content=[SimpleNamespace(type="text",text="")])
        result = await self.named([dict(id="tap",op="press",channel="key",duration_ms=3000)],
                                  [], [], hook, timeout=.2)
        self.assertEqual(result["execution_status"],"timeout",result)
        self.assertEqual(writes,[1,0])
        self.assertEqual(result["release_status"],"ok")
        self.assertEqual(self.operations[-1],"wokwi_stop_simulation")

    async def test_scope_does_not_insert_rpc_before_restore(self):
        actions = [MCPAction(operation="wokwi_write_serial", arguments={"text": s}) for s in ("on", "off")]
        actions.append(MCPAction(operation="wait_serial", arguments={
            "contains": "edge", "timeout_ms": 1000, "since_action": 0, "clock_prefix": "ts="}))
        result = await self.invoke_transport(actions=actions, snapshots=iter(["old\n", "old\nts=21 edge\n"]))
        self.assertEqual(result["execution_status"], "completed", result)
        self.assertEqual(self.operations[1:5], ["wokwi_read_serial", "wokwi_write_serial",
                                                "wokwi_write_serial", "wokwi_read_serial"])
        self.assertEqual(result["records"][3]["window_summary"]["matched_event_firmware_ms"], 21)

    async def test_gate_and_background_sample_independently_read_the_same_input(self):
        actions = [MCPAction(operation="wokwi_write_serial", arguments={"text":"on"}),
                   MCPAction(operation="sample_serial", offset_ms=0,
                             arguments={"duration_ms":350, "since_action":0}),
                   MCPAction(operation="wait_serial",
                             arguments={"contains":"edge", "timeout_ms":1000, "since_action":0})]
        result = await self.invoke_transport(actions=actions, snapshots=iter(["old\n"] + ["old\nedge\n"] * 20))
        self.assertEqual(result["execution_status"], "completed", result)
        for record in result["records"][2:4]:
            self.assertEqual(record["window_summary"]["last_lines"], ["edge"])

    async def test_background_sample_does_not_block_release_or_shift_evidence(self):
        released = asyncio.Event()
        async def sample(cursor, read, op, args):
            await asyncio.wait_for(released.wait(), timeout=1)
            return {"outcome":"window_complete", "samples":[], "polls":1, "last_read_offset_ms":0}
        async def watch_release():
            async with asyncio.timeout(1):
                while self.operations.count("wokwi_write_serial") < 2:
                    await asyncio.sleep(.005)
            released.set()
        actions = [MCPAction(operation="wokwi_write_serial", arguments={"text":"down"}),
                   MCPAction(operation="sample_serial", offset_ms=0, arguments={"duration_ms":500}),
                   MCPAction(operation="wokwi_read_serial", offset_ms=10, arguments={"clear":False}),
                   MCPAction(operation="wait", arguments={"milliseconds":80}),
                   MCPAction(operation="wokwi_write_serial", arguments={"text":"up"})]
        with patch("hardware_claw.adapters.wokwi_mcp.observe", side_effect=sample):
            result, _ = await asyncio.gather(self.invoke_transport(actions=actions), watch_release())
        self.assertEqual(result["execution_status"], "completed_with_gaps", result)
        self.assertNotIn("halt", result)
        self.assertEqual([r["operation"] for r in result["records"][1:-1]],
                         [a.operation for a in actions])
        self.assertEqual(result["records"][2]["status"], "no_data")
        self.assertEqual(result["records"][3]["evidence"], "response-003.json")
        self.assertEqual(result["records"][3]["after_index"], 0)
        self.assertEqual(self.operations[1:4], ["wokwi_write_serial","wokwi_read_serial","wokwi_write_serial"])

    async def test_missed_gate_cancels_pending_reads_before_cleanup(self):
        actions = [MCPAction(operation="wait", arguments={"milliseconds":1}),
                   MCPAction(operation="wokwi_read_serial", offset_ms=2000, arguments={"clear":False}),
                   MCPAction(operation="wait_serial", arguments={"contains":"ready","timeout_ms":500}),
                   MCPAction(operation="wokwi_write_serial", arguments={"text":"must not run"})]
        window = {"outcome":"not_triggered", "samples":[], "polls":1, "last_read_offset_ms":0}
        with patch("hardware_claw.adapters.wokwi_mcp.observe", return_value=window):
            result = await self.invoke_transport(actions=actions)
        self.assertEqual(result["records"][2]["status"], "cancelled")
        self.assertEqual(result["halt"]["action_index"], 2)
        self.assertEqual(self.operations, ["wokwi_start_simulation","wokwi_stop_simulation"])

    async def test_failed_stimulus_stops_before_read_not_a_missing_response(self):
        actions = [MCPAction(operation="wokwi_write_serial", arguments={"text": "input"}),
                   MCPAction(operation="wokwi_read_serial")]
        for op, index, skipped in [("wokwi_start_simulation", None, 2), ("wokwi_write_serial", 0, 1)]:
            with self.subTest(op=op):
                result = await self.invoke_transport(actions=actions, reject=op)
                self.assertEqual(result["halt"], {"action_index": index, "operation": op,
                                                  "reason": "tool_error", "skipped_action_count": skipped})
                self.assertNotIn("wokwi_read_serial", self.operations)
                self.assertEqual(self.operations[-1], "wokwi_stop_simulation")

    async def test_empty_sampling_and_missed_event_are_distinct_halts(self):
        for op, args, outcome, reason in [
            ("sample_serial", {"duration_ms": 1000}, "window_complete", "no_data"),
            ("wait_serial", {"timeout_ms": 1000, "contains": "ready"}, "not_triggered", "not_triggered"),
        ]:
            window = {"outcome": outcome, "samples": [], "polls": 1, "last_read_offset_ms": 0}
            with self.subTest(op=op), patch("hardware_claw.adapters.wokwi_mcp.observe", return_value=window):
                result = await self.invoke_transport(actions=[
                    MCPAction(operation=op, arguments=args), MCPAction(operation="wokwi_read_serial")])
                self.assertEqual(result["halt"], {"action_index": 0, "operation": op,
                                                  "reason": reason, "skipped_action_count": 1})
                self.assertNotIn("wokwi_read_serial", self.operations)

    async def test_ci_quota_requires_official_stderr_and_failed_launch(self):
        msg = "Error: API Error: You have used up your Free plan monthly CI minute quota. Please upgrade."
        failed = await self.invoke_transport(reject="wokwi_start_simulation", stderr="OFFLINE_FIXTURE\n" + msg)
        self.assertEqual(failed["error_code"], CI_QUOTA_EXHAUSTED)
        self.assertEqual(failed["execution_status"], "tool_error")
        self.assertNotIn("OFFLINE_FIXTURE", (self.work / "server.log").read_text("utf8"))
        self.assertEqual(failed["cleanup_status"], "stop_acknowledged")
        for op, stderr in (("wokwi_start_simulation", "Connection closed"), ("wokwi_read_serial", msg),
                           ("wokwi_start_simulation", "UART: " + msg)):
            self.work = Path(tempfile.mkdtemp(dir=self.tmp.name))
            result = await self.invoke_transport(reject=op, stderr=stderr)
            self.assertNotEqual(result.get("error_code"), CI_QUOTA_EXHAUSTED)

    async def test_transport_exception_still_stops_and_closes(self):
        result = await self.invoke_transport(RuntimeError("OFFLINE_FIXTURE"))
        self.assertEqual(result["execution_status"], "tool_error")
        self.assertEqual(result["cleanup_status"], "stop_acknowledged")
        self.assertEqual(self.operations[-1], "wokwi_stop_simulation")
        self.assertTrue(self.closed)
        self.assertNotIn("OFFLINE_FIXTURE", (self.work / "error.json").read_text("utf8"))

    async def test_transport_cancel_still_stops_closes_and_retains_result(self):
        with self.assertRaises(asyncio.CancelledError):
            await self.invoke_transport(asyncio.CancelledError())
        result = json.loads((self.work / "result.json").read_text("utf8"))
        self.assertEqual(result["execution_status"], "cancelled")
        self.assertEqual(result["cleanup_status"], "stop_acknowledged")
        self.assertEqual(self.operations[-1], "wokwi_stop_simulation")
        self.assertTrue(self.closed)

    async def test_slow_cleanup_is_bounded_and_never_claimed_confirmed(self):
        result = await self.invoke_transport(slow_stop=True)
        self.assertEqual(result["cleanup_status"], "stop_unconfirmed")
        self.assertEqual(result["execution_status"], "completed_with_gaps")
        self.assertTrue(self.closed)
